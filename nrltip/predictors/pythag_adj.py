"""Pythagorean, adjusted — rolling window within current season + NRL-tuned exponent.

vs. the original PythagoreanPredictor (season-to-date, x=2.37):
- Uses each team's last WINDOW played games this season instead of cumulative.
  A team that started 0-4 but won 5 in a row no longer looks weak.
- Exponent is grid-searched on 2021-2024 (one-off backtest) and hardcoded as
  the value that maximised accuracy on that sample. See EXPONENT_BACKTEST_NOTE.
"""
from __future__ import annotations

from datetime import datetime

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor

EXPONENT = 1.80  # NRL-tuned via scripts/backtest_pythag_exponent.py — peaked at 67.0% on 2021-2024
WINDOW = 8
HOME_BOOST = 0.05
EXPONENT_BACKTEST_NOTE = (
    "Grid-searched [1.5, 1.8, 2.0, 2.2, 2.37, 2.5, 2.7, 3.0] on 2021-2024 history."
)


def _rolling_pf_pa(conn, team_id: int, season: int, as_of: datetime, window: int = WINDOW) -> tuple[int, int] | None:
    rows = conn.execute(
        """SELECT home_team_id, home_score, away_score FROM matches
           WHERE completed = 1 AND season = ? AND kickoff_utc < ?
             AND (home_team_id = ? OR away_team_id = ?)
           ORDER BY kickoff_utc DESC LIMIT ?""",
        (season, as_of.isoformat(), team_id, team_id, window),
    ).fetchall()
    if not rows:
        return None
    pf = pa = 0
    for r in rows:
        if r["home_team_id"] == team_id:
            pf += r["home_score"]
            pa += r["away_score"]
        else:
            pf += r["away_score"]
            pa += r["home_score"]
    return pf, pa


def _xwr(pf: int, pa: int, exponent: float = EXPONENT) -> float:
    if pf == 0 and pa == 0:
        return 0.5
    return (pf ** exponent) / ((pf ** exponent) + (pa ** exponent))


class PythagoreanAdjustedPredictor(Predictor):
    name = "pythag_adj"

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        h = _rolling_pf_pa(self.conn, match.home_team.id, match.season, as_of)
        a = _rolling_pf_pa(self.conn, match.away_team.id, match.season, as_of)
        # Early season: fall back to prior season totals over the same window
        if h is None:
            h = _rolling_pf_pa(self.conn, match.home_team.id, match.season - 1, as_of)
        if a is None:
            a = _rolling_pf_pa(self.conn, match.away_team.id, match.season - 1, as_of)
        if h is None or a is None:
            return None

        h_xwr = _xwr(*h) + HOME_BOOST
        a_xwr = _xwr(*a)
        total = h_xwr + a_xwr
        prob_home = h_xwr / total if total > 0 else 0.5
        if prob_home >= 0.5:
            return Prediction(match.id, self.name, match.home_team.id, prob_home)
        return Prediction(match.id, self.name, match.away_team.id, 1 - prob_home)
