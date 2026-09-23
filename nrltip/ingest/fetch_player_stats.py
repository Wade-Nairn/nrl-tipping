"""Scrape per-player match stats from nrl.com match centres.

Completed match-centre pages carry ``match.stats.players.{homeTeam,awayTeam}``
— one box score per player keyed by nrl.com ``playerId``. Names come from
``match.{homeTeam,awayTeam}.players``. Players who didn't take the field
(``minutesPlayed == 0``, e.g. 18th/19th men) are skipped.

By default every completed match with a match-centre URL but no stats yet is
fetched, so the weekly job picks up the last round plus any gaps. Seasons
seeded from uselessnrlstats have no URLs; ``backfill_urls`` fills them from
the nrl.com draw without touching scores or kickoffs.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta

from nrltip.db import connect, init_schema
from nrltip.ingest.fetch_team_lists import BASE, _scrape_one
from nrltip.ingest.player_ids import PlayerResolver

# player_match_stats column -> nrl.com stat key
STAT_FIELDS: dict[str, str] = {
    "minutes": "minutesPlayed",
    "run_metres": "allRunMetres",
    "post_contact_metres": "postContactMetres",
    "line_breaks": "lineBreaks",
    "line_break_assists": "lineBreakAssists",
    "tackle_breaks": "tackleBreaks",
    "tries": "tries",
    "try_assists": "tryAssists",
    "offloads": "offloads",
    "tackles": "tacklesMade",
    "missed_tackles": "missedTackles",
    "errors": "errors",
    "penalties": "penalties",
    "kick_metres": "kickMetres",
    "kicks_defused": "kicksDefused",
    "intercepts": "intercepts",
    "fantasy_points": "fantasyPointsTotal",
}

_COLS = ", ".join(STAT_FIELDS)
_SQL_INSERT = (f"INSERT OR REPLACE INTO player_match_stats "
               f"(match_id, team_id, player_id, {_COLS}) "
               f"VALUES (?, ?, ?, {', '.join('?' * len(STAT_FIELDS))})")


def parse_stats(match_data: dict, home_team_id: int, away_team_id: int,
                resolver: PlayerResolver) -> list[tuple]:
    """Turn one match-centre payload into player_match_stats rows (without
    match_id). Returns [] when the payload has no player stats yet."""
    players = (match_data.get("stats") or {}).get("players") or {}
    rows: list[tuple] = []
    for side, team_id in (("homeTeam", home_team_id), ("awayTeam", away_team_id)):
        names = {p.get("playerId"): p
                 for p in (match_data.get(side) or {}).get("players", [])}
        for st in players.get(side) or []:
            if not st.get("minutesPlayed"):
                continue
            info = names.get(st.get("playerId"))
            if info is None:
                continue
            player_id = resolver.resolve(
                st.get("playerId"), info.get("firstName") or "",
                info.get("lastName") or "", team_id, info.get("position"))
            if player_id is None:
                continue
            rows.append((team_id, player_id,
                         *(st.get(key) for key in STAT_FIELDS.values())))
    return rows


def fetch(season: int | None = None, round_num: int | None = None,
          db_path=None, delay: float = 0.3, refetch: bool = False) -> dict:
    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()

    where = ["m.completed = 1", "m.match_centre_url IS NOT NULL"]
    params: list = []
    if season is not None:
        where.append("m.season = ?")
        params.append(season)
    if round_num is not None:
        where.append("m.round = ?")
        params.append(round_num)
    if not refetch:
        where.append("NOT EXISTS (SELECT 1 FROM player_match_stats s WHERE s.match_id = m.id)")
    matches = cur.execute(
        f"""SELECT m.id, m.home_team_id, m.away_team_id, m.match_centre_url
            FROM matches m WHERE {' AND '.join(where)} ORDER BY m.kickoff_utc""",
        params,
    ).fetchall()

    resolver = PlayerResolver(cur)
    processed = rows_written = failed = 0
    for m in matches:
        url = m["match_centre_url"]
        full_url = url if url.startswith("http") else BASE + url
        try:
            match_data = _scrape_one(full_url)
        except Exception as e:  # one bad page shouldn't sink a season backfill
            print(f"  ! match {m['id']}: {e}", file=sys.stderr)
            match_data = None
        rows = parse_stats(match_data, m["home_team_id"], m["away_team_id"],
                           resolver) if match_data else []
        if len(rows) < 26:  # 13 per side minimum
            print(f"  ! match {m['id']}: no usable stats ({len(rows)} rows) at {full_url}",
                  file=sys.stderr)
            failed += 1
        else:
            cur.execute("DELETE FROM player_match_stats WHERE match_id = ?", (m["id"],))
            cur.executemany(_SQL_INSERT, [(m["id"], *r) for r in rows])
            conn.commit()
            processed += 1
            rows_written += len(rows)
        time.sleep(delay)

    conn.commit()
    conn.close()
    return {"matches_processed": processed, "rows_written": rows_written,
            "failed": failed, "new_players": resolver.inserted}


def backfill_urls(season: int, db_path=None) -> dict:
    """Fill ``matches.match_centre_url`` for a season from the nrl.com draw.

    Only sets the URL where it's NULL; never inserts matches or changes scores.
    Fixtures are matched on home/away team and kickoff within a day, not
    round number, because seeded seasons may number rounds differently."""
    from nrltip.ingest.fetch_nrl import MAX_ROUND, NICKNAME_TO_TEAM, _fetch_round
    from nrltip.rounds import round_from_title

    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()
    team_id_map = {r["name"]: r["id"] for r in cur.execute("SELECT id, name FROM teams")}
    stored = cur.execute(
        """SELECT id, home_team_id, away_team_id, kickoff_utc FROM matches
           WHERE season = ? AND match_centre_url IS NULL""", (season,),
    ).fetchall()

    def _ko(s: str) -> datetime:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)

    filled = unmatched = 0
    for round_num in range(1, MAX_ROUND + 1):
        fixtures = _fetch_round(season, round_num)
        if not fixtures or round_from_title(fixtures[0].get("roundTitle")) != round_num:
            break
        for f in fixtures:
            url = f.get("matchCentreUrl")
            kickoff = (f.get("clock") or {}).get("kickOffTimeLong")
            home = team_id_map.get(NICKNAME_TO_TEAM.get(f["homeTeam"].get("nickName", "")))
            away = team_id_map.get(NICKNAME_TO_TEAM.get(f["awayTeam"].get("nickName", "")))
            if not (url and kickoff and home and away):
                continue
            ko = _ko(kickoff)
            hit = next((r for r in stored
                        if r["home_team_id"] == home and r["away_team_id"] == away
                        and abs(_ko(r["kickoff_utc"]) - ko) <= timedelta(days=1)), None)
            if hit is None:
                unmatched += 1
                continue
            cur.execute("UPDATE matches SET match_centre_url = ? "
                        "WHERE id = ? AND match_centre_url IS NULL", (url, hit["id"]))
            filled += cur.rowcount
    conn.commit()
    conn.close()
    return {"season": season, "filled": filled, "unmatched": unmatched}


if __name__ == "__main__":
    print(fetch())
