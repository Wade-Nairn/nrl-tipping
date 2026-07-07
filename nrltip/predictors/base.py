"""Abstract Predictor interface. All six predictors implement this shape."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from sqlite3 import Connection

from nrltip.models import Match, Prediction


class Predictor(ABC):
    name: str = "abstract"

    def __init__(self, conn: Connection):
        self.conn = conn

    def fit(self, as_of: datetime) -> None:
        """Train using only data with kickoff_utc < as_of. No-op for stateless predictors."""

    @abstractmethod
    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        """Return prediction or None if the predictor has no opinion (e.g. missing odds)."""
