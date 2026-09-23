"""Long-running scheduler. Weekly fetch Monday 01:00, player ratings nightly
03:00, team lists Tue/Sat (Sydney time).

Intended as a docker-compose sidecar — gunicorn shouldn't host this directly
because every worker would spin up its own scheduler. Run via:
    python -m nrltip schedule
"""
from __future__ import annotations

import logging
import signal
import sys

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

log = logging.getLogger("nrltip.scheduler")


def _weekly_results_job(trigger: str = "scheduled") -> None:
    """Monday: fetch latest results, player ratings + match stats, refresh cache,
    retrain recommender."""
    from datetime import datetime, timezone
    from nrltip.db import connect
    from nrltip.ingest.fetch_nrl import fetch as fetch_results
    from nrltip.ingest.fetch_player_ratings import fetch as fetch_players
    from nrltip.ingest.fetch_player_stats import fetch as fetch_player_stats
    from nrltip.recompute import recompute, recompute_upcoming
    from nrltip import recommender
    from nrltip.scrape_log import scrape_run

    year = datetime.now(timezone.utc).year
    log.info("=== weekly results job starting (season=%s, trigger=%s) ===", year, trigger)
    try:
        with scrape_run("fetch_nrl", trigger, {"season": year}) as run:
            run.summary = fetch_results(year)
        log.info("fetch results ok: %s", run.summary)
    except Exception:
        log.exception("results fetch failed — aborting downstream steps")
        return

    try:
        with scrape_run("fetch_player_ratings", trigger) as run:
            run.summary = fetch_players()
        log.info("fetch players ok: %s", run.summary)
    except Exception:
        log.exception("player ratings fetch failed — continuing")

    try:
        with scrape_run("fetch_player_stats", trigger, {"season": year}) as run:
            run.summary = fetch_player_stats(year)
        log.info("fetch player stats ok: %s", run.summary)
    except Exception:
        log.exception("player stats fetch failed — continuing")

    try:
        with scrape_run("recompute", trigger, {"season": year}) as run:
            run.summary = recompute(year)
        log.info("recompute ok: %s", run.summary)
    except Exception:
        log.exception("recompute failed — skipping retrain")
        return

    try:
        with scrape_run("recompute_upcoming", trigger, {"season": year}) as run:
            run.summary = recompute_upcoming(year)
        log.info("recompute upcoming ok: %s", run.summary)
    except Exception:
        log.exception("upcoming recompute failed — continuing")

    try:
        conn = connect()
        trained = recommender.train(conn, last_n=3, persist=True)
        conn.close()
        top = sorted(trained["weights"].items(), key=lambda kv: -abs(kv[1]))[:3]
        log.info("recommender retrained: n=%d, intercept=%+.3f, top=%s",
                 trained["n_training_matches"], trained["intercept"],
                 ", ".join(f"{k}={v:+.2f}" for k, v in top))
    except Exception:
        log.exception("recommender retrain failed")


def _player_ratings_job(trigger: str = "scheduled") -> None:
    """Nightly: snapshot zerotackle's live player ratings into history, then
    refresh unlocked upcoming picks. The ratings move with every fan vote, so
    a nightly snapshot gives each match the freshest pre-kickoff view."""
    from nrltip.ingest.fetch_player_ratings import fetch
    from nrltip.recompute import recompute_upcoming
    from nrltip.scrape_log import scrape_run
    log.info("=== nightly player ratings job starting (trigger=%s) ===", trigger)
    try:
        with scrape_run("fetch_player_ratings", trigger) as run:
            run.summary = fetch()
        log.info("fetch players ok: %s", run.summary)
    except Exception:
        log.exception("player ratings fetch failed — skipping upcoming recompute")
        return

    try:
        with scrape_run("recompute_upcoming", trigger, {"after": "player_ratings"}) as run:
            run.summary = recompute_upcoming()
        log.info("recompute upcoming ok: %s", run.summary)
    except Exception:
        log.exception("upcoming recompute failed")


