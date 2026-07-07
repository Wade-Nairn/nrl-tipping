"""Baseline: pick the higher-ladder team; home wins ties.

NRL home win rate is ~56%, which sets confidence for the home-tiebreaker case.
For the higher-ladder case we use a flat 0.6 — refined predictors should beat this.
"""
from __future__ import annotations

from datetime import datetime

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor

HOME_PRIOR = 0.56
LADDER_CONFIDENCE = 0.60


class BaselinePredictor(Predictor):
    name = "baseline"

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        # Use ladder as of the round *before* this match — never the current round.
        row = self.conn.execute(
            """SELECT team_id, position FROM ladder
               WHERE season = ? AND round = ?""",
            (match.season, match.round - 1),
        ).fetchall()

        if not row:
            # First round of season (or missing data): fall back to home prior.
            return Prediction(match.id, self.name, match.home_team.id, HOME_PRIOR)

        positions = {r["team_id"]: r["position"] for r in row}
        home_pos = positions.get(match.home_team.id)
        away_pos = positions.get(match.away_team.id)

        if home_pos is None or away_pos is None:
            return Prediction(match.id, self.name, match.home_team.id, HOME_PRIOR)

        if home_pos < away_pos:  # lower position number = higher on ladder
            return Prediction(match.id, self.name, match.home_team.id, LADDER_CONFIDENCE)
        if away_pos < home_pos:
            return Prediction(match.id, self.name, match.away_team.id, LADDER_CONFIDENCE)
        return Prediction(match.id, self.name, match.home_team.id, HOME_PRIOR)
