"""Bookie-odds predictor.

Reads the most recent `odds_snapshots` row captured at or before ``as_of``
(so odds backfilled after a match can never change a historic pick), removes
the overround, and picks the favourite. Returns None when no snapshot exists
(e.g. The Odds API key isn't set yet) — the dashboard renders this as an
em-dash.
"""
from __future__ import annotations

from datetime import datetime, timezone

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor


class OddsPredictor(Predictor):
    name = "odds"

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        # Odds published any time before the match starts are legitimate (they
        # can't leak the result), so cut off at kickoff rather than `as_of`
        # (round start) — a snapshot taken mid-round for a later game counts.
        ko = match.kickoff_utc
        if ko.tzinfo is not None:
            ko = ko.astimezone(timezone.utc)
        cutoff = ko.strftime("%Y-%m-%d %H:%M:%S")  # matches CURRENT_TIMESTAMP format
        row = self.conn.execute(
            """SELECT home_decimal, away_decimal FROM odds_snapshots
               WHERE match_id = ? AND home_decimal IS NOT NULL AND away_decimal IS NOT NULL
                 AND datetime(fetched_at) <= datetime(?)
               ORDER BY fetched_at DESC, id DESC LIMIT 1""",
            (match.id, cutoff),
        ).fetchone()
        if not row:
            return None

        implied_home = 1.0 / row["home_decimal"]
        implied_away = 1.0 / row["away_decimal"]
        total = implied_home + implied_away
        if total <= 0:
            return None
        prob_home = implied_home / total
        if prob_home >= 0.5:
            return Prediction(match.id, self.name, match.home_team.id, prob_home)
        return Prediction(match.id, self.name, match.away_team.id, 1 - prob_home)
