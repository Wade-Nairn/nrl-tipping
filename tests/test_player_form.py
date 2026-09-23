"""Tests for player match-stat ingest, the Player Form predictor, and the
zerotackle month-block stamping."""
import random
from datetime import datetime, timedelta, timezone

import pytest

from nrltip.db import connect, init_schema
from nrltip.ingest.fetch_player_stats import STAT_FIELDS, _SQL_INSERT, parse_stats
from nrltip.ingest.player_ids import PlayerResolver
from nrltip.models import Match, Team


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "test.db")
    init_schema(c)
    c.execute("INSERT INTO teams (id, name) VALUES (1, 'Home FC'), (2, 'Away FC')")
    c.commit()
    yield c
    c.close()


def _payload() -> dict:
    def box(pid, minutes, metres):
        return {"playerId": pid, "minutesPlayed": minutes, "allRunMetres": metres,
                "tacklesMade": 20, "errors": 1, "fantasyPointsTotal": 40}
    return {
        "homeTeam": {"players": [
            {"playerId": 11, "firstName": "Nathan", "lastName": "Cleary", "position": "Halfback"},
            {"playerId": 12, "firstName": "Reserve", "lastName": "Guy", "position": "Replacement"},
        ]},
        "awayTeam": {"players": [
            {"playerId": 21, "firstName": "Cameron", "lastName": "Munster", "position": "Five-Eighth"},
        ]},
        "stats": {"players": {
            "homeTeam": [box(11, 80, 150), box(12, 0, 0)],
            "awayTeam": [box(21, 72, 90)],
        }},
    }


def test_parse_stats_links_existing_player_and_skips_dnp(conn):
    conn.execute("INSERT INTO players (id, name, name_key, team_id, rating) "
                 "VALUES (5, 'Nathan Cleary', 'nathan cleary', 1, 1500)")
    resolver = PlayerResolver(conn.cursor())
    rows = parse_stats(_payload(), 1, 2, resolver)

    assert len(rows) == 2, "the 0-minute reserve must be skipped"
    by_player = {r[1]: dict(zip(["team_id", "player_id", *STAT_FIELDS], r)) for r in rows}
    assert by_player[5]["run_metres"] == 150, "Cleary must reuse the zerotackle row"
    assert conn.execute("SELECT nrl_player_id FROM players WHERE id=5").fetchone()[0] == 11
    munster = conn.execute("SELECT id, rating FROM players WHERE nrl_player_id=21").fetchone()
    assert munster is not None and munster["rating"] is None
    assert by_player[munster["id"]]["minutes"] == 72
    assert resolver.inserted == 1


def test_resolver_keeps_same_named_players_apart(conn):
    resolver = PlayerResolver(conn.cursor())
    a = resolver.resolve(100, "Jack", "Williams", 1)
    b = resolver.resolve(200, "Jack", "Williams", 2)
    assert a != b
    assert resolver.resolve(100, "Jack", "Williams", 1) == a


