"""Scrape zerotackle.com NRL player ratings into the `players` table.

Single HTML table with ~489 rows. Columns (verified against the live page):
    rank | name | team (full+nickname concatenated) | position | win % | rating

The "win %" column is stored in `players.percentile` as a 0-1 fraction (the
column name predates knowing what the source actually publishes).

We dedupe the team string (e.g. "Brisbane BroncosBroncos" -> "Brisbane Broncos"),
map to our teams table via aliases, and upsert by case-folded name_key so
repeat fetches stay idempotent. Each fetch also appends to
`player_rating_history` so ratings-as-of-a-date can be reconstructed.
"""
from __future__ import annotations

import re
import sys

from bs4 import BeautifulSoup

from nrltip.db import connect, init_schema
from nrltip.ingest import get_with_retry

URL = "https://www.zerotackle.com/nrl-player-ratings/overall/"
USER_AGENT = "Mozilla/5.0 (compatible; nrl-tipping/0.1)"

# Map zerotackle's team strings to our canonical team names.
TEAM_ALIASES = {
    "Sydney Roosters": "Sydney Roosters",
    "South Sydney Rabbitohs": "South Sydney Rabbitohs",
    "Brisbane Broncos": "Brisbane Broncos",
    "Penrith Panthers": "Penrith Panthers",
    "Parramatta Eels": "Parramatta Eels",
    "Melbourne Storm": "Melbourne Storm",
    "Cronulla Sharks": "Cronulla Sutherland Sharks",
    "Cronulla-Sutherland Sharks": "Cronulla Sutherland Sharks",
    "St George Illawarra Dragons": "St George Illawarra Dragons",
    "St. George Illawarra Dragons": "St George Illawarra Dragons",
    "Wests Tigers": "Wests Tigers",
    "Manly-Warringah Sea Eagles": "Manly Warringah Sea Eagles",
    "Manly Warringah Sea Eagles": "Manly Warringah Sea Eagles",
    "Manly Sea Eagles": "Manly Warringah Sea Eagles",
    "North Queensland Cowboys": "North Queensland Cowboys",
    "Canberra Raiders": "Canberra Raiders",
    "New Zealand Warriors": "New Zealand Warriors",
    "Newcastle Knights": "Newcastle Knights",
    "Gold Coast Titans": "Gold Coast Titans",
    "Canterbury-Bankstown Bulldogs": "Canterbury Bankstown Bulldogs",
    "Canterbury Bankstown Bulldogs": "Canterbury Bankstown Bulldogs",
    "Dolphins": "Dolphins",
}


def _normalise_name(name: str) -> str:
    """Lowercase, strip diacritics-free chars, single spaces."""
    name = name.strip().lower()
    name = re.sub(r"[^\w\s'-]", "", name)
    name = re.sub(r"\s+", " ", name)
    return name


def _dedupe_team_string(s: str) -> str:
    """zerotackle renders "Brisbane BroncosBroncos" or "Wests TigersWests Tigers".
    The trailing slug is the nickname (or full name) repeated. We find any suffix
    that appears twice consecutively at the end and drop one copy."""
    s = s.strip()
    n = len(s)
    for k in range(1, n // 2 + 1):
        if s[n - k:] == s[n - 2 * k:n - k]:
            return s[:n - k].rstrip()
    return s


def fetch(db_path=None, url: str | None = None) -> dict:
    target = url or URL
    print(f"  downloading {target}", file=sys.stderr)
    r = get_with_retry(target, headers={"User-Agent": USER_AGENT}, timeout=60)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    # Pick the ratings table by header content. The live URL only renders one
    # table, but mirrored copies (e.g. web.archive.org) wrap the page with an
    # outer calendar/UI table that comes first in document order.
    table = None
    for t in soup.find_all("table"):
        head = " ".join(th.get_text(strip=True) for th in t.find_all(["th", "td"])[:10])
        if "Player" in head and "Rating" in head:
            table = t
            break
    if table is None:
        raise RuntimeError("Could not find ratings table in response")
    tbody = table.find("tbody")
    if tbody is None:
        raise RuntimeError("No tbody in zerotackle table")

    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()
    team_id_map = {row["name"]: row["id"] for row in cur.execute("SELECT id, name FROM teams")}

    inserted = updated = skipped = 0
    for tr in tbody.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 6:
            continue
        try:
            name = tds[1].get_text(strip=True)
            team_raw = tds[2].get_text(strip=True)
            position = tds[3].get_text(strip=True)
            percentile_text = tds[4].get_text(strip=True).rstrip("%")
            rating_text = tds[5].get_text(strip=True).replace(",", "")
            rating = float(rating_text)
            percentile = float(percentile_text) / 100.0
        except (ValueError, IndexError):
            skipped += 1
            continue
        if not (0.0 <= percentile <= 1.0) or not (0.0 < rating < 10000):
            # Values outside plausible bands mean the table layout shifted —
            # skip rather than silently storing the wrong column.
            print(f"  ! implausible values for {name!r}: rating={rating}, "
                  f"win%={percentile} — skipping (layout change?)", file=sys.stderr)
            skipped += 1
            continue

        team_name = _dedupe_team_string(team_raw)
        canon_team = TEAM_ALIASES.get(team_name, team_name)
        team_id = team_id_map.get(canon_team)
        if team_id is None:
            print(f"  ! unknown team: {team_raw!r} -> {team_name!r}", file=sys.stderr)
            skipped += 1
            continue

        name_key = _normalise_name(name)
        existing = cur.execute(
            "SELECT id FROM players WHERE name_key = ?", (name_key,),
        ).fetchone()
        if existing:
            cur.execute(
                """UPDATE players SET name=?, team_id=?, position=?, rating=?,
                                       percentile=?, updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (name, team_id, position, rating, percentile, existing["id"]),
            )
            player_id = existing["id"]
            updated += 1
        else:
            cur.execute(
                """INSERT INTO players (name, name_key, team_id, position, rating, percentile)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (name, name_key, team_id, position, rating, percentile),
            )
            player_id = cur.lastrowid
            inserted += 1
        # Append-only history so ratings-as-of-a-date can be reconstructed
        # later (the `players` table only ever holds the current snapshot).
        cur.execute(
            "INSERT INTO player_rating_history (player_id, rating, percentile) VALUES (?, ?, ?)",
            (player_id, rating, percentile),
        )

    conn.commit()
    summary = {"inserted": inserted, "updated": updated, "skipped": skipped,
               "total_in_db": cur.execute("SELECT COUNT(*) FROM players").fetchone()[0]}
    conn.close()
    return summary


if __name__ == "__main__":
    print(fetch())
