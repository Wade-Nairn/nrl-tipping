"""Flask routes — dashboard shows the upcoming round's picks plus every
completed round's results for the current season."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import json

from flask import Blueprint, abort, render_template, request

SYDNEY_TZ = ZoneInfo("Australia/Sydney")

from nrltip.db import connect
from nrltip.models import Match, Team
from nrltip.predictors import REGISTRY
from nrltip.rounds import FINALS, GRAND_FINAL_ROUND
from nrltip import recommender

bp = Blueprint("main", __name__)

# Final Tip confidence tiers (thresholds on the stored/calibrated probability).
TIER_BANKER = 0.70
TIER_LEAN = 0.60


def _tier(prob: float | None) -> str | None:
    if prob is None:
        return None
    if prob >= TIER_BANKER:
        return "banker"
    if prob >= TIER_LEAN:
        return "lean"
    return "coinflip"


PREDICTOR_NAMES = list(REGISTRY.keys())
COLUMN_NAMES = PREDICTOR_NAMES + ["recommendation"]

# User-facing display names. Keys must match internal predictor names + 'recommendation'.
DISPLAY_NAMES: dict[str, str] = {
    "baseline":       "Ladder",
    "form":           "Recent Form",
    "form_adj":       "Quality Form",
    "pythag":         "Scoring",
    "pythag_adj":     "Hot Scoring",
    "elo":            "Power Rating",
    "elo_news":       "Player Ratings",
    "player_form":    "Player Form",
    "logreg":         "Stat Blend",
    "odds":           "Bookies",
    "recommendation": "Final Tip",
}


def _row_to_match(row) -> Match:
    home = Team(id=row["home_team_id"], name=row["home_name"])
    away = Team(id=row["away_team_id"], name=row["away_name"])
    # kickoff_utc may have a 'Z' suffix or be naive; treat naive as UTC.
    ko = datetime.fromisoformat(row["kickoff_utc"].replace("Z", "+00:00"))
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    return Match(
        id=row["id"], season=row["season"], round=row["round"],
        kickoff_utc=ko.astimezone(SYDNEY_TZ),
        venue=row["venue"], home_team=home, away_team=away,
        home_score=row["home_score"], away_score=row["away_score"],
        completed=bool(row["completed"]),
    )


def _pick_round(conn) -> tuple[int, int] | None:
    # datetime() normalises the mixed kickoff formats (Z-suffixed vs naive) so
    # this isn't a raw string comparison; now is bound without microseconds.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    nxt = conn.execute(
        """SELECT season, round FROM matches
           WHERE completed = 0 AND datetime(kickoff_utc) >= datetime(?)
           ORDER BY kickoff_utc ASC LIMIT 1""", (now,),
    ).fetchone()
    if nxt:
        return nxt["season"], nxt["round"]
    last = conn.execute(
        """SELECT season, round FROM matches ORDER BY kickoff_utc DESC LIMIT 1"""
    ).fetchone()
    return (last["season"], last["round"]) if last else None


def _load_round(conn, season: int, round_num: int) -> list[Match]:
    rows = conn.execute(
        """SELECT m.id, m.season, m.round, m.kickoff_utc, m.venue,
                  m.home_team_id, m.away_team_id, m.home_score, m.away_score, m.completed,
                  h.name AS home_name, a.name AS away_name
           FROM matches m
           JOIN teams h ON h.id = m.home_team_id
           JOIN teams a ON a.id = m.away_team_id
           WHERE m.season = ? AND m.round = ?
           ORDER BY m.kickoff_utc""", (season, round_num),
    ).fetchall()
    return [_row_to_match(r) for r in rows]


def _winner_id(m: Match) -> int | None:
    if not m.completed or m.home_score is None or m.away_score is None:
        return None
    if m.home_score > m.away_score:
        return m.home_team.id
    if m.away_score > m.home_score:
        return m.away_team.id
    return None


def _load_cached(conn, matches: list[Match]) -> dict[tuple[int, str], tuple[int | None, float | None]]:
    if not matches:
        return {}
    ph = ",".join("?" * len(matches))
    rows = conn.execute(
        f"""SELECT match_id, predictor_name, picked_team_id, probability
            FROM predictions WHERE match_id IN ({ph})""",
        [m.id for m in matches],
    ).fetchall()
    return {(r["match_id"], r["predictor_name"]): (r["picked_team_id"], r["probability"]) for r in rows}


def _round_predictions(conn, matches: list[Match], use_cache: bool = True):
    """Return cached predictions for these matches.

    The dashboard is a pure read of the `predictions` table — all compute
    happens in the scheduler (post-fetch jobs) or on demand via the admin
    "Recompute" button. If a row is missing the dashboard renders '—'; the
    next scheduled tick (or a manual recompute) will fill it in.

    The ``use_cache`` argument is retained for call-site compatibility but
    is effectively always True now.
    """
    if not matches:
        return {}
    return _load_cached(conn, matches)


def _build_rows(matches: list[Match], picks, evaluate: bool, model: dict | None = None) -> list[dict]:
    rows = []
    for m in matches:
        cells = []
        predictor_details = []
        p_home_by_predictor: dict[str, float] = {}
        winner_id = _winner_id(m) if evaluate else None
        for name in PREDICTOR_NAMES:
            picked, prob = picks.get((m.id, name), (None, None))
            if picked is None or prob is None:
                cells.append({"team": "—", "prob": None, "correct": None})
                predictor_details.append({"name": name, "team": None, "prob": None,
                                          "correct": None, "picked_id": None})
                continue
            team_name = m.home_team.name if picked == m.home_team.id else m.away_team.name
            correct = (picked == winner_id) if winner_id else None
            cell = {"team": team_name, "prob": prob, "correct": correct}
            cells.append(cell)
            predictor_details.append({"name": name, "team": team_name, "prob": prob,
                                       "correct": correct, "picked_id": picked})
            p_home_by_predictor[name] = prob if picked == m.home_team.id else 1 - prob

        # Prefer the cached recommendation (freeze-locked) when present.
        # Fall back to live computation only if nothing has been stored yet —
        # _compute_and_store will persist it on the next write pass.
        rec_cached = picks.get((m.id, "recommendation"))
        if rec_cached and rec_cached[0] is not None:
            rec_team_id, rec_prob = rec_cached
            team_name = m.home_team.name if rec_team_id == m.home_team.id else m.away_team.name
            rec = {"team": team_name, "prob": rec_prob,
                   "correct": (rec_team_id == winner_id) if winner_id else None,
                   "picked_id": rec_team_id}
        elif model and p_home_by_predictor:
            p_home = recommender.predict_p_home(model, p_home_by_predictor)
            if p_home >= 0.5:
                rec_team_id, rec = m.home_team.id, {"team": m.home_team.name, "prob": p_home}
            else:
                rec_team_id, rec = m.away_team.id, {"team": m.away_team.name, "prob": 1 - p_home}
            rec["correct"] = (rec_team_id == winner_id) if winner_id else None
            rec["picked_id"] = rec_team_id
        else:
            rec = {"team": "—", "prob": None, "correct": None, "picked_id": None}
            rec_team_id = None
        rec["tier"] = _tier(rec.get("prob"))
        cells.append(rec)

        # Consensus: how many of the base predictors picked the same team as recommendation?
        agree = sum(1 for d in predictor_details
                    if d["picked_id"] is not None and d["picked_id"] == rec_team_id)
        opined = sum(1 for d in predictor_details if d["picked_id"] is not None)

        rows.append({
            "match": m,
            "picks": cells,
            "main_pick": rec,
            "predictor_details": predictor_details,
            "consensus_agree": agree,
            "consensus_opined": opined,
        })
    return rows


def _accuracy(rows: list[dict]) -> list[dict]:
    totals = [{"correct": 0, "scored": 0} for _ in COLUMN_NAMES]
    for r in rows:
        for i, p in enumerate(r["picks"]):
            if p["correct"] is not None:
                totals[i]["scored"] += 1
                if p["correct"]:
                    totals[i]["correct"] += 1
    return totals


def _tier_totals(results: list[dict]) -> dict[str, dict]:
    """Final Tip record per confidence tier across the viewed season's
    completed rounds. Only scored picks (non-draws with a stored tip) count."""
    totals = {t: {"correct": 0, "scored": 0} for t in ("banker", "lean", "coinflip")}
    for r in results:
        for row in r["matches"]:
            mp = row["main_pick"]
            if mp.get("tier") and mp.get("correct") is not None:
                totals[mp["tier"]]["scored"] += 1
                if mp["correct"]:
                    totals[mp["tier"]]["correct"] += 1
    return totals


def _sum_accuracy(per_round: list[list[dict]]) -> list[dict]:
    totals = [{"correct": 0, "scored": 0} for _ in COLUMN_NAMES]
    for acc in per_round:
        for i, a in enumerate(acc):
            totals[i]["correct"] += a["correct"]
            totals[i]["scored"] += a["scored"]
    return totals


def _stats_updated(conn) -> str | None:
    """Sydney-local time of the last successful prediction recompute, for the
    header status line. None if no recompute has ever been logged."""
    row = conn.execute(
        """SELECT finished_at FROM scrape_runs
           WHERE kind IN ('recompute', 'recompute_upcoming')
             AND status = 'ok' AND finished_at IS NOT NULL
           ORDER BY id DESC LIMIT 1""").fetchone()
    if not row:
        return None
    try:
        dt = datetime.strptime(row["finished_at"], "%Y-%m-%d %H:%M:%S") \
                     .replace(tzinfo=timezone.utc).astimezone(SYDNEY_TZ)
    except ValueError:
        return None
    return f"{dt:%a %-d %b}, {dt:%-I:%M%p}".replace("AM", "am").replace("PM", "pm")


def _available_seasons(conn) -> list[int]:
    return [r["season"] for r in conn.execute(
        """SELECT DISTINCT season FROM matches
           WHERE completed = 1 ORDER BY season DESC""")]


@bp.route("/")
def dashboard():
    # closing() guarantees the connection is released even if a query throws —
    # a leaked connection can hold a lock that starves the other worker.
    with closing(connect()) as conn:
        pick = _pick_round(conn)

        seasons = _available_seasons(conn)
        requested = request.args.get("season", type=int)
        current_season = pick[0] if pick else (seasons[0] if seasons else None)
        view_season = requested if requested in seasons else current_season

        model = recommender.load_model(conn)

        # The Grand Final is played and nothing is pending — show the sign-off
        # message instead of re-showing the last round (it's already in History).
        # Keyed on the GF so the gap between prelims and the GF being drawn
        # (its teams are TBD until then) doesn't look like the season ended.
        season_over = bool(view_season == current_season and view_season and conn.execute(
            """SELECT 1 FROM matches WHERE season=? AND round=? AND completed=1
               AND NOT EXISTS (SELECT 1 FROM matches WHERE season=? AND completed=0)""",
            (view_season, GRAND_FINAL_ROUND, view_season),
        ).fetchone())

        upcoming_rows = []
        upcoming_round = None
        if pick and pick[0] == view_season and not season_over:
            season, upcoming_round = pick
            upcoming = _load_round(conn, season, upcoming_round)
            upcoming_picks = _round_predictions(conn, upcoming, use_cache=False)
            upcoming_rows = _build_rows(upcoming, upcoming_picks, evaluate=False, model=model)

        completed_rounds = [
            r["round"] for r in conn.execute(
                """SELECT DISTINCT round FROM matches
                   WHERE season=? AND completed=1 ORDER BY round DESC""",
                (view_season,),
            )
        ] if view_season else []

        results = []
        per_round_accuracy = []
        for rn in completed_rounds:
            matches = _load_round(conn, view_season, rn)
            picks = _round_predictions(conn, matches, use_cache=True)
            rows = _build_rows(matches, picks, evaluate=True, model=model)
            acc = _accuracy(rows)
            per_round_accuracy.append(acc)
            results.append({"round": rn, "matches": rows, "accuracy": acc,
                            "is_finals": rn in FINALS})

        season_totals = _sum_accuracy(per_round_accuracy)
        stats_updated = _stats_updated(conn)
        summary_ids = {r[0] for r in conn.execute("SELECT match_id FROM match_summaries")}

    return render_template(
        "dashboard.html",
        empty=(view_season is None),
        season=view_season,
        round=upcoming_round,
        season_over=season_over,
        predictor_names=COLUMN_NAMES,
        display_names=DISPLAY_NAMES,
        matches=upcoming_rows,
        results=results,
        season_totals=season_totals,
        seasons=seasons,
        model=model,
        stats_updated=stats_updated,
        tier_totals=_tier_totals(results),
        summary_ids=summary_ids,
    )


@bp.route("/match/<int:match_id>")
def match_summary(match_id: int):
    """Post-game summary page, rendered from the stored facts (nrltip.summaries)."""
    from app import charts
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT facts_json, text_json, generated_at FROM match_summaries WHERE match_id = ?",
            (match_id,)).fetchone()
    if row is None:
        abort(404)
    facts = json.loads(row["facts_json"])
    kickoff = datetime.fromisoformat(facts["match"]["kickoff_utc"].replace("Z", "+00:00"))
    if kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=timezone.utc)
    return render_template(
        "match_summary.html",
        f=facts, m=facts["match"], paragraphs=json.loads(row["text_json"]),
        kickoff_local=kickoff.astimezone(SYDNEY_TZ),
        progression=charts.score_progression(facts),
        splits=charts.stat_splits(facts),
        performers=charts.performer_bars(facts),
        momentum=charts.momentum(facts),
        periods=charts.periods(facts),
        discipline=charts.mirrored(facts.get("discipline", [])),
        battles=charts.battles(facts),
        tip_strip=charts.tip_strip(facts, DISPLAY_NAMES),
        h2h=charts.head_to_head(facts),
        display_names=DISPLAY_NAMES,
        generated_at=row["generated_at"],
    )
