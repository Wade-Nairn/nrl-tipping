"""Tests for Final Tip probability calibration and confidence tiers."""
import pytest

from app.routes import _tier
from nrltip.recommender import PREDICTOR_ORDER, predict_p_home


def _model(calibration=None):
    # intercept -1 with weight 2 gives z = 2p - 1: antisymmetric around p=0.5,
    # so mirrored inputs produce mirrored probabilities.
    return {"intercept": -1.0,
            "weights": {name: (2.0 if name == "elo" else 0.0) for name in PREDICTOR_ORDER},
            "calibration": calibration}


def test_predict_without_calibration_is_raw_sigmoid():
    m = _model(calibration=None)
    p = predict_p_home(m, {"elo": 0.8})
    assert 0.5 < p < 1.0


def test_calibration_is_monotone_and_never_flips_pick():
    cal = {"a": 1.8, "b": 0.4}  # under-confident model: stretch + shift up
    raw_model, cal_model = _model(None), _model(cal)
    prev = 0.0
    for elo_p in (0.55, 0.65, 0.75, 0.85, 0.95):
        raw = predict_p_home(raw_model, {"elo": elo_p})
        calibrated = predict_p_home(cal_model, {"elo": elo_p})
        assert (raw >= 0.5) == (calibrated >= 0.5), "calibration must not flip the pick"
        assert calibrated >= prev, "calibration must be monotone"
        prev = calibrated
    # Mirrored input gives the mirrored probability.
    home = predict_p_home(cal_model, {"elo": 0.8})
    away = predict_p_home(cal_model, {"elo": 0.2})
    assert home == pytest.approx(1.0 - away)


def test_calibrated_pick_confidence_never_below_half():
    cal = {"a": 1.0, "b": -2.0}  # pathological downward shift
    p = predict_p_home(_model(cal), {"elo": 0.52})
    assert 0.5 <= max(p, 1 - p)


def test_tier_boundaries():
    assert _tier(None) is None
    assert _tier(0.70) == "banker"
    assert _tier(0.699) == "lean"
    assert _tier(0.60) == "lean"
    assert _tier(0.599) == "coinflip"
