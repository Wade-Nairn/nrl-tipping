"""Admin blueprint: scrape-run log + manual triggers.

Triggers run in a daemon thread so the request returns immediately. A per-kind
in-process lock prevents the same kind being fired twice concurrently from a
single worker. Under `--workers > 1` two workers could each hold their own
copy of the lock and double-fire; the underlying writes are idempotent, so
that's acceptable for a personal admin tool.
"""
from __future__ import annotations

import json
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, url_for)

from app.auth import require_admin
from nrltip import scrape_log
from nrltip.db import connect

bp = Blueprint("admin", __name__, url_prefix="/admin")

# ───── Trigger registry ─────
# Maps URL kind → (callable returning summary dict, optional param coercer).
# Callables here run inside a `scrape_run(...)` block so their return value
# becomes the row's summary_json.

def _call_fetch_nrl(season: int | None):
    from nrltip.ingest.fetch_nrl import fetch
    return fetch(season or datetime.now(timezone.utc).year)


def _call_fetch_team_lists(season: int | None, round_num: int | None):
    from nrltip.ingest.fetch_team_lists import fetch
    return fetch(season=season, round_num=round_num)


def _call_fetch_player_ratings():
    from nrltip.ingest.fetch_player_ratings import fetch
    return fetch()


def _call_fetch_player_stats(season: int | None):
    from nrltip.ingest.fetch_player_stats import fetch
    return fetch(season=season)


def _call_backfill_odds(min_season: int | None):
    from nrltip.ingest.backfill_odds import backfill
    return backfill(min_season=min_season or 2021)


def _call_recompute(season: int | None):
    """Refresh both completed-round predictions and the upcoming round.
    Returns a combined summary so the admin log row shows what changed."""
    from nrltip.recompute import recompute, recompute_upcoming
    past = recompute(season)
    upcoming = recompute_upcoming(season)
    return {**past, "upcoming": upcoming}


TRIGGERS = {
    "fetch_nrl":            {"label": "Fetch results (nrl.com)",
                              "params": ["season"],
                              "fn": _call_fetch_nrl},
    "fetch_team_lists":     {"label": "Fetch team lists",
                              "params": ["season", "round_num"],
                              "fn": _call_fetch_team_lists},
    "fetch_player_ratings": {"label": "Refresh player ratings",
                              "params": [],
                              "fn": _call_fetch_player_ratings},
    "fetch_player_stats":   {"label": "Fetch player match stats",
                              "params": ["season"],
                              "fn": _call_fetch_player_stats},
    "backfill_odds":        {"label": "Backfill bookie odds",
                              "params": ["min_season"],
                              "fn": _call_backfill_odds},
    "recompute":            {"label": "Recompute predictions",
                              "params": ["season"],
                              "fn": _call_recompute},
}

_LOCKS: dict[str, threading.Lock] = {k: threading.Lock() for k in TRIGGERS}
# Separate locks for per-match runs, keyed by match_id, created lazily.
_MATCH_LOCKS: dict[int, threading.Lock] = {}
_MATCH_LOCKS_GUARD = threading.Lock()


def _call_fetch_match(match_id: int):
    from nrltip.ingest.fetch_nrl import fetch_match
    return fetch_match(match_id)


def _match_lock(match_id: int) -> threading.Lock:
    with _MATCH_LOCKS_GUARD:
        lock = _MATCH_LOCKS.get(match_id)
        if lock is None:
            lock = threading.Lock()
            _MATCH_LOCKS[match_id] = lock
        return lock


