"""Tests for post-game summaries: facts, write-up, the number guard, chart
geometry, and the page route."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from nrltip.db import connect, init_schema
from nrltip.ingest.fetch_player_stats import STAT_FIELDS, _SQL_INSERT
from nrltip.summaries import build_facts, unsupported_numbers, write_up

HOME_NRL, AWAY_NRL = 500001, 500028


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "test.db")
    init_schema(c)
    c.execute("INSERT INTO teams (id, name) VALUES (1, 'Sydney Roosters'), (2, 'Cronulla Sutherland Sharks')")
    kickoff = datetime(2026, 9, 19, 9, 50, tzinfo=timezone.utc)
    # Four earlier Roosters losses, so the win snaps a streak.
    for i in range(4):
        c.execute(
            """INSERT INTO matches (id, season, round, kickoff_utc, home_team_id, away_team_id,
                                    home_score, away_score, completed)
               VALUES (?, 2026, ?, ?, 1, 2, 10, 20, 1)""",
            (10 + i, 20 + i, (kickoff - timedelta(days=7 * (i + 1))).strftime("%Y-%m-%dT%H:%M:%SZ")))
    c.execute(
        """INSERT INTO matches (id, season, round, kickoff_utc, venue, home_team_id, away_team_id,
                                home_score, away_score, completed, match_centre_url)
           VALUES (100, 2026, 29, ?, 'Allianz Stadium', 1, 2, 16, 10, 1, '/draw/x/')""",
        (kickoff.strftime("%Y-%m-%dT%H:%M:%SZ"),))
    for pid, name, team, fantasy in ((1, "Robert Toia", 1, 67), (2, "Mark Nawaqanitawase", 1, 50),
                                     (3, "Sione Katoa", 2, 40)):
        c.execute("INSERT INTO players (id, name, name_key) VALUES (?, ?, ?)", (pid, name, name.lower()))
        vals = {f: 1 for f in STAT_FIELDS}
        vals.update(minutes=80, fantasy_points=fantasy, run_metres=150, tackle_breaks=5)
        c.execute(_SQL_INSERT, (100, team, pid, *(vals[f] for f in STAT_FIELDS)))
    c.execute("""INSERT INTO predictions (match_id, predictor_name, picked_team_id, probability)
                 VALUES (100, 'recommendation', 1, 0.634), (100, 'odds', 2, 0.55)""")
    c.commit()
    yield c
    c.close()


def _payload() -> dict:
    return {
        "matchState": "FullTime", "attendance": 39147,
        "homeTeam": {"teamId": HOME_NRL, "nickName": "Roosters", "scoring": {"halfTimeScore": 6},
                     "players": [{"playerId": 11, "firstName": "Mark", "lastName": "Nawaqanitawase"},
                                 {"playerId": 12, "firstName": "Hugo", "lastName": "Savala"}]},
        "awayTeam": {"teamId": AWAY_NRL, "nickName": "Sharks", "scoring": {"halfTimeScore": 10},
                     "players": [{"playerId": 21, "firstName": "Sione", "lastName": "Katoa"}]},
        "timeline": [
            {"type": "Try", "gameSeconds": 102, "playerId": 11, "teamId": HOME_NRL, "homeScore": 4},
            {"type": "Goal", "title": "Conversion-Made", "gameSeconds": 189, "playerId": 12,
             "teamId": HOME_NRL, "homeScore": 6},
            {"type": "Try", "gameSeconds": 1293, "playerId": 21, "teamId": AWAY_NRL,
             "homeScore": 6, "awayScore": 4},
            {"type": "Goal", "title": "Penalty Goal", "gameSeconds": 2000, "playerId": 21,
             "teamId": AWAY_NRL, "homeScore": 6, "awayScore": 6},
            {"type": "Try", "gameSeconds": 2100, "playerId": 21, "teamId": AWAY_NRL,
             "homeScore": 6, "awayScore": 10},
            {"type": "Error", "gameSeconds": 2200, "teamId": HOME_NRL},
            # Away score omitted once non-zero: must carry forward, not reset to 0.
            {"type": "Try", "gameSeconds": 3000, "playerId": 11, "teamId": HOME_NRL, "homeScore": 10},
            {"type": "Try", "gameSeconds": 4500, "playerId": 11, "teamId": HOME_NRL, "homeScore": 14},
            {"type": "Goal", "title": "Conversion-Made", "gameSeconds": 4560, "playerId": 12,
             "teamId": HOME_NRL, "homeScore": 16},
        ],
        "stats": {"groups": [{"title": "Attack", "stats": [
            {"title": "All Run Metres", "homeValue": {"value": 1665.0}, "awayValue": {"value": 1426.0}},
            {"title": "Errors", "homeValue": {"value": 8.0}, "awayValue": {"value": 12.0}},
        ]}]},
    }


def test_facts_rebuild_the_final_score_and_classify_goals(conn):
    f = build_facts(conn, 100, _payload())
    last = f["scoring"][-1]
    assert (last["home"], last["away"]) == (16, 10)
    assert f["scoring"][3]["kind"] == "penalty goal"
    assert f["scoring"][6]["away"] == 10, "away score carried forward"
    assert f["try_scorers"][0] == {"player": "Mark Nawaqanitawase", "team": "home", "tries": 3}
    assert f["match"]["home"]["streak_before"] == {"result": "L", "length": 4}
    assert f["tips"]["upset"] is True
    assert f["tips"]["final"]["tier"] == "lean"


def test_write_up_is_fully_supported_by_facts(conn):
    f = build_facts(conn, 100, _payload())
    text = write_up(f)
    joined = " ".join(text)
    assert "The Roosters edged the Sharks 16–10 at Allianz Stadium" in joined
    assert "came from behind, trailing 6–10" in joined
    assert "snapped a 4-game losing streak" in joined
    assert "Mark Nawaqanitawase scored 3 tries" in joined
    assert "Robert Toia (Roosters) was the standout" in joined
    assert "made fewer errors (8 to 12)" in joined
    assert "got it right" in joined and "upset" in joined
    assert unsupported_numbers(text, f) == []


def test_game_flow_discipline_and_battles(conn):
    payload = _payload()
    payload["timeline"] += [
        {"type": "LineBreak", "gameSeconds": 2950, "playerId": 11, "teamId": HOME_NRL},
        {"type": "Penalty", "title": "Penalty - Offside inside 10m", "gameSeconds": 600, "teamId": AWAY_NRL},
        {"type": "Penalty", "title": "On Report", "gameSeconds": 700, "teamId": AWAY_NRL},
        {"type": "RuckInfringement", "title": "Ruck Infringement", "gameSeconds": 800, "teamId": HOME_NRL},
        {"type": "SetRestart", "title": "Set Restart", "gameSeconds": 800, "teamId": AWAY_NRL},
    ]
    payload["homeTeam"]["players"][0]["number"] = 1
    payload["awayTeam"]["players"][0]["number"] = 1
    payload["stats"]["players"] = {"homeTeam": [{"playerId": 11, "allRunMetres": 150, "fantasyPointsTotal": 70}],
                                   "awayTeam": [{"playerId": 21, "allRunMetres": 90, "fantasyPointsTotal": 40}]}
    f = build_facts(conn, 100, payload)
    assert sum(b["home"] for b in f["periods"]) == 16 and sum(b["away"] for b in f["periods"]) == 10
    assert {e["kind"] for e in f["momentum"]} == {"try", "line break", "error", "penalty", "six-again"}
    assert all(e["detail"] != "On Report" for e in f["momentum"]), "on-report isn't a penalty"
    assert f["discipline"] == [{"label": "Offside inside 10m", "home": 0, "away": 1},
                               {"label": "Six-again (ruck)", "home": 1, "away": 0}]
    fb = f["battles"][0]
    assert fb["title"] == "Fullbacks" and fb["edge"] == "home"
    assert fb["rows"][0] == {"label": "Run metres", "home": 150, "away": 90, "better": "high"}
    assert [g["margin"] for g in f["head_to_head"]] == [-10] * 4
    rec = {r["name"]: r for r in f["season_record"]}
    assert rec["recommendation"] == {"name": "recommendation", "correct": 1, "total": 1}


def test_number_guard_flags_invented_numbers(conn):
    f = build_facts(conn, 100, _payload())
    assert unsupported_numbers(["Toia ran for 987 metres."], f) == ["987"]


def test_chart_geometry(conn):
    from app.charts import performer_bars, score_progression, stat_splits
    f = build_facts(conn, 100, _payload())
    for s in stat_splits(f):
        assert s["home_pct"] + s["away_pct"] == pytest.approx(100)
    errors = next(s for s in stat_splits(f) if s["label"] == "Errors")
    assert errors["edge"] == "home", "fewer errors is better"
    pr = score_progression(f)
    labels = pr["series"]
    assert abs(labels["home"]["label_y"] - labels["away"]["label_y"]) >= 16
    assert pr["timeline"][-1]["home"] == 16 and pr["timeline"][-1]["away"] == 10
    assert performer_bars(f)["rows"][0]["name"] == "Robert Toia"
    from app.charts import head_to_head, periods, tip_strip
    assert head_to_head(f)["wins"] == {"home": 0, "away": 4}
    assert all(c["d"] == "" for c in periods(f)["cols"] if c["value"] == 0), "no zero-height columns"
    ts = tip_strip(f, {"recommendation": "Final Tip", "odds": "Bookies"})
    final = next(r for r in ts["rows"] if r["final"])
    assert final["correct"] and final["x"] > ts["x50"], "a correct tip sits right of 50%"


def test_summary_route(conn, monkeypatch):
    f = build_facts(conn, 100, _payload())
    conn.execute("INSERT INTO match_summaries VALUES (100, ?, ?, 1, '2026-09-23 00:00:00')",
                 (json.dumps(f), json.dumps(write_up(f))))
    conn.commit()
    import app.routes as routes
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setattr(routes, "connect", lambda: connect(path))
    from app import app as flask_app
    client = flask_app.test_client()
    page = client.get("/match/100")
    assert page.status_code == 200
    assert b"Roosters 16" in page.data and b"How the score unfolded" in page.data
    assert client.get("/match/999").status_code == 404
