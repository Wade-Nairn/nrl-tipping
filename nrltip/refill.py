"""Deliberate repair: fill NULL picks in locked prediction rows.

When source data was missing at kickoff (odds not captured, team list not
scraped), the freeze logic locks a NULL pick — an honest "no opinion at the
time". After backfilling the source data (closing odds, historic lineups,
monthly ratings), this module re-runs ONLY those predictors for ONLY the NULL
rows and re-blends the affected rounds' recommendations.

Invariant preserved: rows with a non-NULL pick are never modified; faithful
(`is_backfilled=0`) recommendations are never re-blended (reconstruct_round
skips them); every repaired row keeps its `locked_at` and is stamped
`is_backfilled=1`.
"""
from __future__ import annotations

import sys

from nrltip.db import connect
from nrltip.predictors import REGISTRY
from nrltip.recompute import _load_round_matches
from nrltip.reconstruct import reconstruct_round

_SQL_FILL = """UPDATE predictions
               SET picked_team_id = ?, probability = ?,
                   predicted_at = CURRENT_TIMESTAMP, is_backfilled = 1
               WHERE id = ? AND picked_team_id IS NULL"""

# Full-recalc variant: may rewrite values of rows that are ALREADY flagged as
# reconstructions. The is_backfilled=1 guard is what keeps faithful rows safe.
_SQL_RECALC = """UPDATE predictions
                 SET picked_team_id = ?, probability = ?,
                     predicted_at = CURRENT_TIMESTAMP
                 WHERE id = ? AND is_backfilled = 1"""


def recalc_season(season: int, db_path=None) -> dict:
    """Re-reconstruct EVERY backfilled prediction row in a season with the
    current best as-of data (closing odds, historic lineups, monthly rating
    blocks), then re-blend the backfilled recommendations round by round.

    Faithful rows (is_backfilled=0, made before kickoff) are never modified.
    Unlocked rows (upcoming round) are left to recompute_upcoming.
    """
    conn = connect(db_path)
    rounds = [r["round"] for r in conn.execute(
        "SELECT DISTINCT round FROM matches WHERE season=? AND completed=1 ORDER BY round",
        (season,),
    )]

    changed_by_predictor: dict[str, int] = {}
    touched_rounds: list[int] = []
    for rn in rounds:
        matches = _load_round_matches(conn, season, rn)
        if not matches:
            continue
        match_by_id = {m.id: m for m in matches}
        ph = ",".join("?" * len(matches))
        rows = conn.execute(
            f"""SELECT id, match_id, predictor_name, picked_team_id, probability
                FROM predictions
                WHERE match_id IN ({ph})
                  AND locked_at IS NOT NULL AND is_backfilled = 1
                  AND predictor_name != 'recommendation'""",
            list(match_by_id),
        ).fetchall()
        if not rows:
            continue

        round_start = min(m.kickoff_utc for m in matches)
        predictors = {name: cls(conn) for name, cls in REGISTRY.items()}
        for p in predictors.values():
            p.fit(round_start)

        round_changed = 0
        for r in rows:
            p = predictors.get(r["predictor_name"])
            if p is None:
                continue
            pred = p.predict(match_by_id[r["match_id"]], as_of=round_start)
            picked = pred.picked_team_id if pred else None
            prob = pred.probability if pred else None
            if picked is None and r["picked_team_id"] is not None:
                # Don't erase an existing reconstruction just because a source
                # is temporarily unavailable — only replace with real values.
                continue
            if (picked, prob) == (r["picked_team_id"], r["probability"]):
                continue
            conn.execute(_SQL_RECALC, (picked, prob, r["id"]))
            changed_by_predictor[p.name] = changed_by_predictor.get(p.name, 0) + 1
            round_changed += 1
        conn.commit()
        touched_rounds.append(rn)
        if round_changed:
            print(f"  {season} R{rn:>2}: {round_changed} rows updated", file=sys.stderr)

    conn.close()

    # Re-blend every round's backfilled recommendations from the (now
    # consistent) per-predictor rows; faithful tips are skipped inside.
    reblended = []
    for rn in touched_rounds:
        summary = reconstruct_round(season, rn, db_path=db_path)
        reblended.append({"round": rn, "rebuilt": summary.get("rebuilt", 0),
                          "error": summary.get("error")})
    return {"season": season, "changed": changed_by_predictor, "reblended": reblended}


def refill_season(season: int, db_path=None) -> dict:
    conn = connect(db_path)
    rounds = [r["round"] for r in conn.execute(
        "SELECT DISTINCT round FROM matches WHERE season=? AND completed=1 ORDER BY round",
        (season,),
    )]

    filled_by_predictor: dict[str, int] = {}
    rounds_touched: list[int] = []
    for rn in rounds:
        matches = _load_round_matches(conn, season, rn)
        if not matches:
            continue
        match_by_id = {m.id: m for m in matches}
        ph = ",".join("?" * len(matches))
        null_rows = conn.execute(
            f"""SELECT id, match_id, predictor_name FROM predictions
                WHERE match_id IN ({ph})
                  AND locked_at IS NOT NULL AND picked_team_id IS NULL
                  AND predictor_name != 'recommendation'""",
            list(match_by_id),
        ).fetchall()
        if not null_rows:
            continue

        round_start = min(m.kickoff_utc for m in matches)
        needed = {r["predictor_name"] for r in null_rows}
        predictors = {name: cls(conn) for name, cls in REGISTRY.items() if name in needed}
        for p in predictors.values():
            p.fit(round_start)

        round_filled = 0
        for r in null_rows:
            p = predictors.get(r["predictor_name"])
            if p is None:
                continue
            pred = p.predict(match_by_id[r["match_id"]], as_of=round_start)
            if pred is None:
                continue
            cur = conn.execute(_SQL_FILL, (pred.picked_team_id, pred.probability, r["id"]))
            if cur.rowcount:
                filled_by_predictor[p.name] = filled_by_predictor.get(p.name, 0) + 1
                round_filled += 1
        conn.commit()

        if round_filled:
            rounds_touched.append(rn)
            print(f"  {season} R{rn:>2}: filled {round_filled} of {len(null_rows)} NULL rows",
                  file=sys.stderr)
    conn.close()

    # Re-blend recommendations for the rounds whose inputs changed.
    # reconstruct_round trains an as-of model and skips faithful
    # (is_backfilled=0) recommendation rows.
    reblended = []
    for rn in rounds_touched:
        summary = reconstruct_round(season, rn, db_path=db_path)
        reblended.append({"round": rn, "rebuilt": summary.get("rebuilt", 0),
                          "error": summary.get("error")})

    return {"season": season, "filled": filled_by_predictor, "reblended": reblended}
