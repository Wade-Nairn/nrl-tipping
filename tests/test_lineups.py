"""Tests for team-list snapshots, the pre-kickoff job's match selection, and
the announced-vs-actual lineup comparison."""
from datetime import datetime, timedelta, timezone

import pytest

from nrltip.db import connect, init_schema

FMT = "%Y-%m-%d %H:%M:%S"


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "test.db")
    init_schema(c)
    c.execute("INSERT INTO teams (id, name) VALUES (1, 'Home FC'), (2, 'Away FC')")
    for pid in range(1, 37):
        c.execute("INSERT INTO players (id, name, name_key) VALUES (?, ?, ?)",
                  (pid, f"P{pid}", f"p{pid}"))
    c.commit()
    yield c
    c.close()


def _match(conn, mid: int, kickoff: datetime, completed: int = 0) -> None:
    conn.execute(
        """INSERT INTO matches (id, season, round, kickoff_utc, home_team_id, away_team_id,
                                home_score, away_score, completed, match_centre_url)
           VALUES (?, 2026, 30, ?, 1, 2, ?, ?, ?, '/draw/x/')""",
        (mid, kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
         24 if completed else None, 12 if completed else None, completed))
    conn.commit()


def _snapshot(conn, mid: int, captured: datetime, home: list[int], away: list[int]) -> None:
    for team, ids in ((1, home), (2, away)):
        for n, pid in enumerate(ids, start=1):
            conn.execute(
                """INSERT INTO team_list_snapshots
                    (match_id, team_id, player_id, jersey_number, captured_at, source)
                   VALUES (?, ?, ?, ?, ?, 'nrl.com')""",
                (mid, team, pid, n, captured.strftime(FMT)))
    conn.commit()


def test_pre_kickoff_picks_matches_about_to_start(conn):
    from nrltip.prekickoff import due_matches
    now = datetime(2026, 9, 25, 8, 0, tzinfo=timezone.utc)
    _match(conn, 1, now + timedelta(minutes=50))
    _match(conn, 2, now + timedelta(hours=2))
    _match(conn, 3, now + timedelta(minutes=20))
    assert due_matches(conn, now) == [1]

    # Once the confirmed list is captured it isn't fetched again.
    _snapshot(conn, 1, now - timedelta(hours=3), list(range(1, 18)), list(range(18, 35)))
    assert due_matches(conn, now) == [1], "a capture before the 1-hour mark doesn't count"
    _snapshot(conn, 1, now, list(range(1, 18)), list(range(18, 35)))
    assert due_matches(conn, now) == []


def test_compare_counts_changes_between_announced_and_played(conn):
    from nrltip.ingest.fetch_player_stats import STAT_FIELDS, _SQL_INSERT
    from nrltip.lineup_compare import compare

    kickoff = datetime(2026, 9, 20, 6, 0, tzinfo=timezone.utc)
    _match(conn, 10, kickoff, completed=1)
    home, away = list(range(1, 18)), list(range(18, 35))
    _snapshot(conn, 10, kickoff - timedelta(days=4), home, away)   # Tuesday
    late_home = home[:-1] + [35]                                   # #17 swapped late
    _snapshot(conn, 10, kickoff - timedelta(minutes=55), late_home, away)
    _snapshot(conn, 10, kickoff + timedelta(hours=3), home, away)  # post-game: ignored
    played_home = late_home[:-2] + [36, 35]                        # #16 out, unannounced
    for team, ids in ((1, played_home), (2, away)):
        for pid in ids:
            conn.execute(_SQL_INSERT, (10, team, pid, *([80] + [1] * (len(STAT_FIELDS) - 1))))
    conn.commit()

    r = compare([2026], db_path=conn.execute("PRAGMA database_list").fetchone()["file"])
    assert r["sides"] == 2
    assert r["sides_changed"] == 1
    assert r["players_out"] == 2          # announced #16 and #17 didn't play
    assert r["outs_seen_in_latest_snapshot"] == 1  # only #17 was in the late capture
