"""Scrape team lists from nrl.com per-match pages.

For each match with a ``match_centre_url`` we fetch the page, parse the q-data
JSON blob, and extract ``match.homeTeam.players`` + ``match.awayTeam.players``.

Each player is matched against the local ``players`` table by lowercase
"firstname lastname". Players we don't recognise (academy call-ups, fringe
NRL players not yet rated) are skipped — they'd contribute nothing to the
rating-based predictor anyway.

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

BASE = "https://www.nrl.com"
USER_AGENT = "Mozilla/5.0 (compatible; nrl-tipping/0.1)"
_QDATA_RE = re.compile(r'q-data="([^"]+)"')


def _normalise_name(first: str, last: str) -> str:
    s = f"{first.strip()} {last.strip()}".lower()
    s = re.sub(r"[^\w\s'-]", "", s)
    s = re.sub(r"\s+", " ", s)
    return s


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


def fetch(season: int | None = None, round_num: int | None = None,
          db_path=None, delay: float = 0.5) -> dict:
    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()

    matches = _pick_matches(conn, season, round_num)
    if not matches:
        conn.close()
        return {"matches_processed": 0, "players_inserted": 0,
                "missing_players": 0, "missing_url": 0}

    name_to_player_id = {row["name_key"]: row["id"]
                         for row in cur.execute("SELECT id, name_key FROM players")}

    processed = inserted = missing_player = 0
    for m in matches:
        url = m["match_centre_url"]
        if not url:
            continue
        full_url = url if url.startswith("http") else BASE + url
        match_data = _scrape_one(full_url)
        if match_data is None:
            print(f"  ! could not fetch {full_url}", file=sys.stderr)
            continue

        # Parse the new lineup BEFORE touching the DB, so an empty or
        # not-yet-posted payload can't wipe a previously-scraped team list.
        raw_players = 0
        to_insert: list[tuple] = []
        for side, team_id in (("homeTeam", m["home_team_id"]),
                              ("awayTeam", m["away_team_id"])):
            for p in match_data.get(side, {}).get("players", []):
                raw_players += 1
                first = p.get("firstName") or ""
                last = p.get("lastName") or ""
                key = _normalise_name(first, last)
                player_id = name_to_player_id.get(key)
                if player_id is None:
                    missing_player += 1
                    continue
                to_insert.append(
                    (m["id"], team_id, player_id,
                     p.get("number"), p.get("position"),
                     1 if p.get("isOnField") else 0))

        if raw_players < 26 or not to_insert:  # 13 on-field per side minimum
            print(f"  ! match {m['id']}: lineup looks incomplete "
                  f"({raw_players} listed, {len(to_insert)} recognised) — keeping existing list",
                  file=sys.stderr)
            continue

        # Replace inside one transaction so a failure can't leave the list wiped.
        cur.execute("DELETE FROM match_players WHERE match_id = ?", (m["id"],))
        cur.executemany(
            """INSERT OR REPLACE INTO match_players
                (match_id, team_id, player_id, jersey_number, position, is_on_field)
               VALUES (?, ?, ?, ?, ?, ?)""",
            to_insert,
        )
        inserted += len(to_insert)
        processed += 1
        conn.commit()
        time.sleep(delay)

    conn.close()
    return {"matches_processed": processed,
            "players_inserted": inserted,
            "missing_players": missing_player}


if __name__ == "__main__":
    print(fetch())