def _pre_kickoff_job(trigger: str = "scheduled") -> None:
    """Every 10 min: for matches ~50 min from kickoff, grab the confirmed 17
    and latest odds, then re-tip (see nrltip.prekickoff)."""
    from nrltip import prekickoff
    from nrltip.db import connect
    from nrltip.scrape_log import scrape_run
    from datetime import datetime, timezone
    conn = connect()
    due = prekickoff.due_matches(conn, datetime.now(timezone.utc))
    conn.close()
    if not due:
        return  # quiet tick — don't flood scrape_runs
    log.info("=== pre-kickoff refresh for matches %s ===", due)
    try:
        with scrape_run("pre_kickoff", trigger, {"matches": due}) as run:
            run.summary = prekickoff.run()
        log.info("pre-kickoff ok: %s", run.summary)
    except Exception:
        log.exception("pre-kickoff refresh failed")


def _team_lists_job(label: str, trigger: str = "scheduled") -> None:
    """Tuesday + Saturday: fetch the upcoming round's team lists, then refresh
    the upcoming round's predictions so the dashboard reflects the new info."""
    from nrltip.ingest.fetch_team_lists import fetch
    from nrltip.recompute import recompute_upcoming
    from nrltip.scrape_log import scrape_run
    log.info("=== team lists job (%s, trigger=%s) starting ===", label, trigger)
    try:
        with scrape_run("fetch_team_lists", trigger, {"label": label}) as run:
            run.summary = fetch()
        log.info("team lists ok: %s", run.summary)
    except Exception:
        log.exception("team lists fetch failed — skipping upcoming recompute")
        return

    try:
        with scrape_run("recompute_upcoming", trigger, {"after": "team_lists"}) as run:
            run.summary = recompute_upcoming()
        log.info("recompute upcoming ok: %s", run.summary)
    except Exception:
        log.exception("upcoming recompute failed")


def run_forever() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Schema setup once per process (scrape_log no longer re-runs it per call).
    from nrltip.db import connect, init_schema
    conn = connect()
    init_schema(conn)
    conn.close()

    # coalesce + a 1h grace window: if the process stalls over a cron instant
    # (long job, host suspend), the job fires once late instead of being
    # skipped. A process that was fully down at the instant still misses (the
    # job store is in-memory) — the admin page's freshness warning covers that.
    scheduler = BlockingScheduler(
        timezone="Australia/Sydney",
        job_defaults={"coalesce": True, "misfire_grace_time": 3600},
    )
    scheduler.add_job(
        _weekly_results_job,
        CronTrigger(day_of_week="mon", hour=1, minute=0),
        id="weekly-results", replace_existing=True,
    )
    scheduler.add_job(
        lambda: _team_lists_job("Tue evening"),
        CronTrigger(day_of_week="tue", hour=21, minute=0),
        id="team-lists-tue", replace_existing=True,
    )
    scheduler.add_job(
        lambda: _team_lists_job("Sat morning"),
        CronTrigger(day_of_week="sat", hour=9, minute=0),
        id="team-lists-sat", replace_existing=True,
    )
    scheduler.add_job(
        _pre_kickoff_job,
        CronTrigger(minute="*/10"),
        id="pre-kickoff", replace_existing=True,
    )
    scheduler.add_job(
        _player_ratings_job,
        CronTrigger(hour=3, minute=0),
        id="nightly-player-ratings", replace_existing=True,
    )
    log.info("scheduler started — jobs: Mon 01:00 results+ratings+stats, "
             "daily 03:00 player ratings, every 10 min pre-kickoff lists+odds, "
             "Tue 21:00 / Sat 09:00 team lists (Australia/Sydney). "
             "Deploys/restarts no longer trigger data updates; use the admin "
             "Recompute button or the CLI for ad-hoc refresh.")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        pass
