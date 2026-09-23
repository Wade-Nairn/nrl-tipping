"""Scrape nrl.com/draw for a full season.

nrl.com embeds round data in a `q-data` HTML attribute as HTML-escaped JSON.
We iterate rounds 1..MAX_ROUND, parse each page's fixtures, and upsert into
SQLite by (season, round, home_team_id, away_team_id).

Bonus: completed-match scores AND upcoming-match bookie odds come in the same
payload, so OddsPredictor gets fed without any external API key.
"""
from __future__ import annotations

import html as ihtml
import json
import re
import sys
from datetime import datetime, timezone

from nrltip.db import connect, init_schema
from nrltip.ingest import get_with_retry
from nrltip.rounds import GRAND_FINAL_ROUND, round_from_title

URL = "https://www.nrl.com/draw/"
COMPETITION_ID = 111  # NRL Telstra Premiership
MAX_ROUND = GRAND_FINAL_ROUND  # 27 regular rounds + 4 finals weeks
USER_AGENT = "Mozilla/5.0 (compatible; nrl-tipping/0.1)"

# nrl.com gives only team nicknames; map to our canonical team names.
NICKNAME_TO_TEAM = {
    "Broncos": "Brisbane Broncos",
    "Raiders": "Canberra Raiders",
    "Bulldogs": "Canterbury Bankstown Bulldogs",
    "Sharks": "Cronulla Sutherland Sharks",
    "Dolphins": "Dolphins",
    "Titans": "Gold Coast Titans",
    "Sea Eagles": "Manly Warringah Sea Eagles",
    "Storm": "Melbourne Storm",
    "Knights": "Newcastle Knights",
    "Cowboys": "North Queensland Cowboys",
    "Eels": "Parramatta Eels",
    "Panthers": "Penrith Panthers",
    "Rabbitohs": "South Sydney Rabbitohs",
    "Dragons": "St George Illawarra Dragons",
    "Roosters": "Sydney Roosters",
    "Wests Tigers": "Wests Tigers",
    "Tigers": "Wests Tigers",
    "Warriors": "New Zealand Warriors",
}

_QDATA_RE = re.compile(r'q-data="([^"]+)"')


def _kickoff_passed(kickoff_iso: str | None) -> bool:
    """True if the stored kickoff timestamp is already in the past (UTC).
    Used to freeze odds + predictions once a match has started — the snapshot
    we kept just before kickoff is what we want to preserve."""
    if not kickoff_iso:
        return False
    try:
        ko = datetime.fromisoformat(kickoff_iso.replace("Z", "+00:00"))
    except ValueError:
        return False
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    return ko < datetime.now(timezone.utc)


def _fetch_round(season: int, round_num: int) -> list[dict]:
    r = get_with_retry(
        URL,
        params={"competition": COMPETITION_ID, "season": season, "round": round_num},
        headers={"User-Agent": USER_AGENT},
        timeout=30,
    )
    r.raise_for_status()
    # nrl.com renders multiple q-data attributes; the draw payload is the one
    # containing a "fixtures" key. Pick the first match that parses to that.
    for raw in _QDATA_RE.findall(r.text):
        try:
            data = json.loads(ihtml.unescape(raw))
        except json.JSONDecodeError:
            continue
        if "fixtures" in data:
            return [f for f in data["fixtures"] if f.get("type") == "Match"]
    return []


def fetch(season: int, max_round: int = MAX_ROUND, db_path=None) -> dict:
    conn = connect(db_path)
    try:
        return _fetch_inner(conn, season, max_round)
    finally:
        conn.close()


