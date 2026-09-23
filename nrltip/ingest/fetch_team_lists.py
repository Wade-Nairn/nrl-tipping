"""Scrape team lists from nrl.com per-match pages.

For each match with a ``match_centre_url`` we fetch the page, parse the q-data
JSON blob, and extract ``match.homeTeam.players`` + ``match.awayTeam.players``.

Each player is resolved to the local ``players`` table by nrl.com player id,
then by lowercase "firstname lastname" (see ``player_ids``). Players we've
never seen (academy call-ups, fringe players zerotackle doesn't rate) get an
unrated row so the Player Form predictor still sees the full lineup.

By default we fetch only the upcoming round; pass ``season`` + ``round_num``
to scrape a specific one for backfill/testing.
"""
from __future__ import annotations

import html as ihtml
import json
import re
import sys
import time
from datetime import datetime, timezone

from nrltip.db import connect, init_schema
from nrltip.ingest import get_with_retry
from nrltip.ingest.player_ids import PlayerResolver

BASE = "https://www.nrl.com"
USER_AGENT = "Mozilla/5.0 (compatible; nrl-tipping/0.1)"
_QDATA_RE = re.compile(r'q-data="([^"]+)"')


def _scrape_one(url: str) -> dict | None:
    r = get_with_retry(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    if r.status_code != 200:
        return None
    # nrl.com renders multiple q-data attributes; the match payload is the one
    # containing a "match" key.
    for raw in _QDATA_RE.findall(r.text):
        try:
            data = json.loads(ihtml.unescape(raw))
        except json.JSONDecodeError:
            continue
        if "match" in data:
            return data["match"]
    return None


def _pick_matches(conn, season: int | None, round_num: int | None) -> list:
    if season is not None and round_num is not None:
        return conn.execute(
            """SELECT id, season, round, kickoff_utc, home_team_id, away_team_id,
                      match_centre_url
               FROM matches WHERE season=? AND round=? AND match_centre_url IS NOT NULL
               ORDER BY kickoff_utc""", (season, round_num),
        ).fetchall()

    # Default: the next round's worth of matches with a URL. datetime()
    # normalises the mixed kickoff formats (Z-suffixed vs naive) so this isn't
    # a raw string comparison.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    nxt = conn.execute(
        """SELECT season, round FROM matches
           WHERE completed=0 AND datetime(kickoff_utc) >= datetime(?)
             AND match_centre_url IS NOT NULL
           ORDER BY kickoff_utc ASC LIMIT 1""", (now,),
    ).fetchone()
    if not nxt:
        return []
    return conn.execute(
        """SELECT id, season, round, kickoff_utc, home_team_id, away_team_id,
                  match_centre_url
           FROM matches WHERE season=? AND round=? AND match_centre_url IS NOT NULL
           ORDER BY kickoff_utc""", (nxt["season"], nxt["round"]),
    ).fetchall()


def parse_lineup(match_data: dict, home_team_id: int, away_team_id: int,
                 resolver: PlayerResolver) -> tuple[list[tuple], int]:
    """Return ([(team_id, player_id, jersey, position, is_on_field)], n_listed)
    from a match-centre payload (live or archived)."""
    rows: list[tuple] = []
    listed = 0
    for side, team_id in (("homeTeam", home_team_id), ("awayTeam", away_team_id)):
        for p in (match_data.get(side) or {}).get("players", []):
            listed += 1
            player_id = resolver.resolve(
                p.get("playerId"), p.get("firstName") or "",
                p.get("lastName") or "", team_id, p.get("position"))
            if player_id is not None:
                rows.append((team_id, player_id, p.get("number"), p.get("position"),
                             1 if p.get("isOnField") else 0))
    return rows, listed


def save_snapshot(cur, match_id: int, lineup: list[tuple], captured_at: str,
                  source: str) -> None:
    cur.executemany(
        """INSERT OR IGNORE INTO team_list_snapshots
            (match_id, team_id, player_id, jersey_number, position, captured_at, source)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        [(match_id, t, pid, num, pos, captured_at, source)
         for t, pid, num, pos, _ in lineup])


def fetch(season: int | None = None, round_num: int | None = None,
          db_path=None, delay: float = 0.5,
          match_ids: list[int] | None = None) -> dict:
    """Refresh team lists. Default: the upcoming round, skipping matches that
    have kicked off so ``match_players`` keeps the last pre-kickoff list.
    ``season``+``round_num`` or ``match_ids`` select explicitly (backfills and
    the pre-kickoff job). Every successful scrape is also appended to
    ``team_list_snapshots``."""
    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()

    if match_ids:
        matches = conn.execute(
            f"""SELECT id, season, round, kickoff_utc, home_team_id, away_team_id,
                       match_centre_url
                FROM matches WHERE id IN ({','.join('?' * len(match_ids))})
                  AND match_centre_url IS NOT NULL ORDER BY kickoff_utc""",
            match_ids,
        ).fetchall()
    else:
        matches = _pick_matches(conn, season, round_num)
        if season is None or round_num is None:
            now = datetime.now(timezone.utc)
            matches = [m for m in matches if _kickoff(m["kickoff_utc"]) > now]
    if not matches:
        conn.close()
        return {"matches_processed": 0, "players_inserted": 0,
                "missing_players": 0, "missing_url": 0}

    resolver = PlayerResolver(cur)

    processed = inserted = missing_player = 0
    for m in matches:
        full_url = m["match_centre_url"]
        full_url = full_url if full_url.startswith("http") else BASE + full_url
        match_data = _scrape_one(full_url)
        if match_data is None:
            print(f"  ! could not fetch {full_url}", file=sys.stderr)
            continue

        # Parse the new lineup BEFORE touching the DB, so an empty or
        # not-yet-posted payload can't wipe a previously-scraped team list.
        lineup, listed = parse_lineup(match_data, m["home_team_id"],
                                      m["away_team_id"], resolver)
        missing_player += listed - len(lineup)
        if listed < 26 or not lineup:  # 13 on-field per side minimum
            print(f"  ! match {m['id']}: lineup looks incomplete "
                  f"({listed} listed, {len(lineup)} recognised) — keeping existing list",
                  file=sys.stderr)
            continue

        captured_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        save_snapshot(cur, m["id"], lineup, captured_at, "nrl.com")
        # Replace inside one transaction so a failure can't leave the list wiped.
        cur.execute("DELETE FROM match_players WHERE match_id = ?", (m["id"],))
        cur.executemany(
            """INSERT OR REPLACE INTO match_players
                (match_id, team_id, player_id, jersey_number, position, is_on_field)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [(m["id"], *row) for row in lineup],
        )
        inserted += len(lineup)
        processed += 1
        conn.commit()
        time.sleep(delay)

    conn.close()
    return {"matches_processed": processed,
            "players_inserted": inserted,
            "missing_players": missing_player,
            "new_players": resolver.inserted}


def _kickoff(s: str) -> datetime:
    ko = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return ko if ko.tzinfo else ko.replace(tzinfo=timezone.utc)


if __name__ == "__main__":
    print(fetch())
