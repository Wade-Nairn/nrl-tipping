"""Predictor registry — core predictors, adjusted variants, and the two player-based models."""
from nrltip.predictors.base import Predictor
from nrltip.predictors.baseline import BaselinePredictor
from nrltip.predictors.form import FormPredictor
from nrltip.predictors.form_adj import FormAdjustedPredictor
from nrltip.predictors.pythag import PythagoreanPredictor
from nrltip.predictors.pythag_adj import PythagoreanAdjustedPredictor
from nrltip.predictors.elo import EloPredictor
from nrltip.predictors.elo_news import EloNewsPredictor
from nrltip.predictors.logreg import LogRegPredictor
from nrltip.predictors.odds import OddsPredictor
from nrltip.predictors.player_form import PlayerFormPredictor

REGISTRY: dict[str, type[Predictor]] = {
    BaselinePredictor.name: BaselinePredictor,
    FormPredictor.name: FormPredictor,
    FormAdjustedPredictor.name: FormAdjustedPredictor,
    PythagoreanPredictor.name: PythagoreanPredictor,
    PythagoreanAdjustedPredictor.name: PythagoreanAdjustedPredictor,
    EloPredictor.name: EloPredictor,
    EloNewsPredictor.name: EloNewsPredictor,
    PlayerFormPredictor.name: PlayerFormPredictor,
    LogRegPredictor.name: LogRegPredictor,
    OddsPredictor.name: OddsPredictor,
}
