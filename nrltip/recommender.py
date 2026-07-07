"""Stacked-ensemble recommender.

Treats each predictor's P(home wins) as a feature and trains a logistic
regression to predict the actual home-wins-or-not target. The fitted
coefficients become the per-predictor weights; the model output is the
recommendation column.

Two entry points:

- ``train(conn, exclude_season=None)`` — fit one model on all completed
  non-draw matches (optionally holding out a season). Persists to the
  ``recommender_model`` table when ``persist=True``.
- ``backtest(conn)`` — leave-one-season-out: for each season, fit on the
  other seasons and report accuracy on the held-out one. Prints a table and
  returns it.

The model is intentionally small (one LogReg with 8 inputs + intercept) so it
generalises well and is cheap to retrain after every weekly fetch.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Iterable

from sklearn.linear_model import LogisticRegression

from nrltip.predictors import REGISTRY

# Stable ordering so cached weights line up with feature columns.
PREDICTOR_ORDER: list[str] = sorted(REGISTRY.keys())
MISSING_P_HOME = 0.5  # neutral fallback when a predictor has no opinion


def _load_features(conn: sqlite3.Connection,
                   seasons: Iterable[int] | None = None,
                   exclude_season: int | None = None,
                   as_of_utc: str | None = None) -> tuple[list[list[float]], list[int]]:
    """Return (X, y) for completed non-draw matches with cached predictions.

    ``as_of_utc`` (ISO string) filters out matches kicked off at/after that
    instant — used for reconstructing what the model would have been at a
    given point in time, without leakage from later results.
    """
    where = ["m.completed = 1", "m.home_score != m.away_score"]
    params: list = []
    if seasons is not None:
        seasons_list = list(seasons)
        where.append(f"m.season IN ({','.join('?' * len(seasons_list))})")
        params.extend(seasons_list)
    if exclude_season is not None:
        where.append("m.season != ?")
        params.append(exclude_season)
    if as_of_utc is not None:
        where.append("datetime(m.kickoff_utc) < datetime(?)")
        params.append(as_of_utc)

    rows = conn.execute(
        f"""SELECT m.id AS match_id, m.home_team_id,
                   (m.home_score > m.away_score) AS home_won
            FROM matches m WHERE {' AND '.join(where)}
            ORDER BY m.kickoff_utc""",
        params,
    ).fetchall()
    if not rows:
        return [], []

    match_ids = [r["match_id"] for r in rows]
    ph = ",".join("?" * len(match_ids))
    pred_rows = conn.execute(
        f"""SELECT p.match_id, p.predictor_name, p.picked_team_id, p.probability,
                   m.home_team_id
            FROM predictions p JOIN matches m ON m.id = p.match_id
            WHERE p.match_id IN ({ph})""",
        match_ids,
    ).fetchall()

    # match_id -> {predictor_name: p_home}
    p_home_by_match: dict[int, dict[str, float]] = {mid: {} for mid in match_ids}
    for pr in pred_rows:
        if pr["picked_team_id"] is None or pr["probability"] is None:
            continue
        is_home = pr["picked_team_id"] == pr["home_team_id"]
        p_home = pr["probability"] if is_home else 1.0 - pr["probability"]
        p_home_by_match[pr["match_id"]][pr["predictor_name"]] = p_home

    X, y = [], []
    for r in rows:
        feats = [
            p_home_by_match[r["match_id"]].get(name, MISSING_P_HOME)
            for name in PREDICTOR_ORDER
        ]
        X.append(feats)
        y.append(1 if r["home_won"] else 0)
    return X, y


def train(conn: sqlite3.Connection,
          exclude_season: int | None = None,
          seasons: Iterable[int] | None = None,
          last_n: int | None = None,
          persist: bool = True,
          as_of_utc: str | None = None) -> dict:
    """Fit the recommender.

    Selection precedence: explicit ``seasons`` wins, else ``last_n`` most-recent
    completed seasons, else all completed seasons. ``exclude_season`` is then
    applied (used by leave-one-out backtest). ``as_of_utc`` further filters
    out any match kicked off at/after that instant — useful for reconstructing
    what the model looked like before a specific round.
    """
    seasons_with_data = [r["season"] for r in conn.execute(
        "SELECT DISTINCT season FROM matches WHERE completed = 1 ORDER BY season")]
    if seasons is not None:
        candidate = [s for s in seasons_with_data if s in set(seasons)]
    elif last_n is not None:
        candidate = seasons_with_data[-last_n:]
    else:
        candidate = list(seasons_with_data)
    training_seasons = [s for s in candidate if s != exclude_season]

    X, y = _load_features(conn, seasons=training_seasons, as_of_utc=as_of_utc)
    if len(X) < 50:
        raise RuntimeError(f"Not enough training data: {len(X)} rows")

    model = LogisticRegression(max_iter=500, C=1.0).fit(X, y)
    weights = dict(zip(PREDICTOR_ORDER, [float(w) for w in model.coef_[0]]))
    intercept = float(model.intercept_[0])

    if persist:
        conn.execute("DELETE FROM recommender_model WHERE id = 1")
        conn.execute(
            """INSERT INTO recommender_model
               (id, intercept, weights_json, predictor_order_json,
                training_seasons_json, n_training_matches)
               VALUES (1, ?, ?, ?, ?, ?)""",
            (intercept, json.dumps(weights), json.dumps(PREDICTOR_ORDER),
             json.dumps(training_seasons), len(X)),
        )
        conn.commit()

    return {
        "weights": weights,
        "intercept": intercept,
        "training_seasons": training_seasons,
        "n_training_matches": len(X),
    }


def load_model(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT * FROM recommender_model WHERE id = 1").fetchone()
    if not row:
        return None
    return {
        "intercept": row["intercept"],
        "weights": json.loads(row["weights_json"]),
        "predictor_order": json.loads(row["predictor_order_json"]),
        "trained_at": row["trained_at"],
        "training_seasons": json.loads(row["training_seasons_json"]),
        "n_training_matches": row["n_training_matches"],
    }


def predict_p_home(model: dict, p_home_by_predictor: dict[str, float]) -> float:
    """Apply trained weights to per-predictor P(home) values; sigmoid -> P(home)."""
    import math
    z = model["intercept"]
    for name, w in model["weights"].items():
        p = p_home_by_predictor.get(name, MISSING_P_HOME)
        z += w * p
    return 1.0 / (1.0 + math.exp(-z))


def backtest(conn: sqlite3.Connection, last_n: int | None = None) -> list[dict]:
    """Leave-one-season-out: fit weights on the other seasons and score the held-out one.

    When ``last_n`` is set, candidate training pool is restricted to the most-recent
    N seasons (still excluding the held-out one).
    """
    seasons = [r["season"] for r in conn.execute(
        "SELECT DISTINCT season FROM matches WHERE completed = 1 ORDER BY season")]
    out = []
    for s in seasons:
        result = train(conn, exclude_season=s, last_n=last_n, persist=False)
        X_test, y_test = _load_features(conn, seasons=[s])
        if not X_test:
            continue
        import math
        correct = 0
        for x, y in zip(X_test, y_test):
            z = result["intercept"]
            for name, w in result["weights"].items():
                idx = PREDICTOR_ORDER.index(name)
                z += w * x[idx]
            pred_home = 1.0 / (1.0 + math.exp(-z)) >= 0.5
            if int(pred_home) == y:
                correct += 1
        out.append({
            "season": s,
            "correct": correct,
            "total": len(y_test),
            "accuracy": correct / len(y_test),
            "weights": result["weights"],
            "intercept": result["intercept"],
        })
    return out
