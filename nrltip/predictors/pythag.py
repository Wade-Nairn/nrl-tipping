"""Pythagorean expectation: W% ≈ PF^x / (PF^x + PA^x).

Uses season-to-date points-for / points-against per team. Exponent 2.37 borrowed
from NFL — close enough for NRL given similar scoring distribution. A home boost
is layered on the combined probability.
"""
from __future__ import annotations

from datetime import datetime

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor

EXPONENT = 2.37
HOME_BOOST = 0.05


def _season_pf_pa(conn, team_id: int, season: int, as_of: datetime) -> tuple[int, int] | None:
    row = conn.execute(
        """SELECT
             COALESCE(SUM(CASE WHEN home_team_id=? THEN home_score ELSE away_score END), 0) AS pf,
             COALESCE(SUM(CASE WHEN home_team_id=? THEN away_score ELSE home_score END), 0) AS pa,
             COUNT(*) AS played
           FROM matches
           WHERE completed = 1
             AND season = ?
             AND kickoff_utc < ?
             AND (home_team_id = ? OR away_team_id = ?)""",
        (team_id, team_id, season, as_of.isoformat(), team_id, team_id),
    ).fetchone()
    if not row or row["played"] == 0:
        return None
    return int(row["pf"]), int(row["pa"])


def _xwr(pf: int, pa: int) -> float:
    if pf == 0 and pa == 0:
        return 0.5
    return (pf ** EXPONENT) / ((pf ** EXPONENT) + (pa ** EXPONENT))


class PythagoreanPredictor(Predictor):
    name = "pythag"

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        h = _season_pf_pa(self.conn, match.home_team.id, match.season, as_of)
        a = _season_pf_pa(self.conn, match.away_team.id, match.season, as_of)
        # Early season: fall back to prior season totals
        if h is None:
            h = _season_pf_pa(self.conn, match.home_team.id, match.season - 1, as_of)
        if a is None:
            a = _season_pf_pa(self.conn, match.away_team.id, match.season - 1, as_of)
        if h is None or a is None:
            return None

        h_xwr = _xwr(*h) + HOME_BOOST
        a_xwr = _xwr(*a)
        total = h_xwr + a_xwr
        prob_home = h_xwr / total if total > 0 else 0.5
        if prob_home >= 0.5:
            return Prediction(match.id, self.name, match.home_team.id, prob_home)
        return Prediction(match.id, self.name, match.away_team.id, 1 - prob_home)