def _eligible_matches(limit_completed: int = 10) -> list[dict]:
    """Return matches the user can plausibly want to scrape now: all that have
    kicked off but aren't marked completed, plus the last few completed ones
    (so a stale score can be re-fetched if needed)."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    with closing(connect()) as conn:
        rows = conn.execute(
            """SELECT m.id, m.season, m.round, m.kickoff_utc, m.completed,
                      m.home_score, m.away_score, m.match_centre_url,
                      h.name AS home_name, a.name AS away_name
               FROM matches m
               JOIN teams h ON h.id = m.home_team_id
               JOIN teams a ON a.id = m.away_team_id
               WHERE (m.completed = 0 AND datetime(m.kickoff_utc) <= datetime(?))
                  OR m.id IN (
                      SELECT id FROM matches
                      WHERE completed = 1
                      ORDER BY kickoff_utc DESC LIMIT ?
                  )
               ORDER BY m.kickoff_utc DESC""",
            (now, limit_completed),
        ).fetchall()
    return [dict(r) for r in rows]


def _launch(kind: str, params: dict, fn, *args):
    """Fire `fn(*args)` in a daemon thread, wrapped in scrape_run(kind, manual)."""
    def runner():
        try:
            with scrape_log.scrape_run(kind, "manual", params) as run:
                run.summary = fn(*args)
        except Exception:
            # scrape_log already recorded the error row; swallow so the thread
            # exits cleanly. Logs still flow to stderr via the scrape function.
            pass
        finally:
            _LOCKS[kind].release()

    if not _LOCKS[kind].acquire(blocking=False):
        return False
    threading.Thread(target=runner, daemon=True).start()
    return True


def _coerce_int(val: str | None) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _format_runs(rows):
    """Pre-parse JSON columns and compute friendly fields for the template."""
    out = []
    for r in rows:
        d = dict(r)
        d["params"] = json.loads(r["params_json"]) if r["params_json"] else {}
        d["summary"] = json.loads(r["summary_json"]) if r["summary_json"] else None
        d["duration_s"] = (r["duration_ms"] / 1000) if r["duration_ms"] is not None else None
        out.append(d)
    return out


def _scheduler_freshness(max_age_days: int = 8) -> dict | None:
    """Warn when the weekly scheduled ingest hasn't succeeded recently — the
    scheduler process can die without taking the web app with it, and this is
    the only place that failure becomes visible."""
    with closing(connect()) as conn:
        row = conn.execute(
            """SELECT started_at FROM scrape_runs
               WHERE kind = 'fetch_nrl' AND trigger = 'scheduled' AND status = 'ok'
               ORDER BY id DESC LIMIT 1""").fetchone()
    last = row["started_at"] if row else None
    stale = True
    if last:
        try:
            age = datetime.now(timezone.utc) - datetime.strptime(
                last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            stale = age > timedelta(days=max_age_days)
        except ValueError:
            pass
    return {"last_scheduled_ok": last, "stale": stale}


@bp.route("/", methods=["GET"])
@require_admin
def index():
    rows = _format_runs(scrape_log.recent(50))
    in_flight = scrape_log.in_flight_kinds()
    return render_template(
        "admin.html",
        runs=rows,
        triggers=TRIGGERS,
        in_flight=in_flight,
        matches=_eligible_matches(),
        auto_refresh=bool(in_flight),
        freshness=_scheduler_freshness(),
    )


@bp.route("/run/<kind>", methods=["POST"])
@require_admin
def run_kind(kind: str):
    spec = TRIGGERS.get(kind)
    if spec is None:
        abort(404)

    # Pull declared params off the form and coerce to int where applicable.
    params: dict = {}
    args: list = []
    for name in spec["params"]:
        params[name] = _coerce_int(request.form.get(name))
        args.append(params[name])

    started = _launch(kind, params, spec["fn"], *args)
    if started:
        flash(f"Started {spec['label']}.", "ok")
    else:
        flash(f"{spec['label']} is already running.", "warn")
    return redirect(url_for("admin.index"), code=303)


@bp.route("/run/match/<int:match_id>", methods=["POST"])
@require_admin
def run_match(match_id: int):
    lock = _match_lock(match_id)
    if not lock.acquire(blocking=False):
        flash(f"Match #{match_id} scrape is already running.", "warn")
        return redirect(url_for("admin.index"), code=303)

    def runner():
        try:
            with scrape_log.scrape_run("fetch_match", "manual", {"match_id": match_id}) as run:
                run.summary = _call_fetch_match(match_id)
        except Exception:
            pass
        finally:
            lock.release()

    threading.Thread(target=runner, daemon=True).start()
    flash(f"Started scrape for match #{match_id}.", "ok")
    return redirect(url_for("admin.index"), code=303)
