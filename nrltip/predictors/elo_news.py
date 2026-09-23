"""Team-news predictor — uses scraped team lists + zerotackle player ratings.

Computes ``team_strength = sum of starting players' ratings`` for each side
(top 13, or whoever has is_on_field=1), then maps the difference to a win
probability via an Elo-style logistic.

Returns ``None`` when either team's list hasn't been scraped yet — e.g. for
historical rounds before we started capturing team lists. Once the Tuesday/
Saturday cron has run, the upcoming round will populate.
"""
from __future__ import annotations

from datetime import datetime, timezone

from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor

# SCALE on a per-player rating scale: 200-point per-player average gap ≈ 76% confidence.
# Using averages (not sums) keeps results comparable between teams with different
# numbers of zerotackle-matched players (academy/fringe call-ups skew sums).
SCALE = 200.0
HOME_BONUS = 30.0  # per-player home edge

MIN_RATED_PLAYERS = 10


def _team_avg_rating(conn, match_id: int, team_id: int,
                     as_of: datetime | None = None) -> tuple[float, int] | None:
    """Return (avg_rating, n_players_used). Prefers isOnField=1 starters; falls back
    to the top 17 listed players when isOnField isn't populated (upcoming matches).

    Ratings are taken as-of `as_of` via `player_rating_history` (latest snapshot
    at or before that instant — monthly blocks are stamped on the 1st, so a
    match uses its own month's block). Players with no history at that point
    fall back to the current `players.rating` snapshot, which preserves the old
    behaviour for dates predating the history table."""
    if as_of is not None and as_of.tzinfo is not None:
        as_of = as_of.astimezone(timezone.utc)
    cutoff = as_of.strftime("%Y-%m-%d %H:%M:%S") if as_of else None
    rows = conn.execute(
        """SELECT COALESCE(
                    (SELECT h.rating FROM player_rating_history h
                     WHERE h.player_id = p.id AND h.fetched_at <= ?
                     ORDER BY h.fetched_at DESC LIMIT 1),
                    p.rating) AS rating,
                  mp.is_on_field
           FROM match_players mp JOIN players p ON p.id = mp.player_id
           WHERE mp.match_id = ? AND mp.team_id = ?
             AND COALESCE(
                    (SELECT h.rating FROM player_rating_history h
                     WHERE h.player_id = p.id AND h.fetched_at <= ?
                     ORDER BY h.fetched_at DESC LIMIT 1),
                    p.rating) IS NOT NULL""",
        (cutoff, match_id, team_id, cutoff),
    ).fetchall()
    if not rows:
        return None

    starters = [r["rating"] for r in rows if r["is_on_field"]]
    if len(starters) < MIN_RATED_PLAYERS:
        starters = sorted([r["rating"] for r in rows], reverse=True)[:17]
    if len(starters) < MIN_RATED_PLAYERS:
        return None
    return sum(starters) / len(starters), len(starters)


def lineup_prob_home(conn, home_ids: list[int], away_ids: list[int],
                     as_of: datetime) -> float | None:
    """P(home) from the average as-of rating of explicit lineups — used to
    compare announced vs actual sides. Same scale as the predictor."""
    if as_of.tzinfo is not None:
        as_of = as_of.astimezone(timezone.utc)
    cutoff = as_of.strftime("%Y-%m-%d %H:%M:%S")

    def avg(ids: list[int]) -> float | None:
        if not ids:
            return None
        rows = conn.execute(
            f"""SELECT COALESCE(
                       (SELECT h.rating FROM player_rating_history h
                        WHERE h.player_id = p.id AND h.fetched_at <= ?
                        ORDER BY h.fetched_at DESC LIMIT 1),
                       p.rating) AS rating
                FROM players p WHERE p.id IN ({','.join('?' * len(ids))})""",
            (cutoff, *ids),
        ).fetchall()
        ratings = [r["rating"] for r in rows if r["rating"] is not None]
        return sum(ratings) / len(ratings) if len(ratings) >= MIN_RATED_PLAYERS else None

    h, a = avg(home_ids), avg(away_ids)
    if h is None or a is None:
        return None
    return 1.0 / (1.0 + 10.0 ** (-((h + HOME_BONUS) - a) / SCALE))


class EloNewsPredictor(Predictor):
    name = "elo_news"

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        h = _team_avg_rating(self.conn, match.id, match.home_team.id, as_of)
        a = _team_avg_rating(self.conn, match.id, match.away_team.id, as_of)
        if h is None or a is None:
            return None

        diff = (h[0] + HOME_BONUS) - a[0]
        # Elo-style logistic: p_home = 1 / (1 + 10^(-diff / SCALE))
        prob_home = 1.0 / (1.0 + 10.0 ** (-diff / SCALE))

        if prob_home >= 0.5:
            return Prediction(match.id, self.name, match.home_team.id, prob_home)
        return Prediction(match.id, self.name, match.away_team.id, 1 - prob_home)
