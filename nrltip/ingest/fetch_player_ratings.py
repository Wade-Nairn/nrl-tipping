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

import calendar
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


def _parse_table(table) -> tuple[list[dict], int]:
    """Parse one zerotackle ratings table into row dicts. Returns (rows, skipped).
    Rows: {name, team_raw, position, rating, percentile}. Applies the sanity
    bounds so a layout shift skips rows instead of storing the wrong column."""
    tbody = table.find("tbody")
    if tbody is None:
        raise RuntimeError("No tbody in zerotackle table")
    rows: list[dict] = []
    skipped = 0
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
            print(f"  ! implausible values for {name!r}: rating={rating}, "
                  f"win%={percentile} — skipping (layout change?)", file=sys.stderr)
            skipped += 1
            continue
        rows.append({"name": name, "team_raw": team_raw, "position": position,
                     "rating": rating, "percentile": percentile})
    return rows, skipped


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

    parsed, skipped = _parse_table(table)

    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()
    team_id_map = {row["name"]: row["id"] for row in cur.execute("SELECT id, name FROM teams")}

    inserted = updated = 0
    for row in parsed:
        name, position = row["name"], row["position"]
        rating, percentile = row["rating"], row["percentile"]

        team_name = _dedupe_team_string(row["team_raw"])
        canon_team = TEAM_ALIASES.get(team_name, team_name)
        team_id = team_id_map.get(canon_team)
        if team_id is None:
            print(f"  ! unknown team: {row['team_raw']!r} -> {team_name!r}", file=sys.stderr)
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


def _month_end(year: int, month: int) -> str:
    last = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-{last:02d} 23:59:59"


_MONTH_TABLE_ID = re.compile(r"^head-to-head-position-table-month-(\d{4})-(\d{2})$")


def fetch_monthly(db_path=None, url: str | None = None) -> dict:
    """Import every monthly ratings block embedded in the /overall/ page into
    `player_rating_history`, one snapshot per month stamped at the month's last
    second (YYYY-MM-DD 23:59:59).

    zerotackle's ratings are a fan-voted Elo updated live, and a month's block
    reflects votes cast *during* that month (the current month's block exists
    mid-month). Stamping at month end means the as-of lookup in the Player
    Ratings predictor only lets a match see months that finished before it. Existing (player, month) rows are left
    alone, so re-runs are idempotent and never rewrite a month retroactively.
    Current ratings in `players` are NOT touched — only unknown players are
    inserted (with NULL current rating) so history rows have somewhere to point.
    """
    target = url or URL
    print(f"  downloading {target}", file=sys.stderr)
    r = get_with_retry(target, headers={"User-Agent": USER_AGENT}, timeout=60)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    month_tables: list[tuple[str, object]] = []
    for t in soup.find_all("table"):
        m = _MONTH_TABLE_ID.match(t.get("id") or "")
        if m:
            month_tables.append((_month_end(int(m.group(1)), int(m.group(2))), t))
    if not month_tables:
        raise RuntimeError("No monthly ratings tables found on page (layout change?)")

    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()
    team_id_map = {row["name"]: row["id"] for row in cur.execute("SELECT id, name FROM teams")}
    name_to_player_id = {row["name_key"]: row["id"]
                         for row in cur.execute("SELECT id, name_key FROM players")}

    months: dict[str, int] = {}
    players_added = skipped = 0
    for fetched_at, table in month_tables:
        parsed, table_skipped = _parse_table(table)
        skipped += table_skipped
        history_rows = 0
        for row in parsed:
            name_key = _normalise_name(row["name"])
            player_id = name_to_player_id.get(name_key)
            if player_id is None:
                team_name = _dedupe_team_string(row["team_raw"])
                team_id = team_id_map.get(TEAM_ALIASES.get(team_name, team_name))
                if team_id is None:
                    skipped += 1
                    continue
                cur.execute(
                    """INSERT INTO players (name, name_key, team_id, position)
                       VALUES (?, ?, ?, ?)""",
                    (row["name"], name_key, team_id, row["position"]),
                )
                player_id = cur.lastrowid
                name_to_player_id[name_key] = player_id
                players_added += 1
            cur.execute(
                """INSERT INTO player_rating_history (player_id, rating, percentile, fetched_at)
                   SELECT ?, ?, ?, ?
                   WHERE NOT EXISTS (SELECT 1 FROM player_rating_history
                                     WHERE player_id = ? AND fetched_at = ?)""",
                (player_id, row["rating"], row["percentile"], fetched_at,
                 player_id, fetched_at),
            )
            history_rows += cur.rowcount
        months[fetched_at[:7]] = history_rows
        print(f"  {fetched_at[:7]}: {history_rows} history rows", file=sys.stderr)

    conn.commit()
    conn.close()
    return {"months": months, "players_added": players_added, "skipped": skipped}


if __name__ == "__main__":
    print(fetch())
