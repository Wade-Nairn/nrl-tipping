"""Pre-kickoff refresh: final team list + latest odds, then re-tip.

NRL confirms each side's final 17 one hour before kickoff. The scheduler
calls ``run()`` every 10 minutes; any match kicking off 40–60 minutes from
now that hasn't had a post-announcement capture gets its team list and odds
re-scraped, and the upcoming round's unlocked predictions are recomputed.
Picks stay editable until kickoff, when the freeze takes over.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from nrltip.db import connect

LEAD_MIN = timedelta(minutes=40)
LEAD_MAX = timedelta(minutes=60)


def due_matches(conn, now: datetime) -> list[int]:
    fmt = "%Y-%m-%d %H:%M:%S"
    return [r["id"] for r in conn.execute(
        """SELECT m.id FROM matches m
           WHERE m.completed = 0 AND m.match_centre_url IS NOT NULL
             AND datetime(m.kickoff_utc) > datetime(?)
             AND datetime(m.kickoff_utc) <= datetime(?)
             AND NOT EXISTS (
                 SELECT 1 FROM team_list_snapshots s
                 WHERE s.match_id = m.id AND s.source = 'nrl.com'
                   AND datetime(s.captured_at) >= datetime(m.kickoff_utc, '-60 minutes'))
           ORDER BY m.kickoff_utc""",
        ((now + LEAD_MIN).strftime(fmt), (now + LEAD_MAX).strftime(fmt)),
    )]


def run(now: datetime | None = None) -> dict:
    from nrltip.ingest.fetch_nrl import fetch_match
    from nrltip.ingest.fetch_team_lists import fetch as fetch_team_lists
    from nrltip.recompute import recompute_upcoming

    now = now or datetime.now(timezone.utc)
    conn = connect()
    ids = due_matches(conn, now)
    conn.close()
    if not ids:
        return {"matches": []}
    lists = fetch_team_lists(match_ids=ids)
    odds_rows = sum(fetch_match(mid).get("odds_rows", 0) for mid in ids)
    upcoming = recompute_upcoming()
    return {"matches": ids, "team_lists": lists, "odds_rows": odds_rows,
            "predictions_written": upcoming.get("predictions_written", 0)}
