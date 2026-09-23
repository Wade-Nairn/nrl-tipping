"""Compare announced team lists with the sides that actually played.

For each completed match with team lists captured before kickoff
(team_list_snapshots — collected from September 2026 by the Tue/Sat and
pre-kickoff jobs) and player stats (who took the field):

- **Changes:** how many of each side's announced 1–17 didn't play, and how
  many of those our last pre-kickoff capture already had.
- **Prediction impact:** Player Form and Player Ratings scored twice — once on
  the announced 17, once on the 17 that played — and the Final Tip blend
  re-run with each Player Form value. The accuracy gap is roughly what
  capturing late changes is worth.

Read-only; nothing is written.
"""
from __future__ import annotations

import sys
from collections import defaultdict

from nrltip import recommender
from nrltip.db import connect
from nrltip.predictors.elo_news import lineup_prob_home
from nrltip.predictors.player_form import PlayerFormPredictor
from nrltip.recompute import _load_round_matches

LINEUP_SIZE = 17


def _snapshot_lineups(conn, match_id: int) -> tuple[dict, dict] | None:
    """(announced, latest) as {team_id: [player_id]} from pre-kickoff snapshots."""
    stamps = [r[0] for r in conn.execute(
        """SELECT DISTINCT s.captured_at FROM team_list_snapshots s
           JOIN matches m ON m.id = s.match_id
           WHERE s.match_id = ? AND datetime(s.captured_at) < datetime(m.kickoff_utc)
           ORDER BY s.captured_at""", (match_id,))]
    if not stamps:
        return None

    def at(ts: str) -> dict:
        out: dict[int, list[int]] = defaultdict(list)
        for r in conn.execute(
                """SELECT team_id, player_id, jersey_number FROM team_list_snapshots
                   WHERE match_id = ? AND captured_at = ? ORDER BY jersey_number""",
                (match_id, ts)):
            if r["jersey_number"] is not None and r["jersey_number"] <= LINEUP_SIZE:
                out[r["team_id"]].append(r["player_id"])
        return out
    return at(stamps[0]), at(stamps[-1])


def _played(conn, match_id: int) -> dict:
    out: dict[int, list[int]] = defaultdict(list)
    for r in conn.execute("SELECT team_id, player_id FROM player_match_stats WHERE match_id = ?",
                          (match_id,)):
        out[r["team_id"]].append(r["player_id"])
    return out


def compare(seasons: list[int], db_path=None) -> dict:
    conn = connect(db_path)
    model = recommender.load_model(conn)
    acc = defaultdict(lambda: [0, 0])      # label -> [correct, total]
    flips = defaultdict(lambda: [0, 0])    # label -> [actual-lineup right, flips]
    sides = changed_sides = outs = seen_late = 0
    for season in seasons:
        rounds = [r[0] for r in conn.execute(
            "SELECT DISTINCT round FROM matches WHERE season = ? AND completed = 1 ORDER BY round",
            (season,))]
        for rn in rounds:
            matches = _load_round_matches(conn, season, rn)
            start = min(m.kickoff_utc for m in matches)
            pf = PlayerFormPredictor(conn)
            for m in matches:
                if not m.completed or m.home_score == m.away_score:
                    continue
                snaps = _snapshot_lineups(conn, m.id)
                played = _played(conn, m.id)
                if snaps is None or not played:
                    continue
                announced, latest = snaps
                h, a = m.home_team.id, m.away_team.id
                if len(announced[h]) < 13 or len(announced[a]) < 13:
                    continue
                for t in (h, a):
                    out = set(announced[t]) - set(played[t])
                    sides += 1
                    changed_sides += bool(out)
                    outs += len(out)
                    seen_late += len(out - set(latest[t]))  # our last capture already had it
                home_won = m.home_score > m.away_score

                stored = {r["predictor_name"]: (r["picked_team_id"], r["probability"])
                          for r in conn.execute(
                              "SELECT predictor_name, picked_team_id, probability "
                              "FROM predictions WHERE match_id = ?", (m.id,))}

                def p_home_of(name):
                    pick, prob = stored.get(name, (None, None))
                    if pick is None or prob is None:
                        return None
                    return prob if pick == h else 1 - prob

                results = {}
                for label, lineup in (("announced", announced), ("actual", played)):
                    pred = pf.predict_lineups(m, start, lineup[h], lineup[a])
                    pf_home = None if pred is None else (
                        pred.probability if pred.picked_team_id == h else 1 - pred.probability)
                    results[("Player Form", label)] = pf_home
                    results[("Player Ratings", label)] = lineup_prob_home(
                        conn, lineup[h], lineup[a], m.kickoff_utc)
                    if model and pf_home is not None:
                        inputs = {n: v for n in ("odds", "elo")
                                  if (v := p_home_of(n)) is not None}
                        inputs["player_form"] = pf_home
                        results[("Final Tip", label)] = recommender.predict_p_home(model, inputs)
                for name in ("Player Form", "Player Ratings", "Final Tip"):
                    ann, act = results.get((name, "announced")), results.get((name, "actual"))
                    if ann is None or act is None:
                        continue
                    for label, p in (("announced", ann), ("actual", act)):
                        acc[(name, label)][0] += (p >= 0.5) == home_won
                        acc[(name, label)][1] += 1
                    if (ann >= 0.5) != (act >= 0.5):
                        flips[name][0] += (act >= 0.5) == home_won
                        flips[name][1] += 1
        print(f"  compared season {season}", file=sys.stderr)
    conn.close()
    return {
        "sides": sides, "sides_changed": changed_sides, "players_out": outs,
        "outs_seen_in_latest_snapshot": seen_late,
        "accuracy": {f"{k[0]} ({k[1]})": tuple(v) for k, v in sorted(acc.items())},
        "flips": {k: tuple(v) for k, v in flips.items()},
    }
