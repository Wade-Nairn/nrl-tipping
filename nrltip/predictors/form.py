"""Form: weighted win-ratio over each team's last N *played* games (skips byes).

More recent games carry more weight (linear decay). Home prior is applied to
the home team's score so a tie in form still picks home.
"""
from __future__ import annotations

from datetime import datetime

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor

WINDOW = 10
HOME_BOOST = 0.05  # added to home_score before normalising


def _team_form(conn, team_id: int, as_of: datetime, window: int = WINDOW) -> float | None:
    """Weighted win-rate over the team's last `window` completed matches before as_of."""
    rows = conn.execute(
        """SELECT home_team_id, away_team_id, home_score, away_score
           FROM matches
           WHERE completed = 1
             AND kickoff_utc < ?
             AND (home_team_id = ? OR away_team_id = ?)
           ORDER BY kickoff_utc DESC
           LIMIT ?""",
        (as_of.isoformat(), team_id, team_id, window),
    ).fetchall()
    if not rows:
        return None

    total_weight = 0.0
    weighted = 0.0
    # Most-recent first; weight = N, N-1, ..., 1
    for i, r in enumerate(rows):
        w = len(rows) - i
        is_home = r["home_team_id"] == team_id
        team_score = r["home_score"] if is_home else r["away_score"]
        opp_score = r["away_score"] if is_home else r["home_score"]
        if team_score > opp_score:
            result = 1.0
        elif team_score < opp_score:
            result = 0.0
        else:
            result = 0.5
        weighted += w * result
        total_weight += w
    return weighted / total_weight


class FormPredictor(Predictor):
    name = "form"

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        h = _team_form(self.conn, match.home_team.id, as_of)
        a = _team_form(self.conn, match.away_team.id, as_of)
        if h is None and a is None:
            return None
        h = 0.5 if h is None else h
        a = 0.5 if a is None else a

        h_adj = h + HOME_BOOST
        total = h_adj + a
        prob_home = h_adj / total if total > 0 else 0.5
        if prob_home >= 0.5:
            return Prediction(match.id, self.name, match.home_team.id, prob_home)
        return Prediction(match.id, self.name, match.away_team.id, 1 - prob_home)