def _fetch_inner(conn, season: int, max_round: int) -> dict:
    init_schema(conn)
    cur = conn.cursor()
    team_id_map = {row["name"]: row["id"] for row in cur.execute("SELECT id, name FROM teams")}

    def resolve(nick: str) -> int | None:
        canon = NICKNAME_TO_TEAM.get(nick)
        return team_id_map.get(canon) if canon else None

    inserted = updated = odds_rows = skipped = 0
    seen_rounds: set[int] = set()

    for round_num in range(1, max_round + 1):
        fixtures = _fetch_round(season, round_num)
        if not fixtures:
            print(f"  round {round_num}: empty — stopping", file=sys.stderr)
            break

        actual_round = round_from_title(fixtures[0].get("roundTitle"))
        if actual_round != round_num:
            # nrl.com may redirect to the current round when the requested one
            # doesn't exist yet. Stop iterating to avoid duplicating the same round.
            print(f"  requested R{round_num}, got R{actual_round} — stopping", file=sys.stderr)
            break

        seen_rounds.add(round_num)
        print(f"  round {round_num}: {len(fixtures)} fixtures", file=sys.stderr)

        for f in fixtures:
            if not (f["homeTeam"].get("nickName") and f["awayTeam"].get("nickName")):
                # Finals placeholder (e.g. Grand Final before the prelims are
                # played) — inserted on a later fetch once the teams are known.
                print(f"  round {round_num}: teams TBD — skipping for now", file=sys.stderr)
                skipped += 1
                continue
            home_id = resolve(f["homeTeam"].get("nickName", ""))
            away_id = resolve(f["awayTeam"].get("nickName", ""))
            if home_id is None or away_id is None:
                print(f"  ! unknown nicks: {f['homeTeam'].get('nickName')} v {f['awayTeam'].get('nickName')}", file=sys.stderr)
                skipped += 1
                continue

            kickoff = (f.get("clock") or {}).get("kickOffTimeLong")
            if not kickoff:
                skipped += 1
                continue

            venue = f.get("venue")
            state = f.get("matchState")
            completed = 1 if state == "FullTime" else 0
            home_score = f["homeTeam"].get("score") if completed else None
            away_score = f["awayTeam"].get("score") if completed else None
            match_url = f.get("matchCentreUrl")

            existing = cur.execute(
                """SELECT id, completed FROM matches
                   WHERE season = ? AND round = ? AND home_team_id = ? AND away_team_id = ?""",
                (season, round_num, home_id, away_id),
            ).fetchone()

            if existing:
                match_id = existing["id"]
                if existing["completed"] and not completed:
                    # Never regress: a stale/pre-game payload must not flip a
                    # completed match back to pending and wipe its scores.
                    print(f"  ! stale payload for match {match_id} "
                          f"(stored completed, source says {state!r}) — keeping stored result",
                          file=sys.stderr)
                    skipped += 1
                else:
                    cur.execute(
                        """UPDATE matches
                           SET kickoff_utc = ?, venue = ?, home_score = ?, away_score = ?,
                               completed = ?, match_centre_url = COALESCE(?, match_centre_url)
                           WHERE id = ?""",
                        (kickoff, venue, home_score, away_score, completed, match_url, match_id),
                    )
                    updated += 1
            else:
                cur.execute(
                    """INSERT INTO matches
                        (external_id, season, round, kickoff_utc, venue,
                         home_team_id, away_team_id, home_score, away_score, completed,
                         match_centre_url)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (None, season, round_num, kickoff, venue,
                     home_id, away_id, home_score, away_score, completed, match_url),
                )
                match_id = cur.lastrowid
                inserted += 1

            home_odds = f["homeTeam"].get("odds")
            away_odds = f["awayTeam"].get("odds")
            if home_odds and away_odds and not _kickoff_passed(kickoff):
                try:
                    cur.execute(
                        """INSERT OR IGNORE INTO odds_snapshots
                            (match_id, bookmaker, home_decimal, away_decimal)
                           VALUES (?, ?, ?, ?)""",
                        (match_id, "nrl.com", float(home_odds), float(away_odds)),
                    )
                    odds_rows += cur.rowcount
                except ValueError:
                    pass

    conn.commit()
    return {
        "season": season,
        "rounds": sorted(seen_rounds),
        "inserted": inserted,
        "updated": updated,
        "odds_rows": odds_rows,
        "skipped": skipped,
    }


def _fetch_match_centre(url: str) -> dict | None:
    """Fetch a per-match-centre URL and return the `match` payload object,
    or None if the page lacks the expected q-data."""
    full_url = url if url.startswith("http") else "https://www.nrl.com" + url
    r = get_with_retry(full_url, headers={"User-Agent": USER_AGENT}, timeout=30)
    if r.status_code != 200:
        return None
    for raw in _QDATA_RE.findall(r.text):
        try:
            data = json.loads(ihtml.unescape(raw))
        except json.JSONDecodeError:
            continue
        if "match" in data:
            return data["match"]
    return None


def fetch_match(match_id: int, db_path=None) -> dict:
    """Refresh a single match from its match-centre page.

    Updates score + completed flag when matchState == 'FullTime'. Captures
    odds if still in the payload (rare post-kickoff). If the update flips the
    match to completed, triggers a season recompute so the dashboard reflects
    the new result without waiting for the weekly cron.
    """
    conn = connect(db_path)
    init_schema(conn)
    cur = conn.cursor()

    row = cur.execute(
        """SELECT id, season, round, kickoff_utc, match_centre_url, completed
           FROM matches WHERE id = ?""", (match_id,),
    ).fetchone()
    if row is None:
        conn.close()
        return {"match_id": match_id, "error": "match not found"}
    if not row["match_centre_url"]:
        conn.close()
        return {"match_id": match_id, "error": "no match_centre_url on file"}

    payload = _fetch_match_centre(row["match_centre_url"])
    if payload is None:
        conn.close()
        return {"match_id": match_id, "error": "could not fetch match centre"}

    state = payload.get("matchState")
    completed = 1 if state == "FullTime" else 0
    home_score = payload["homeTeam"].get("score") if completed else None
    away_score = payload["awayTeam"].get("score") if completed else None

    if row["completed"] and not completed:
        # Never regress a completed match on a stale payload.
        print(f"  ! stale payload for match {match_id} "
              f"(stored completed, source says {state!r}) — keeping stored result",
              file=sys.stderr)
    else:
        cur.execute(
            """UPDATE matches
               SET home_score = ?, away_score = ?, completed = ?
               WHERE id = ?""",
            (home_score, away_score, completed, match_id),
        )

    odds_rows = 0
    home_odds = payload["homeTeam"].get("odds")
    away_odds = payload["awayTeam"].get("odds")
    if home_odds and away_odds and not _kickoff_passed(row["kickoff_utc"]):
        try:
            cur.execute(
                """INSERT OR IGNORE INTO odds_snapshots
                    (match_id, bookmaker, home_decimal, away_decimal)
                   VALUES (?, ?, ?, ?)""",
                (match_id, "nrl.com", float(home_odds), float(away_odds)),
            )
            odds_rows = cur.rowcount
        except ValueError:
            pass

    conn.commit()
    season = row["season"]
    newly_completed = completed == 1 and not row["completed"]
    conn.close()

    recomputed = 0
    if newly_completed:
        # Refresh past rounds (locks in this match's prediction history) AND
        # the next round (e.g. ladder / form features changed now this match
        # is complete).
        from nrltip.recompute import recompute, recompute_upcoming
        rc = recompute(season)
        rc_up = recompute_upcoming(season)
        recomputed = rc.get("predictions_written", 0) + rc_up.get("predictions_written", 0)

    return {
        "match_id": match_id,
        "season": season,
        "round": row["round"],
        "match_state": state,
        "home_score": home_score,
        "away_score": away_score,
        "completed": completed,
        "newly_completed": newly_completed,
        "odds_rows": odds_rows,
        "recomputed_predictions": recomputed,
    }


if __name__ == "__main__":
    season = int(sys.argv[1]) if len(sys.argv) > 1 else datetime.now(timezone.utc).year
    print(fetch(season))
