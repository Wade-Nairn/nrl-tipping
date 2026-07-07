"""Tests for the prediction-freeze invariant and ingest never-regress guards.

The core promise: a prediction row that exists when its match kicks off is
frozen — no recompute, retrain, or backfill may change it — and anything
written after kickoff is flagged ``is_backfilled=1``.
"""
from datetime import datetime, timedelta, timezone

import pytest

from nrltip.db import connect, init_schema


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "test.db")
    init_schema(c)
    c.execute("INSERT INTO teams (id, name) VALUES (1, 'Home FC'), (2, 'Away FC')")
    c.commit()
    yield c
    c.close()


def _add_match(conn, match_id: int, kickoff: datetime, completed: int = 1) -> None:
    conn.execute(
        """INSERT INTO matches (id, season, round, kickoff_utc, home_team_id,
                                away_team_id, home_score, away_score, completed)
           VALUES (?, 2025, 1, ?, 1, 2, ?, ?, ?)""",
        (match_id, kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
         20 if completed else None, 10 if completed else None, completed),
    )
    conn.commit()


def test_locked_row_survives_recompute(conn):
    """A pre-kickoff prediction must be byte-identical after any recompute."""
    from nrltip.recompute import _recompute_matches, _load_round_matches

    past = datetime.now(timezone.utc) - timedelta(days=7)
    _add_match(conn, 100, past)
    # A prediction that was made before kickoff (locked_at not yet stamped —
    # the first post-kickoff recompute must stamp it, not overwrite it).
    conn.execute(
        """INSERT INTO predictions (match_id, predictor_name, picked_team_id, probability)
           VALUES (100, 'elo', 2, 0.777)""")
    conn.commit()

    matches = _load_round_matches(conn, 2025, 1)
    _recompute_matches(conn, matches)

    row = conn.execute(
        "SELECT * FROM predictions WHERE match_id=100 AND predictor_name='elo'").fetchone()
    assert row["picked_team_id"] == 2
    assert row["probability"] == 0.777
    assert row["locked_at"] is not None, "freeze must be recorded explicitly"
    assert row["is_backfilled"] == 0, "a pre-kickoff row is faithful history"

    # Second pass: still identical, still no churn.
    _recompute_matches(conn, _load_round_matches(conn, 2025, 1))
    row2 = conn.execute(
        "SELECT picked_team_id, probability, locked_at FROM predictions "
        "WHERE match_id=100 AND predictor_name='elo'").fetchone()
    assert tuple(row2) == (2, 0.777, row["locked_at"])


def test_post_kickoff_fill_is_flagged_backfilled(conn):
    """Rows first written after kickoff must carry is_backfilled=1."""
    from nrltip.recompute import _recompute_matches, _load_round_matches

    past = datetime.now(timezone.utc) - timedelta(days=7)
    _add_match(conn, 101, past)
    _recompute_matches(conn, _load_round_matches(conn, 2025, 1))

    rows = conn.execute(
        "SELECT predictor_name, is_backfilled, locked_at FROM predictions WHERE match_id=101"
    ).fetchall()
    assert rows, "recompute should have filled missing rows"
    for r in rows:
        assert r["is_backfilled"] == 1, f"{r['predictor_name']} not flagged backfilled"
        assert r["locked_at"] is not None


def test_upsert_cannot_touch_locked_row(conn):
    """Even the pre-kickoff UPSERT statement must refuse a locked row."""
    from nrltip.recompute import _SQL_UPSERT

    past = datetime.now(timezone.utc) - timedelta(days=7)
    _add_match(conn, 102, past)
    conn.execute(
        """INSERT INTO predictions (match_id, predictor_name, picked_team_id,
                                    probability, locked_at)
           VALUES (102, 'elo', 2, 0.9, CURRENT_TIMESTAMP)""")
    cur = conn.execute(_SQL_UPSERT, (102, "elo", 1, 0.6, None))
    assert cur.rowcount == 0
    row = conn.execute(
        "SELECT picked_team_id, probability FROM predictions "
        "WHERE match_id=102 AND predictor_name='elo'").fetchone()
    assert tuple(row) == (2, 0.9)


def test_odds_predictor_ignores_late_snapshots(conn):
    """Odds backfilled after kickoff must not influence the pick."""
    from nrltip.predictors.odds import OddsPredictor
    from nrltip.recompute import _row_to_match

    kickoff = datetime.now(timezone.utc) - timedelta(days=7)
    _add_match(conn, 103, kickoff)
    pre = (kickoff - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    post = (kickoff + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """INSERT INTO odds_snapshots (match_id, bookmaker, home_decimal, away_decimal, fetched_at)
           VALUES (103, 'pre', 1.50, 2.60, ?), (103, 'post', 100.0, 1.01, ?)""",
        (pre, post))
    conn.commit()

    m = _row_to_match(conn.execute("SELECT * FROM matches WHERE id=103").fetchone())
    pred = OddsPredictor(conn).predict(m, as_of=m.kickoff_utc)
    assert pred.picked_team_id == 1, "must use the pre-kickoff snapshot (home fav)"


def test_fetch_results_never_regresses_completed_match(conn, monkeypatch, tmp_path):
    """A stale not-finished payload must not un-complete a stored result."""
    from nrltip.ingest import fetch_results

    _add_match(conn, 104, datetime.now(timezone.utc) - timedelta(days=7), completed=1)
    conn.execute("UPDATE matches SET home_score=20, away_score=10 WHERE id=104")
    conn.commit()

    class FakeResponse:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"events": [{
                "intRound": "1",
                "strHomeTeam": "Home FC", "strAwayTeam": "Away FC",
                "strTimestamp": None, "dateEvent": "2025-03-01", "strTime": "19:00:00",
                "strVenue": "Somewhere", "strStatus": "Not Started",
                "intHomeScore": None, "intAwayScore": None,
            }]}

    monkeypatch.setattr(fetch_results, "get_with_retry", lambda *a, **k: FakeResponse())
    fetch_results.fetch(season=2025, db_path=conn.execute("PRAGMA database_list").fetchone()[2])

    row = conn.execute("SELECT completed, home_score, away_score FROM matches WHERE id=104").fetchone()
    assert tuple(row) == (1, 20, 10), "stale payload regressed a completed match"
