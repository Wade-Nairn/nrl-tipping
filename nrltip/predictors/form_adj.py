"""Form, adjusted — margin- and opponent-strength-weighted.

vs. the original FormPredictor (binary W/L over last 10):
- Each result is a smoothed margin score: 0.5 + tanh(margin / SCALE) / 2
  so a 30-point win counts much more than a 2-point one, but is bounded.
- Each game is weighted by the opponent's season-to-date win rate at the
  time the game was played. Beating a 80% team carries more weight than
  beating a 20% team. Derived from match results — no ladder dependency.
"""
from __future__ import annotations

import math
from datetime import datetime

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor

WINDOW = 10
HOME_BOOST = 0.05
MARGIN_SCALE = 20.0  # tanh saturates around ±40 — average NRL margin ~17pts


def _smoothed_result(team_score: int, opp_score: int) -> float:
    margin = team_score - opp_score
    return 0.5 + math.tanh(margin / MARGIN_SCALE) / 2


def _opp_winrate(conn, opp_id: int, season: int, as_of: datetime) -> float:
    """Opponent's season-to-date win rate as of `as_of` (0.5 if no games yet)."""
    rows = conn.execute(
        """SELECT home_team_id, home_score, away_score FROM matches
           WHERE completed = 1 AND season = ? AND kickoff_utc < ?
             AND (home_team_id = ? OR away_team_id = ?)""",
        (season, as_of.isoformat(), opp_id, opp_id),
    ).fetchall()
    if not rows:
        return 0.5
    wins = 0.0
    for r in rows:
        is_home = r["home_team_id"] == opp_id
        team_score = r["home_score"] if is_home else r["away_score"]
        opp_score = r["away_score"] if is_home else r["home_score"]
        if team_score > opp_score:
            wins += 1
        elif team_score == opp_score:
            wins += 0.5
    return wins / len(rows)


def _strength_multiplier(opp_winrate: float) -> float:
    """Beating a strong opponent counts ~1.5×; beating a winless one ~0.5×."""
    return 0.5 + opp_winrate


def _adjusted_form(conn, team_id: int, as_of: datetime, window: int = WINDOW) -> float | None:
    rows = conn.execute(
        """SELECT season, round, kickoff_utc, home_team_id, away_team_id, home_score, away_score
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

    weighted_sum = 0.0
    total_weight = 0.0
    for i, r in enumerate(rows):
        recency = len(rows) - i  # most recent game gets the highest decay weight
        is_home = r["home_team_id"] == team_id
        team_score = r["home_score"] if is_home else r["away_score"]
        opp_score = r["away_score"] if is_home else r["home_score"]
        opp_id = r["away_team_id"] if is_home else r["home_team_id"]
        result = _smoothed_result(team_score, opp_score)

        game_kickoff = datetime.fromisoformat(r["kickoff_utc"])
        opp_w = _strength_multiplier(_opp_winrate(conn, opp_id, r["season"], game_kickoff))
        w = recency * opp_w
        weighted_sum += w * result
        total_weight += w

    return weighted_sum / total_weight if total_weight > 0 else None


class FormAdjustedPredictor(Predictor):
    name = "form_adj"

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        h = _adjusted_form(self.conn, match.home_team.id, as_of)
        a = _adjusted_form(self.conn, match.away_team.id, as_of)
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
