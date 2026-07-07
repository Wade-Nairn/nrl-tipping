"""Weekly fetcher — pulls the current NRL season from TheSportsDB.

API: https://www.thesportsdb.com/api/v1/json/3/eventsseason.php?id=4416&s=YEAR
League id 4416 = Australian National Rugby League. Returns one record per match
with kickoff, teams, score, status, venue, round. We upsert by
(season, round, home_team_id, away_team_id) so re-running is idempotent and
seeded matches get their scores filled in once they're played.

Round 500 = pre-season trials/World Club Challenge; skipped.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone

from nrltip.db import connect, init_schema
from nrltip.ingest import get_with_retry

API_URL = "https://www.thesportsdb.com/api/v1/json/3/eventsseason.php"
LEAGUE_ID = 4416
SKIP_ROUNDS = {500}  # pre-season / WCC

# TheSportsDB uses slightly different team names than uselessnrlstats; map to ours.
TEAM_ALIASES = {
    "Cronulla Sharks": "Cronulla Sutherland Sharks",
    "Manly Sea Eagles": "Manly Warringah Sea Eagles",
    "St. George Illawara Dragons": "St George Illawarra Dragons",
}


def _resolve_team_id(team_id_map: dict[str, int], name: str) -> int | None:
    return team_id_map.get(TEAM_ALIASES.get(name, name))


def _parse_kickoff(event: dict) -> str:
    # strTimestamp is "YYYY-MM-DDTHH:MM:SS" in UTC; preserve as ISO string.
    ts = event.get("strTimestamp")
    if ts:
        return ts
    # Fallback: dateEvent + strTime
    date = event.get("dateEvent")
    time = event.get("strTime") or "19:30:00"
    return f"{date}T{time}"


def fetch(season: int | None = None, db_path=None) -> dict:
    if season is None:
        season = datetime.now(timezone.utc).year

    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()

    url = f"{API_URL}?id={LEAGUE_ID}&s={season}"
    print(f"  fetching {url}", file=sys.stderr)
    r = get_with_retry(url, timeout=30)
    r.raise_for_status()
    events = r.json().get("events") or []

    team_id_map = {row["name"]: row["id"] for row in cur.execute("SELECT id, name FROM teams")}

    inserted = updated = skipped = 0
    for ev in events:
        round_raw = ev.get("intRound")
        if round_raw is None:
            skipped += 1
            continue
        round_num = int(round_raw)
        if round_num in SKIP_ROUNDS:
            skipped += 1
            continue

        home_id = _resolve_team_id(team_id_map, ev["strHomeTeam"])
        away_id = _resolve_team_id(team_id_map, ev["strAwayTeam"])
        if home_id is None or away_id is None:
            print(f"  ! unknown team: {ev['strHomeTeam']} vs {ev['strAwayTeam']}", file=sys.stderr)
            skipped += 1
            continue

        kickoff = _parse_kickoff(ev)
        venue = ev.get("strVenue")
        completed = 1 if ev.get("strStatus") == "Match Finished" else 0
        home_score = int(ev["intHomeScore"]) if ev.get("intHomeScore") not in (None, "") else None
        away_score = int(ev["intAwayScore"]) if ev.get("intAwayScore") not in (None, "") else None

        # Match on round OR same-day fixture: sources number finals rounds
        # differently, and matching by date stops the same physical match
        # being inserted twice under two round numbers.
        existing = cur.execute(
            """SELECT id, completed FROM matches
               WHERE season = ? AND home_team_id = ? AND away_team_id = ?
                 AND (round = ? OR date(kickoff_utc) = date(?))""",
            (season, home_id, away_id, round_num, kickoff),
        ).fetchone()

        if existing:
            if existing["completed"] and not completed:
                # Never regress: a stale payload must not flip a completed
                # match back to pending and wipe its scores.
                print(f"  ! stale payload for match {existing['id']} "
                      f"(stored completed, source says {ev.get('strStatus')!r}) — keeping stored result",
                      file=sys.stderr)
                skipped += 1
                continue
            cur.execute(
                """UPDATE matches
                   SET kickoff_utc = ?, venue = ?, home_score = ?, away_score = ?, completed = ?
                   WHERE id = ?""",
                (kickoff, venue, home_score, away_score, completed, existing["id"]),
            )
            updated += 1
        else:
            cur.execute(
                """INSERT INTO matches
                    (external_id, season, round, kickoff_utc, venue,
                     home_team_id, away_team_id, home_score, away_score, completed)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (None, season, round_num, kickoff, venue,
                 home_id, away_id, home_score, away_score, completed),
            )
            inserted += 1

    conn.commit()
    conn.close()
    return {"season": season, "inserted": inserted, "updated": updated, "skipped": skipped}


if __name__ == "__main__":
    print(fetch())
