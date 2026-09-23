"""Player Form predictor — recent per-player match stats for the named 17.

Each player carries an exponentially weighted average of their per-game box
score (run metres, line breaks, tackles, errors, …) built only from matches
that kicked off before ``as_of``. A team's profile is the mean over its
lineup; the home-minus-away profile difference feeds a logistic regression
fitted walk-forward on every earlier match, the same way ``logreg`` is. The
regression learns which stats actually predict wins, so there are no
hand-tuned weights.

Lineup: the scraped team list (jerseys 1–17) when we have one, otherwise the
players who took the field (completed matches without a team list — only
reachable in backfills). Players with little history are shrunk toward the
league-average player.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from nrltip.ingest.fetch_player_stats import STAT_FIELDS
from nrltip.models import Match, Prediction
from nrltip.predictors.base import Predictor

FEATURES: list[str] = [f for f in STAT_FIELDS if f != "minutes"] + ["minutes"]
HALF_LIFE_GAMES = 6.0
ALPHA = 1.0 - 0.5 ** (1.0 / HALF_LIFE_GAMES)
SHRINK_GAMES = 2.0        # prior weight, in games, toward the league-average player
MIN_KNOWN_PLAYERS = 10    # per side, with at least one prior game
MIN_TRAINING_ROWS = 150
REG_C = 0.03              # L2 strength for the stat-weight regression
LINEUP_SIZE = 17


def _parse_ko(s: str) -> datetime:
    ko = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return ko if ko.tzinfo else ko.replace(tzinfo=timezone.utc)


def _load_games(conn) -> list[dict]:
    """Every match with stored stats, chronological, with per-team box scores."""
    cols = ", ".join(f"s.{f}" for f in FEATURES)
    rows = conn.execute(
        f"""SELECT m.id AS match_id, m.kickoff_utc, m.home_team_id, m.away_team_id,
                   m.home_score, m.away_score, m.completed,
                   s.team_id, s.player_id, {cols}
            FROM player_match_stats s JOIN matches m ON m.id = s.match_id"""
    ).fetchall()
    games: dict[int, dict] = {}
    for r in rows:
        g = games.get(r["match_id"])
        if g is None:
            g = games[r["match_id"]] = {
                "match_id": r["match_id"], "kickoff": _parse_ko(r["kickoff_utc"]),
                "home": r["home_team_id"], "away": r["away_team_id"],
                "home_won": (None if not r["completed"] or r["home_score"] == r["away_score"]
                             else int(r["home_score"] > r["away_score"])),
                "players": {r["home_team_id"]: [], r["away_team_id"]: []},
            }
        vec = [float(r[f] or 0) for f in FEATURES]
        g["players"].setdefault(r["team_id"], []).append((r["player_id"], vec))
    return sorted(games.values(), key=lambda g: g["kickoff"])


class _Form:
    """Running per-player EWMA state plus the league-average prior."""

    def __init__(self):
        self.ewma: dict[int, list[float]] = {}
        self.games: dict[int, int] = {}
        self.total = [0.0] * len(FEATURES)
        self.n = 0

    def prior(self) -> list[float] | None:
        return [t / self.n for t in self.total] if self.n else None

    def player(self, pid: int, prior: list[float]) -> tuple[list[float], bool]:
        e = self.ewma.get(pid)
        if e is None:
            return prior, False
        k = self.games[pid]
        return [(k * v + SHRINK_GAMES * p) / (k + SHRINK_GAMES)
                for v, p in zip(e, prior)], True

    def team(self, player_ids: list[int]) -> list[float] | None:
        prior = self.prior()
        if prior is None:
            return None
        vecs, known = [], 0
        for pid in player_ids:
            v, seen = self.player(pid, prior)
            vecs.append(v)
            known += seen
        if known < MIN_KNOWN_PLAYERS:
            return None
        return [sum(col) / len(vecs) for col in zip(*vecs)]

    def update(self, game: dict) -> None:
        for plist in game["players"].values():
            for pid, vec in plist:
                e = self.ewma.get(pid)
                self.ewma[pid] = vec if e is None else [
                    (1 - ALPHA) * a + ALPHA * b for a, b in zip(e, vec)]
                self.games[pid] = self.games.get(pid, 0) + 1
                self.total = [t + v for t, v in zip(self.total, vec)]
                self.n += 1


def _diff(form: _Form, home_ids: list[int], away_ids: list[int]) -> list[float] | None:
    h = form.team(home_ids)
    a = form.team(away_ids)
    if h is None or a is None:
        return None
    return [x - y for x, y in zip(h, a)]


class PlayerFormPredictor(Predictor):
    name = "player_form"

    def __init__(self, conn):
        super().__init__(conn)
        self.model: LogisticRegression | None = None
        self.scaler: StandardScaler | None = None
        self.form: _Form | None = None
        self._games_by_id: dict[int, dict] = {}
        self._fitted_as_of: datetime | None = None

    def fit(self, as_of: datetime) -> None:
        if self._fitted_as_of == as_of:
            return
        cutoff = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        games = _load_games(self.conn)
        self._games_by_id = {g["match_id"]: g for g in games}
        form = _Form()
        X, y = [], []
        for g in games:
            if g["kickoff"] >= cutoff:
                break
            if g["home_won"] is not None:
                feats = _diff(form,
                              [pid for pid, _ in g["players"].get(g["home"], [])],
                              [pid for pid, _ in g["players"].get(g["away"], [])])
                if feats is not None:
                    X.append(feats)
                    y.append(g["home_won"])
            form.update(g)
        self.form = form
        self._fitted_as_of = as_of
        if len(X) < MIN_TRAINING_ROWS:
            self.model = self.scaler = None
            return
        self.scaler = StandardScaler().fit(X)
        self.model = LogisticRegression(max_iter=1000, C=REG_C).fit(self.scaler.transform(X), y)

    def _lineup(self, match_id: int, team_id: int) -> list[int]:
        rows = self.conn.execute(
            """SELECT player_id, jersey_number FROM match_players
               WHERE match_id = ? AND team_id = ?""", (match_id, team_id),
        ).fetchall()
        named = [r["player_id"] for r in rows
                 if r["jersey_number"] is None or r["jersey_number"] <= LINEUP_SIZE]
        if len(named) >= 13:
            return named
        game = self._games_by_id.get(match_id)
        return [pid for pid, _ in game["players"].get(team_id, [])] if game else []

    def predict(self, match: Match, as_of: datetime) -> Prediction | None:
        return self.predict_lineups(match, as_of,
                                    self._lineup(match.id, match.home_team.id),
                                    self._lineup(match.id, match.away_team.id))

    def predict_lineups(self, match: Match, as_of: datetime,
                        home_ids: list[int], away_ids: list[int]) -> Prediction | None:
        """Predict with explicit lineups (used to compare announced vs actual sides)."""
        if self._fitted_as_of != as_of:
            self.fit(as_of)
        if self.model is None or self.scaler is None or self.form is None:
            return None
        feats = _diff(self.form, home_ids, away_ids)
        if feats is None:
            return None
        prob_home = float(self.model.predict_proba(self.scaler.transform([feats]))[0, 1])
        if prob_home >= 0.5:
            return Prediction(match.id, self.name, match.home_team.id, prob_home)
        return Prediction(match.id, self.name, match.away_team.id, 1 - prob_home)