def _seed_season(conn, n_matches: int, start: datetime) -> None:
    """Alternating fixtures between teams 1 and 2, 17 players each, with team 1
    consistently stronger."""
    rng = random.Random(7)
    for pid in range(1, 35):
        conn.execute("INSERT INTO players (id, name, name_key, team_id) VALUES (?, ?, ?, ?)",
                     (pid, f"P{pid}", f"p{pid}", 1 if pid <= 17 else 2))
    for i in range(n_matches):
        mid = 1000 + i
        home, away = (1, 2) if i % 2 == 0 else (2, 1)
        home_score, away_score = (24, 12) if home == 1 else (12, 24)
        if rng.random() < 0.2:
            home_score, away_score = away_score, home_score
        conn.execute(
            """INSERT INTO matches (id, season, round, kickoff_utc, home_team_id,
                                    away_team_id, home_score, away_score, completed)
               VALUES (?, 2025, ?, ?, ?, ?, ?, ?, 1)""",
            (mid, i + 1, (start + timedelta(days=7 * i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             home, away, home_score, away_score))
        _add_stats(conn, mid, rng)
    conn.commit()


def _add_stats(conn, mid: int, rng: random.Random) -> None:
    for pid in range(1, 35):
        team = 1 if pid <= 17 else 2
        base = 140 if team == 1 else 100
        vals = {f: 2 for f in STAT_FIELDS}  # only run metres carries signal
        vals["minutes"] = 80
        vals["run_metres"] = base + rng.randint(-20, 20)
        conn.execute(_SQL_INSERT, (mid, team, pid, *(vals[f] for f in STAT_FIELDS)))


def test_player_form_ignores_stats_from_the_match_and_later(conn, monkeypatch):
    from nrltip.predictors import player_form
    monkeypatch.setattr(player_form, "MIN_TRAINING_ROWS", 5)

    start = datetime(2025, 3, 1, 8, 0, tzinfo=timezone.utc)
    _seed_season(conn, 20, start)
    kickoff = start + timedelta(days=7 * 20)
    conn.execute(
        """INSERT INTO matches (id, season, round, kickoff_utc, home_team_id,
                                away_team_id, completed)
           VALUES (2000, 2025, 21, ?, 1, 2, 0)""",
        (kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"),))
    for pid in range(1, 35):
        conn.execute("INSERT INTO match_players (match_id, team_id, player_id, jersey_number) "
                     "VALUES (2000, ?, ?, ?)", (1 if pid <= 17 else 2, pid, (pid - 1) % 17 + 1))
    conn.commit()
    match = Match(id=2000, season=2025, round=21, kickoff_utc=kickoff, venue=None,
                  home_team=Team(1, ""), away_team=Team(2, ""))

    before = player_form.PlayerFormPredictor(conn).predict(match, as_of=kickoff)
    assert before is not None
    assert before.picked_team_id == 1, "team 1's players are consistently better"

    # The match gets played, lopsided the other way — its own stats must not
    # leak into a prediction made as of its kickoff.
    conn.execute("UPDATE matches SET home_score=0, away_score=50, completed=1 WHERE id=2000")
    rng = random.Random(99)
    _add_stats(conn, 2000, rng)
    conn.execute("UPDATE player_match_stats SET run_metres = 0 WHERE match_id = 2000 AND team_id = 1")
    conn.commit()

    after = player_form.PlayerFormPredictor(conn).predict(match, as_of=kickoff)
    assert (after.picked_team_id, after.probability) == (before.picked_team_id, before.probability)


def test_player_form_abstains_without_history(conn):
    from nrltip.predictors.player_form import PlayerFormPredictor
    kickoff = datetime(2025, 3, 1, tzinfo=timezone.utc)
    match = Match(id=1, season=2025, round=1, kickoff_utc=kickoff, venue=None,
                  home_team=Team(1, ""), away_team=Team(2, ""))
    assert PlayerFormPredictor(conn).predict(match, as_of=kickoff) is None


def test_month_block_stamped_at_month_end():
    from nrltip.ingest.fetch_player_ratings import _month_end
    assert _month_end(2026, 2) == "2026-02-28 23:59:59"
    assert _month_end(2024, 2) == "2024-02-29 23:59:59"
    assert _month_end(2026, 12) == "2026-12-31 23:59:59"


def test_init_schema_moves_old_month_start_stamps(conn):
    conn.execute("INSERT INTO players (id, name, name_key) VALUES (1, 'A', 'a')")
    conn.execute("""INSERT INTO player_rating_history (player_id, rating, fetched_at)
                    VALUES (1, 900, '2026-06-01 00:00:00'),
                           (1, 950, '2026-07-07 01:22:32')""")
    conn.commit()
    init_schema(conn)
    init_schema(conn)  # idempotent
    stamps = [r[0] for r in conn.execute(
        "SELECT fetched_at FROM player_rating_history ORDER BY rating")]
    assert stamps == ["2026-06-30 23:59:59", "2026-07-07 01:22:32"]


def test_scheduler_registers_nightly_ratings_job(monkeypatch, tmp_path):
    import nrltip.db
    from apscheduler.schedulers.blocking import BlockingScheduler
    from nrltip import scheduler

    real_connect = nrltip.db.connect
    monkeypatch.setattr(nrltip.db, "connect", lambda *a, **k: real_connect(tmp_path / "s.db"))
    seen = {}

    def fake_start(self):
        seen["jobs"] = {j.id: str(j.trigger) for j in self.get_jobs()}
    monkeypatch.setattr(BlockingScheduler, "start", fake_start)
    monkeypatch.setattr(scheduler.signal, "signal", lambda *a: None)

    scheduler.run_forever()
    assert "nightly-player-ratings" in seen["jobs"]
    assert "hour='3'" in seen["jobs"]["nightly-player-ratings"]


def test_final_tip_blends_bookies_player_form_and_power_rating():
    from nrltip.recommender import PREDICTOR_ORDER
    assert PREDICTOR_ORDER == ["elo", "odds", "player_form"]
