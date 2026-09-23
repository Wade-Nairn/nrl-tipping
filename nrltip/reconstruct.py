"""One-off reconstruction of locked predictions for a past round.

When the freeze logic was added, predictions for already-played rounds had
already been overwritten by retrained models. The per-predictor predictions
are still approximately correct (each was computed with ``as_of=round_start``
so the predictors didn't peek at future data), but the recommender Final Tip
was never persisted and is recomputed live against the *current* model — so
it drifts every time the recommender retrains.

This module rebuilds a "what would the model have looked like just before
kickoff" recommender for one or more rounds, applies it to the existing
per-predictor predictions, and writes the resulting Final Tip into the
``predictions`` table as ``predictor_name='recommendation'``. The canonical
``recommender_model`` row is left untouched so future-round predictions keep
using the fully-trained model.

Caveats:
- Faithful rows (made before kickoff) are skipped unless
  ``include_faithful=True`` — used when the blend itself changes and the
  whole season should reflect it. Overwritten rows are flagged backfilled.
- This only updates the ``recommendation`` row. Per-predictor rows stay as
  they are — they're already as_of-correct for the predictors themselves.
"""
from __future__ import annotations

import sys

from nrltip import recommender
from nrltip.db import connect


def reconstruct_round(season: int, round_num: int, db_path=None,
                      include_faithful: bool = False) -> dict:
    conn = connect(db_path)
    matches = conn.execute(
        """SELECT id, kickoff_utc, home_team_id, away_team_id
           FROM matches WHERE season = ? AND round = ?
           ORDER BY kickoff_utc""",
        (season, round_num),
    ).fetchall()
    if not matches:
        conn.close()
        return {"season": season, "round": round_num, "matches": 0, "rebuilt": 0,
                "error": "no matches"}

    cutoff = min(m["kickoff_utc"] for m in matches)

    # Train a temporary recommender on data through `cutoff` only. Use the same
    # last_n=3 window the canonical model uses.
    try:
        model = recommender.train(conn, last_n=3, as_of_utc=cutoff, persist=False)
    except RuntimeError as e:
        conn.close()
        return {"season": season, "round": round_num, "matches": len(matches),
                "rebuilt": 0, "error": str(e)}

    rebuilt = skipped_faithful = 0
    for m in matches:
        # By default never overwrite a recommendation that was genuinely made
        # before kickoff — reconstruction only improves reconstructed rows.
        faithful = not include_faithful and conn.execute(
            """SELECT 1 FROM predictions
               WHERE match_id = ? AND predictor_name = 'recommendation'
                 AND is_backfilled = 0""",
            (m["id"],),
        ).fetchone()
        if faithful:
            skipped_faithful += 1
            continue
        rows = conn.execute(
            """SELECT predictor_name, picked_team_id, probability
               FROM predictions
               WHERE match_id = ? AND predictor_name != 'recommendation'""",
            (m["id"],),
        ).fetchall()
        p_home_by_predictor: dict[str, float] = {}
        for r in rows:
            if r["picked_team_id"] is None or r["probability"] is None:
                continue
            is_home = r["picked_team_id"] == m["home_team_id"]
            p_home_by_predictor[r["predictor_name"]] = (
                r["probability"] if is_home else 1.0 - r["probability"]
            )
        if not p_home_by_predictor:
            continue

        p_home = recommender.predict_p_home(model, p_home_by_predictor)
        if p_home >= 0.5:
            rec_picked, rec_prob = m["home_team_id"], p_home
        else:
            rec_picked, rec_prob = m["away_team_id"], 1.0 - p_home

        # Deliberate repair of a locked row: overwrite, but flag the result as
        # backfilled and record the as-of instant of the temporary model so
        # reconstructed history stays distinguishable from live predictions.
        conn.execute(
            """INSERT INTO predictions
                (match_id, predictor_name, picked_team_id, probability,
                 predicted_at, locked_at, is_backfilled, model_trained_at)
               VALUES (?, 'recommendation', ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1, ?)
               ON CONFLICT(match_id, predictor_name) DO UPDATE SET
                 picked_team_id = excluded.picked_team_id,
                 probability = excluded.probability,
                 predicted_at = excluded.predicted_at,
                 locked_at = COALESCE(predictions.locked_at, excluded.locked_at),
                 is_backfilled = 1,
                 model_trained_at = excluded.model_trained_at""",
            (m["id"], rec_picked, rec_prob, cutoff),
        )
        rebuilt += 1

    conn.commit()
    summary = {
        "season": season, "round": round_num,
        "matches": len(matches), "rebuilt": rebuilt,
        "skipped_faithful": skipped_faithful,
        "cutoff_utc": cutoff,
        "training_seasons": model["training_seasons"],
        "n_training_matches": model["n_training_matches"],
    }
    conn.close()
    return summary


def reconstruct_season(season: int, db_path=None,
                       include_faithful: bool = False) -> list[dict]:
    conn = connect(db_path)
    rounds = [r["round"] for r in conn.execute(
        "SELECT DISTINCT round FROM matches WHERE season=? AND completed=1 ORDER BY round",
        (season,),
    )]
    conn.close()
    out = []
    for rn in rounds:
        summary = reconstruct_round(season, rn, db_path=db_path,
                                    include_faithful=include_faithful)
        out.append(summary)
        print(f"  S{season} R{rn}: rebuilt {summary['rebuilt']}/{summary['matches']}",
              file=sys.stderr)
    return out
