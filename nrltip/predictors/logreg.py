"""Logistic regression on engineered features.

Features (all from the home team's POV):
  - form_diff:        home weighted W/L - away weighted W/L (last 10 played)
  - pythag_diff:      home season xWR - away season xWR
  - ladder_pos_diff:  away ladder position - home ladder position (positive = home higher)

The target is 1 when home wins, 0 when away wins. Draws are excluded from
training. fit() walks every completed historical match strictly before `as_of`,
computes features using only data that was available at *that* match's kickoff,
and trains a LogisticRegression. Predict reuses the fitted model.
"""
from __future__ import annotations

from datetime import datetime

from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor
from nrltip.predictors.form import _team_form
from nrltip.predictors.pythag import _season_pf_pa, _xwr

MIN_TRAINING_ROWS = 50


def _ladder_position(conn, team_id: int, season: int, round_: int) -> int | None:
    row = conn.execute(
        "SELECT position FROM ladder WHERE season=? AND round=? AND team_id=?",
        (season, round_ - 1, team_id),
    ).fetchone()
    return row["position"] if row else None


def _features(conn, match_row, as_of: datetime) -> list[float] | None:
    h_id = match_row["home_team_id"]
    a_id = match_row["away_team_id"]
    season = match_row["season"]
    round_ = match_row["round"]

    h_form = _team_form(conn, h_id, as_of)
    a_form = _team_form(conn, a_id, as_of)
    if h_form is None or a_form is None:
        return None
    form_diff = h_form - a_form

    h_pf = _season_pf_pa(conn, h_id, season, as_of) or _season_pf_pa(conn, h_id, season - 1, as_of)
    a_pf = _season_pf_pa(conn, a_id, season, as_of) or _season_pf_pa(conn, a_id, season - 1, as_of)
    if h_pf is None or a_pf is None:
        return None
    pythag_diff = _xwr(*h_pf) - _xwr(*a_pf)

    h_pos = _ladder_position(conn, h_id, season, round_)
    a_pos = _ladder_position(conn, a_id, season, round_)
    if h_pos is None or a_pos is None:
        ladder_pos_diff = 0.0
    else:
        ladder_pos_diff = float(a_pos - h_pos)

    return [form_diff, pythag_diff, ladder_pos_diff]


class LogRegPredictor(Predictor):
    name = "logreg"

    def __init__(self, conn):
        super().__init__(conn)
        self.model: LogisticRegression | None = None
        self.scaler: StandardScaler | None = None
        self._fitted_as_of: datetime | None = None

    def fit(self, as_of: datetime) -> None:
        if self._fitted_as_of == as_of:
            return
        rows = self.conn.execute(
            """SELECT id, season, round, kickoff_utc, home_team_id, away_team_id,
                      home_score, away_score
               FROM matches
               WHERE completed = 1 AND kickoff_utc < ?
               ORDER BY kickoff_utc ASC""",
            (as_of.isoformat(),),
        ).fetchall()

        X, y = [], []
        for r in rows:
            if r["home_score"] == r["away_score"]:
                continue  # skip draws
            kickoff = datetime.fromisoformat(r["kickoff_utc"])
            feats = _features(self.conn, r, kickoff)
            if feats is None:
                continue
            X.append(feats)
            y.append(1 if r["home_score"] > r["away_score"] else 0)

        if len(X) < MIN_TRAINING_ROWS:
            self.model = None
            self._fitted_as_of = as_of
            return

        scaler = StandardScaler().fit(X)
        Xs = scaler.transform(X)
        model = LogisticRegression(max_iter=500).fit(Xs, y)
        self.model = model
        self.scaler = scaler
        self._fitted_as_of = as_of

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        if self._fitted_as_of is None:
            self.fit(as_of)
        if self.model is None or self.scaler is None:
            return None

        match_row = {
            "home_team_id": match.home_team.id,
            "away_team_id": match.away_team.id,
            "season": match.season,
            "round": match.round,
        }
        feats = _features(self.conn, match_row, as_of)
        if feats is None:
            return None
        Xs = self.scaler.transform([feats])
        prob_home = float(self.model.predict_proba(Xs)[0, 1])
        if prob_home >= 0.5:
            return Prediction(match.id, self.name, match.home_team.id, prob_home)
        return Prediction(match.id, self.name, match.away_team.id, 1 - prob_home)
