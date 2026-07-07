"""Backfill historical bookie odds from aussportsbetting.com's XLSX dump.

Source: https://www.aussportsbetting.com/historical_data/nrl.xlsx
~3500 rows covering 2009-present. Per the file's own note, odds are sourced from
Pinnacle (pre-Apr 2018) → bet365 (to Apr 2024) → BlueBet (since). Stored under
bookmaker='aussportsbetting' so they coexist with live nrl.com odds.

Match identity: (kickoff date, home_team_id, away_team_id). Each team plays once
per round so this is unique even without a kickoff time.

These are closing odds, so snapshots are stamped one hour before the match's
kickoff — that way the OddsPredictor's as-of filter treats them as the
pre-match snapshot they represent.

Idempotent: existing 'aussportsbetting' rows for the season range being
re-inserted are deleted first (never other seasons), then unlocked cached odds
predictions are wiped so the OddsPredictor re-runs on the next recompute.
Locked (post-kickoff) prediction rows are never touched.
"""
from __future__ import annotations

import io
import sys

import pandas as pd

from nrltip.db import connect, init_schema
from nrltip.ingest import get_with_retry

URL = "https://www.aussportsbetting.com/historical_data/nrl.xlsx"
BOOKMAKER = "aussportsbetting"

TEAM_ALIASES = {
    "Canterbury Bulldogs": "Canterbury Bankstown Bulldogs",
    "Cronulla Sharks": "Cronulla Sutherland Sharks",
    "Manly Sea Eagles": "Manly Warringah Sea Eagles",
    "North QLD Cowboys": "North Queensland Cowboys",
    "St George Dragons": "St George Illawarra Dragons",
}


def _resolve(team_id_map: dict[str, int], name: str) -> int | None:
    canon = TEAM_ALIASES.get(name, name)
    return team_id_map.get(canon)


def backfill(min_season: int = 2021, db_path=None) -> dict:
    print(f"  downloading {URL}", file=sys.stderr)
    r = get_with_retry(URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    r.raise_for_status()

    df = pd.read_excel(io.BytesIO(r.content), sheet_name=0, header=1)
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    df = df.dropna(subset=["Date", "Home Team", "Away Team", "Home Odds", "Away Odds"])
    df["season"] = df["Date"].dt.year
    df = df[df["season"] >= min_season].copy()

    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()

    # Scope the delete to exactly the seasons being re-inserted — a narrower
    # re-run must not destroy odds outside its range.
    cur.execute(
        """DELETE FROM odds_snapshots
           WHERE bookmaker = ?
             AND match_id IN (SELECT id FROM matches WHERE season >= ?)""",
        (BOOKMAKER, min_season),
    )

    team_id_map = {row["name"]: row["id"] for row in cur.execute("SELECT id, name FROM teams")}

    matched = missing_team = missing_match = 0
    # Access columns by name (iterrows), not itertuples' positional _N fields —
    # a column inserted upstream would silently shift odds into wrong columns.
    for _, row in df.iterrows():
        home_id = _resolve(team_id_map, row["Home Team"])
        away_id = _resolve(team_id_map, row["Away Team"])
        if home_id is None or away_id is None:
            missing_team += 1
            continue

        date_str = row["Date"].strftime("%Y-%m-%d")
        match_row = cur.execute(
            """SELECT id, kickoff_utc FROM matches
               WHERE home_team_id = ? AND away_team_id = ?
                 AND date(kickoff_utc) BETWEEN date(?, '-1 day') AND date(?, '+1 day')""",
            (home_id, away_id, date_str, date_str),
        ).fetchone()
        if match_row is None:
            missing_match += 1
            continue

        home_odds = float(row["Home Odds"])
        away_odds = float(row["Away Odds"])
        draw_odds = None
        try:
            d = float(row["Draw Odds"])
            if d > 1.01:  # treat trivially-low values as 'no draw market'
                draw_odds = d
        except (TypeError, ValueError, KeyError):
            pass

        # Closing odds: stamp one hour before kickoff.
        cur.execute(
            """INSERT OR IGNORE INTO odds_snapshots
                (match_id, bookmaker, home_decimal, away_decimal, draw_decimal, fetched_at)
               VALUES (?, ?, ?, ?, ?,
                       strftime('%Y-%m-%d %H:%M:%S', datetime(?, '-1 hour')))""",
            (match_row["id"], BOOKMAKER, home_odds, away_odds, draw_odds,
             match_row["kickoff_utc"]),
        )
        matched += 1

    # Wipe the odds prediction cache so the OddsPredictor re-runs — but only
    # unlocked rows. Locked rows are frozen history and must survive backfills.
    cur.execute(
        "DELETE FROM predictions WHERE predictor_name = 'odds' AND locked_at IS NULL")
    conn.commit()
    conn.close()

    return {
        "rows_considered": len(df),
        "matched": matched,
        "missing_team": missing_team,
        "missing_match": missing_match,
    }


if __name__ == "__main__":
    print(backfill())
