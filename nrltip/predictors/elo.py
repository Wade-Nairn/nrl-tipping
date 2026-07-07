"""Elo ratings adapted from Grant592's rugby Elo write-up.

- K=32, multiplied by a log-margin-of-victory factor
- Home advantage = +70 Elo points
- 1/3 regression to the mean (1500) at the first match of each new season
- Draws score 0.5

`fit(as_of)` walks every completed match before `as_of` chronologically and
builds up `self.ratings`. `predict(match, as_of)` reuses that state.
"""
from __future__ import annotations

import math
from datetime import datetime

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor

K_FACTOR = 32.0
HOME_ADV = 70.0
START_RATING = 1500.0
SEASON_REGRESSION = 1 / 3


def expected_home(r_home: float, r_away: float) -> float:
    return 1.0 / (1.0 + 10.0 ** (((r_away) - (r_home + HOME_ADV)) / 400.0))


def mov_multiplier(margin: int, rating_diff: float) -> float:
    # Grant592: log(|margin|+1) * 2.2 / ((rating_diff * 0.001) + 2.2)
    return math.log(abs(margin) + 1) * 2.2 / ((rating_diff * 0.001) + 2.2)


class EloPredictor(Predictor):
    name = "elo"

    def __init__(self, conn):
        super().__init__(conn)
        self.ratings: dict[int, float] = {}
        self._fitted_as_of: datetime | None = None

    def fit(self, as_of: datetime) -> None:
        if self._fitted_as_of == as_of:
            return
        rows = self.conn.execute(
            """SELECT season, round, home_team_id, away_team_id, home_score, away_score
               FROM matches
               WHERE completed = 1 AND kickoff_utc < ?
               ORDER BY kickoff_utc ASC""",
            (as_of.isoformat(),),
        ).fetchall()

        ratings: dict[int, float] = {}
        last_season: int | None = None

        for r in rows:
            season = r["season"]
            if last_season is not None and season != last_season:
                # Season carryover regression
                for tid in ratings:
                    ratings[tid] = ratings[tid] + SEASON_REGRESSION * (START_RATING - ratings[tid])
            last_season = season

            h_id, a_id = r["home_team_id"], r["away_team_id"]
            r_h = ratings.setdefault(h_id, START_RATING)
            r_a = ratings.setdefault(a_id, START_RATING)
            e_h = expected_home(r_h, r_a)

            home_score, away_score = r["home_score"], r["away_score"]
            margin = home_score - away_score
            if margin > 0:
                actual_h = 1.0
            elif margin < 0:
                actual_h = 0.0
            else:
                actual_h = 0.5

            rating_diff_signed = (r_h + HOME_ADV) - r_a
            # Use the favourite's rating diff for MOV (per FiveThirtyEight convention)
            rating_diff_for_mov = rating_diff_signed if actual_h == 1 else -rating_diff_signed
            mov = mov_multiplier(margin, rating_diff_for_mov) if margin != 0 else 1.0

            delta = K_FACTOR * mov * (actual_h - e_h)
            ratings[h_id] = r_h + delta
            ratings[a_id] = r_a - delta

        self.ratings = ratings
        self._fitted_as_of = as_of

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        if self._fitted_as_of is None:
            self.fit(as_of)
        r_h = self.ratings.get(match.home_team.id, START_RATING)
        r_a = self.ratings.get(match.away_team.id, START_RATING)
        prob_home = expected_home(r_h, r_a)
        if prob_home >= 0.5:
            return Prediction(match.id, self.name, match.home_team.id, prob_home)
        return Prediction(match.id, self.name, match.away_team.id, 1 - prob_home)
