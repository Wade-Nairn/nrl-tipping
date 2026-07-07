"""One-off: grid-search Pythag exponent on 2021-2024 history.

Run with:  python scripts/backtest_pythag_exponent.py
"""
from __future__ import annotations

from datetime import datetime

from nrltip.db import connect
from nrltip.predictors.pythag_adj import _rolling_pf_pa, _xwr, HOME_BOOST


def score(conn, exponent: float, window: int = 8) -> tuple[int, int]:
    rows = conn.execute(
        """SELECT season, kickoff_utc, home_team_id, away_team_id, home_score, away_score
           FROM matches
           WHERE completed = 1 AND season BETWEEN 2021 AND 2024
             AND home_score != away_score
           ORDER BY kickoff_utc"""
    ).fetchall()

    correct = total = 0
    for r in rows:
        as_of = datetime.fromisoformat(r["kickoff_utc"])
        h = _rolling_pf_pa(conn, r["home_team_id"], r["season"], as_of, window)
        a = _rolling_pf_pa(conn, r["away_team_id"], r["season"], as_of, window)
        if h is None:
            h = _rolling_pf_pa(conn, r["home_team_id"], r["season"] - 1, as_of, window)
        if a is None:
            a = _rolling_pf_pa(conn, r["away_team_id"], r["season"] - 1, as_of, window)
        if h is None or a is None:
            continue

        h_xwr = _xwr(*h, exponent) + HOME_BOOST
        a_xwr = _xwr(*a, exponent)
        pred_home = h_xwr >= a_xwr
        actual_home = r["home_score"] > r["away_score"]
        total += 1
        if pred_home == actual_home:
            correct += 1
    return correct, total


def main() -> None:
    conn = connect()
    print(f"{'exponent':>10s}  {'accuracy':>9s}  ({'correct':>7s} / {'total':>5s})")
    print("-" * 44)
    best_x, best_pct = None, 0.0
    for x in [1.5, 1.8, 2.0, 2.2, 2.37, 2.5, 2.7, 3.0]:
        c, t = score(conn, x)
        pct = c / t if t else 0
        marker = " <-- best" if pct > best_pct else ""
        if pct > best_pct:
            best_x, best_pct = x, pct
        print(f"{x:>10.2f}  {pct:>8.1%}  ({c:>7d} / {t:>5d}){marker}")
    print()
    print(f"Best exponent: {best_x}  ({best_pct:.1%})")


if __name__ == "__main__":
    main()
