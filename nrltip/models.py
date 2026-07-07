"""Lightweight dataclasses passed between predictors and the rest of the app."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Team:
    id: int
    name: str
    short_name: str | None = None
    abbr: str | None = None


@dataclass(frozen=True)
class Match:
    id: int
    season: int
    round: int
    kickoff_utc: datetime
    venue: str | None
    home_team: Team
    away_team: Team
    home_score: int | None = None
    away_score: int | None = None
    completed: bool = False


@dataclass(frozen=True)
class Prediction:
    match_id: int
    predictor_name: str
    picked_team_id: int | None
    probability: float | None
