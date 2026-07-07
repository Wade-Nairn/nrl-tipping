"""Compute and persist predictions + recommendation for matches.

The dashboard is a pure read of the `predictions` table — this module is the
single writer (alongside backfill scripts). Two entry points:

- ``recompute(season=None)`` — sweep every completed round and fill in any
  missing rows. Used by the Monday cron + admin "Recompute" button. Respects
  the post-kickoff freeze (locked rows are never overwritten).

- ``recompute_upcoming(season=None)`` — refresh predictions for the next
  uncompleted round. Used after each fetch job in the scheduler and via the
  per-match scrape path so the dashboard always shows up-to-date picks for
  the round about to be played.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone

from nrltip import recommender
from nrltip.db import connect
from nrltip.models import Match, Team
from nrltip.predictors import REGISTRY


def _row_to_match(r) -> Match:
    ko = datetime.fromisoformat(r["kickoff_utc"].replace("Z", "+00:00"))
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    return Match(
        id=r["id"], season=r["season"], round=r["round"],
        kickoff_utc=ko,
        venue=r["venue"],
        home_team=Team(id=r["home_team_id"], name=""),
        away_team=Team(id=r["away_team_id"], name=""),
        home_score=r["home_score"], away_score=r["away_score"],
        completed=bool(r["completed"]),
    )


# Pre-kickoff: refine the prediction freely (rows with locked_at set are never
# touched, even here — belt and braces). Post-kickoff: insert if missing, but
# flag the row as backfilled so reconstructed history is distinguishable from
# predictions that were genuinely made before kickoff.
_SQL_UPSERT = """INSERT INTO predictions
                   (match_id, predictor_name, picked_team_id, probability,
                    predicted_at, model_trained_at)
                 VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
                 ON CONFLICT(match_id, predictor_name) DO UPDATE SET
                   picked_team_id=excluded.picked_team_id,
                   probability=excluded.probability,
                   predicted_at=CURRENT_TIMESTAMP,
                   model_trained_at=excluded.model_trained_at
                 WHERE predictions.locked_at IS NULL"""
_SQL_INSERT_BACKFILL = """INSERT OR IGNORE INTO predictions
                          (match_id, predictor_name, picked_team_id, probability,
                           predicted_at, locked_at, is_backfilled, model_trained_at)
                          VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1, ?)"""


def _load_round_matches(conn, season: int, round_num: int) -> list[Match]:
    rows = conn.execute(
        """SELECT id, season, round, kickoff_utc, venue, home_team_id, away_team_id,
                  home_score, away_score, completed
           FROM matches WHERE season=? AND round=? ORDER BY kickoff_utc""",
        (season, round_num),
    ).fetchall()
    return [_row_to_match(r) for r in rows]


def _recompute_matches(conn, matches: list[Match]) -> int:
    """Compute predictions + recommendation for `matches`. Returns the number
    of predictions written (per-predictor + recommendation per match).

    For locked matches (kickoff in the past), existing per-predictor rows are
    preserved and reused as the inputs to the recommendation blend — so the
    stored Final Tip is always derivable from the displayed predictor pills.
    For unlocked matches, predictors run fresh and the recommendation reflects
    the latest data."""
    if not matches:
        return 0
    round_start = min(m.kickoff_utc for m in matches)
    predictors = [cls(conn) for cls in REGISTRY.values()]
    for p in predictors:
        p.fit(round_start)
    now = datetime.now(timezone.utc)
    model = recommender.load_model(conn)

    model_trained_at = model.get("trained_at") if model else None

    written = 0
    for m in matches:
        locked = m.kickoff_utc < now
        sql = _SQL_INSERT_BACKFILL if locked else _SQL_UPSERT

        # Freeze whatever exists the first time we see the match post-kickoff,
        # recording *when* it was frozen instead of leaving the lock implicit.
        # Frozen rows are authoritative from here on — including NULL picks,
        # which mean "the predictor had no opinion before kickoff".
        cached: dict[str, tuple[int | None, float | None]] = {}
        if locked:
            conn.execute(
                "UPDATE predictions SET locked_at = CURRENT_TIMESTAMP "
                "WHERE match_id = ? AND locked_at IS NULL",
                (m.id,),
            )
            for r in conn.execute(
                """SELECT predictor_name, picked_team_id, probability
                   FROM predictions WHERE match_id = ?""",
                (m.id,),
            ):
                cached[r["predictor_name"]] = (r["picked_team_id"], r["probability"])

        p_home_by_predictor: dict[str, float] = {}
        for p in predictors:
            if locked and p.name in cached:
                picked, prob = cached[p.name]
            else:
                pred = p.predict(m, as_of=round_start)
                picked = pred.picked_team_id if pred else None
                prob = pred.probability if pred else None
                cur = conn.execute(sql, (m.id, p.name, picked, prob, None))
                if cur.rowcount:
                    written += 1
                elif locked:
                    # Insert was ignored — a row appeared since we read the
                    # cache. The stored row is the record; don't let a value
                    # that was never persisted leak into the blend.
                    picked = prob = None
            if picked is not None and prob is not None:
                p_home_by_predictor[p.name] = prob if picked == m.home_team.id else (1 - prob)

        # Recommendation: a frozen row (even a NULL one) is kept as-is;
        # otherwise blend the stored/fresh per-predictor values.
        if locked and "recommendation" in cached:
            continue
        if model and p_home_by_predictor:
            p_home = recommender.predict_p_home(model, p_home_by_predictor)
            if p_home >= 0.5:
                rec_picked, rec_prob = m.home_team.id, p_home
            else:
                rec_picked, rec_prob = m.away_team.id, 1 - p_home
            cur = conn.execute(sql, (m.id, "recommendation", rec_picked, rec_prob,
                                     model_trained_at))
            if cur.rowcount:
                written += 1
    conn.commit()
    return written


def recompute(season: int | None = None) -> dict:
    """Sweep every completed round and ensure predictions exist for it."""
    conn = connect()
    if season is None:
        seasons = [r["season"] for r in conn.execute(
            "SELECT DISTINCT season FROM matches WHERE completed=1 ORDER BY season")]
    else:
        seasons = [season]

    total = 0
    for s in seasons:
        rounds = [r["round"] for r in conn.execute(
            "SELECT DISTINCT round FROM matches WHERE season=? AND completed=1 ORDER BY round", (s,))]
        for rn in rounds:
            t0 = time.time()
            matches = _load_round_matches(conn, s, rn)
            if not matches:
                continue
            written = _recompute_matches(conn, matches)
            total += written
            print(f"  {s} R{rn:>2}: {len(matches)} matches  ({time.time() - t0:.1f}s)",
                  file=sys.stderr)
    conn.close()
    return {"predictions_written": total}


def recompute_upcoming(season: int | None = None) -> dict:
    """Refresh predictions for the next uncompleted round.

    With ``season=None`` we pick the next round in time across all seasons
    (matches the dashboard's "upcoming round" selector). With a season given
    we pick the earliest uncompleted round in that season. Returns a small
    summary noting which round was processed.
    """
    conn = connect()
    if season is None:
        # No kickoff filter: an in-progress round still gets its missing rows
        # filled (locked rows can't be overwritten, so this is safe), matching
        # the season-given branch below.
        row = conn.execute(
            """SELECT season, round FROM matches
               WHERE completed = 0
               ORDER BY kickoff_utc ASC LIMIT 1""",
        ).fetchone()
        if not row:
            conn.close()
            return {"upcoming_round": None, "predictions_written": 0}
        target_season, target_round = row["season"], row["round"]
    else:
        row = conn.execute(
            """SELECT round FROM matches
               WHERE season = ? AND completed = 0
               ORDER BY kickoff_utc ASC LIMIT 1""",
            (season,),
        ).fetchone()
        if not row:
            conn.close()
            return {"season": season, "upcoming_round": None, "predictions_written": 0}
        target_season, target_round = season, row["round"]

    t0 = time.time()
    matches = _load_round_matches(conn, target_season, target_round)
    written = _recompute_matches(conn, matches)
    conn.close()
    print(f"  {target_season} R{target_round:>2} (upcoming): {len(matches)} matches  "
          f"({time.time() - t0:.1f}s)", file=sys.stderr)
    return {"season": target_season, "upcoming_round": target_round,
            "predictions_written": written}


if __name__ == "__main__":
    print(recompute())
