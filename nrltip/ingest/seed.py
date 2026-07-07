"""One-shot ingest from the uselessnrlstats GitHub dataset.

Downloads three CSVs (match_data, team_data, ladder_round_data), filters to the
NRL competition for the configured year range, and upserts into SQLite.
Idempotent — safe to re-run; rows keyed by external_id / (season, round, team).
"""
from __future__ import annotations

import io
import re
import sys
from datetime import datetime, timezone
from typing import Iterable

import pandas as pd
import requests

from nrltip.db import connect, init_schema

RAW_BASE = "https://raw.githubusercontent.com/uselessnrlstats/uselessnrlstats/main/cleaned_data/nrl"
# 2021 through the current season — not a hardcoded end year.
DEFAULT_SEASONS = range(2021, datetime.now(timezone.utc).year + 1)

# Finals rounds get synthetic numbers after the regular season so chronological
# ordering still works. NRL has 27 regular rounds in modern era.
FINALS_ROUND_MAP = {
    "Qualifying Final": 28,
    "Elimination Final": 28,
    "Semi Final": 29,
    "Preliminary Final": 30,
    "Grand Final": 31,
}


def _fetch_csv(name: str) -> pd.DataFrame:
    url = f"{RAW_BASE}/{name}"
    print(f"  fetching {url}", file=sys.stderr)
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    return pd.read_csv(io.StringIO(r.text))


def _parse_round(value: str) -> int | None:
    """Round 1 -> 1; Grand Final -> 31; unknown -> None."""
    if not isinstance(value, str):
        return None
    m = re.match(r"Round\s+(\d+)", value)
    if m:
        return int(m.group(1))
    return FINALS_ROUND_MAP.get(value.strip())


def _filter_nrl(df: pd.DataFrame, year_col: str, seasons: Iterable[int]) -> pd.DataFrame:
    seasons = set(seasons)
    nrl_labels = {f"NRL {y}" for y in seasons}
    return df[df[year_col].isin(nrl_labels)].copy()


def seed(seasons: Iterable[int] = DEFAULT_SEASONS, db_path=None) -> dict:
    seasons = list(seasons)
    conn = connect(db_path)
    init_schema(conn)

    matches_df = _filter_nrl(_fetch_csv("match_data.csv"), "competition_year", seasons)
    ladder_df = _filter_nrl(_fetch_csv("ladder_round_data.csv"), "competition_year", seasons)
    teams_df = _fetch_csv("team_data.csv")

    matches_df["round_num"] = matches_df["round"].map(_parse_round)
    matches_df = matches_df.dropna(subset=["round_num"]).copy()
    matches_df["round_num"] = matches_df["round_num"].astype(int)
    matches_df["year"] = matches_df["competition_year"].str.extract(r"(\d{4})").astype(int)
    # Drop rows without a real date — otherwise kickoff becomes "nanT19:30:00",
    # which passes NOT NULL but is unparseable downstream.
    matches_df = matches_df.dropna(subset=["date"]).copy()
    matches_df["kickoff"] = matches_df["date"].astype(str) + "T" + matches_df["time_24hr"].fillna("19:30:00")

    # Ladder rounds can contain non-numeric finals labels; coerce and drop
    # rather than crashing the whole seed on astype(int).
    ladder_df["round_num"] = pd.to_numeric(ladder_df["round"], errors="coerce")
    ladder_df = ladder_df.dropna(subset=["round_num"]).copy()
    ladder_df["round_num"] = ladder_df["round_num"].astype(int)

    # Build alias map: every variant in team_data points to canonical team_unique.
    # match_data uses inconsistent forms (e.g. "Warriors" vs team_unique "New Zealand Warriors").
    alias: dict[str, str] = {}
    for r in teams_df.itertuples():
        for variant in (r.team_short, r.team_name, r.team_unique, r.team_mascots):
            if isinstance(variant, str) and variant:
                alias.setdefault(variant, r.team_unique)

    matches_df["home_team"] = matches_df["home_team"].map(lambda x: alias.get(x, x))
    matches_df["away_team"] = matches_df["away_team"].map(lambda x: alias.get(x, x))
    ladder_df["team"] = ladder_df["team"].map(lambda x: alias.get(x, x))

    used_team_names = set(matches_df["home_team"]).union(matches_df["away_team"]).union(ladder_df["team"])
    teams_used = teams_df[teams_df["team_unique"].isin(used_team_names)].drop_duplicates("team_unique")

    cur = conn.cursor()

    cur.executemany(
        """INSERT INTO teams (name, short_name, abbr) VALUES (?, ?, ?)
           ON CONFLICT(name) DO UPDATE SET short_name=excluded.short_name, abbr=excluded.abbr""",
        [(r.team_unique, r.team_short, r.team_abbr) for r in teams_used.itertuples()],
    )
    conn.commit()

    team_id = {row["name"]: row["id"] for row in cur.execute("SELECT id, name FROM teams")}

    venue_lookup = {}  # venue_id -> venue name; we have venue_id but not name in match_data
    # team_data is small; skip venue join for Phase 1 — venue can stay as string id

    match_rows = []
    for r in matches_df.itertuples():
        home_id = team_id.get(r.home_team)
        away_id = team_id.get(r.away_team)
        if home_id is None or away_id is None:
            continue
        completed = pd.notna(r.home_team_score) and pd.notna(r.away_team_score)
        home_score = int(r.home_team_score) if completed else None
        away_score = int(r.away_team_score) if completed else None
        match_rows.append((
            int(r.match_id),
            int(r.year),
            int(r.round_num),
            r.kickoff,
            str(r.venue_id) if pd.notna(r.venue_id) else None,
            home_id,
            away_id,
            home_score,
            away_score,
            int(completed),
        ))

    cur.executemany(
        """INSERT INTO matches
            (external_id, season, round, kickoff_utc, venue, home_team_id, away_team_id,
             home_score, away_score, completed)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(external_id) DO UPDATE SET
             season=excluded.season, round=excluded.round, kickoff_utc=excluded.kickoff_utc,
             venue=excluded.venue, home_team_id=excluded.home_team_id, away_team_id=excluded.away_team_id,
             home_score=excluded.home_score, away_score=excluded.away_score, completed=excluded.completed""",
        match_rows,
    )
    conn.commit()

    ladder_rows = []
    for r in ladder_df.itertuples():
        tid = team_id.get(r.team)
        if tid is None:
            continue
        ladder_rows.append((
            int(r.year), int(r.round_num), tid, int(r.ladder_position),
            int(r.points), int(r.played), int(r.wins), int(r.losses), int(r.draws),
            int(r.score_for), int(r.score_against),
        ))

    cur.executemany(
        """INSERT INTO ladder
            (season, round, team_id, position, points, played, wins, losses, draws,
             score_for, score_against)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(season, round, team_id) DO UPDATE SET
             position=excluded.position, points=excluded.points, played=excluded.played,
             wins=excluded.wins, losses=excluded.losses, draws=excluded.draws,
             score_for=excluded.score_for, score_against=excluded.score_against""",
        ladder_rows,
    )
    conn.commit()

    summary = {
        "teams": cur.execute("SELECT COUNT(*) FROM teams").fetchone()[0],
        "matches": cur.execute("SELECT COUNT(*) FROM matches").fetchone()[0],
        "ladder_rows": cur.execute("SELECT COUNT(*) FROM ladder").fetchone()[0],
    }
    conn.close()
    return summary


if __name__ == "__main__":
    print(seed())
