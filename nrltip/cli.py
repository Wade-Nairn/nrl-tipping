"""Command-line entry: `python -m nrltip <command>`."""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nrltip")
    sub = parser.add_subparsers(dest="cmd", required=True)

    seed_p = sub.add_parser("seed", help="Load season history from uselessnrlstats (2021..current)")
    seed_p.add_argument("--from", dest="from_year", type=int, default=2021)
    seed_p.add_argument("--to", dest="to_year", type=int, default=None,
                        help="Defaults to the current year")

    fetch_p = sub.add_parser("fetch", help="Refresh current season (scrapes nrl.com)")
    fetch_p.add_argument("--season", type=int, default=None,
                         help="Defaults to the current year")
    fetch_p.add_argument("--source", choices=["nrl", "sportsdb"], default="nrl",
                         help="Data source (default: nrl.com)")

    sub.add_parser("schedule", help="Long-running scheduler: weekly fetch Monday 01:00, player ratings nightly (Sydney)")

    backfill_p = sub.add_parser("backfill-odds", help="Backfill historical bookie odds from aussportsbetting.com")
    backfill_p.add_argument("--from", dest="min_season", type=int, default=2021)

    recompute_p = sub.add_parser("recompute", help="Precompute predictor picks for every completed round")
    recompute_p.add_argument("--season", type=int, default=None, help="Only this season; default = all")

    sub.add_parser("fetch-players", help="Refresh zerotackle player ratings")

    sub.add_parser("fetch-players-monthly",
                   help="Import zerotackle monthly rating blocks into player_rating_history "
                        "(idempotent; used for as-of Player Ratings backfills)")

    refill_p = sub.add_parser("refill",
        help="Repair: fill NULL picks in locked predictions after backfilling source "
             "data (odds/team lists/monthly ratings), then re-blend the affected "
             "rounds' recommendations. Never touches non-NULL or faithful rows.")
    refill_p.add_argument("--season", type=int, required=True)
    refill_p.add_argument("--recalc", action="store_true",
                          help="Also re-run every backfilled (is_backfilled=1) row with "
                               "current as-of data, not just NULL picks. Faithful rows "
                               "are still never touched.")

    tl_p = sub.add_parser("fetch-team-lists", help="Fetch team lists (default: upcoming round)")
    tl_p.add_argument("--season", type=int, default=None)
    tl_p.add_argument("--round", dest="round_num", type=int, default=None)

    ps_p = sub.add_parser("fetch-player-stats",
        help="Fetch per-player match stats from nrl.com match centres "
             "(default: every completed match that has none yet)")
    ps_p.add_argument("--season", type=int, default=None)
    ps_p.add_argument("--round", dest="round_num", type=int, default=None)
    ps_p.add_argument("--refetch", action="store_true",
                      help="Re-download matches that already have stats")
    ps_p.add_argument("--backfill-urls", action="store_true",
                      help="First fill missing match-centre URLs for --season from "
                           "the nrl.com draw (URL only; scores untouched)")

    cmp_p = sub.add_parser("compare-lineups",
        help="Compare announced team lists with who actually played, and what the "
             "difference does to Player Form / Player Ratings / Final Tip accuracy")
    cmp_p.add_argument("--seasons", type=str, required=True, help="e.g. 2023,2024,2025")

    sum_p = sub.add_parser("summarise",
        help="Generate post-game summaries (facts + write-up) for completed matches")
    sum_p.add_argument("--match", dest="match_id", type=int, default=None)
    sum_p.add_argument("--season", type=int, default=None)
    sum_p.add_argument("--round", dest="round_num", type=int, default=None)

    rec_p = sub.add_parser("reconstruct-recommendation",
        help="One-off: rebuild locked 'recommendation' rows for past rounds using a "
             "recommender trained on data through each round's kickoff. Leaves the "
             "canonical recommender_model untouched.")
    rec_p.add_argument("--season", type=int, required=True)
    rec_p.add_argument("--round", dest="round_num", type=int, default=None,
                       help="Single round; omit to reconstruct every completed round in the season")
    rec_p.add_argument("--include-faithful", action="store_true",
                       help="Also overwrite Final Tips made before kickoff (flagged backfilled). "
                            "Use after changing which predictors the Final Tip blends.")

    train_p = sub.add_parser("train-recommender", help="Train recommendation weights + run leave-one-season-out backtest")
    train_p.add_argument("--last-n", type=int, default=3,
                         help="Train on the last N completed seasons (default: 3)")
    train_p.add_argument("--seasons", type=str, default=None,
                         help="Comma-separated explicit seasons, e.g. 2024,2025,2026")

    args = parser.parse_args(argv)

    # Schema setup once per process — individual commands no longer each
    # re-run the CREATE script via scrape_log.
    from nrltip.db import connect, init_schema
    conn = connect()
    init_schema(conn)
    conn.close()

    if args.cmd == "seed":
        from datetime import datetime, timezone
        from nrltip.ingest.seed import seed
        to_year = args.to_year or datetime.now(timezone.utc).year
        summary = seed(range(args.from_year, to_year + 1))
        print(f"Seeded: {summary['teams']} teams, {summary['matches']} matches, "
              f"{summary['ladder_rows']} ladder rows")
        return 0

    if args.cmd == "fetch":
        from datetime import datetime, timezone
        season = args.season or datetime.now(timezone.utc).year
        if args.source == "sportsdb":
            from nrltip.ingest.fetch_results import fetch
            s = fetch(season)
        else:
            from nrltip.ingest.fetch_nrl import fetch
            s = fetch(season)
        print(f"Fetched {s['season']}: {s.get('inserted', 0)} inserted, "
              f"{s.get('updated', 0)} updated, {s.get('skipped', 0)} skipped"
              + (f", {s['odds_rows']} odds rows" if s.get('odds_rows') else ""))
        return 0

    if args.cmd == "schedule":
        from nrltip.scheduler import run_forever
        run_forever()
        return 0

    if args.cmd == "backfill-odds":
        from nrltip.ingest.backfill_odds import backfill
        s = backfill(args.min_season)
        print(f"Backfilled: {s['matched']} odds rows inserted "
              f"({s['missing_team']} skipped: unknown team, "
              f"{s['missing_match']} skipped: no matching fixture)")
        return 0

    if args.cmd == "fetch-players":
        from nrltip.ingest.fetch_player_ratings import fetch
        s = fetch()
        print(f"Player ratings: {s['inserted']} inserted, {s['updated']} updated, "
              f"{s['skipped']} skipped ({s['total_in_db']} total in DB)")
        return 0

    if args.cmd == "fetch-players-monthly":
        from nrltip.ingest.fetch_player_ratings import fetch_monthly
        s = fetch_monthly()
        print(f"Monthly ratings: {s['months']} "
              f"({s['players_added']} new players, {s['skipped']} skipped)")
        return 0

    if args.cmd == "refill":
        from nrltip.refill import recalc_season, refill_season
        if args.recalc:
            s = recalc_season(args.season)
            print(f"Recalculated: {s['changed'] or 'nothing changed'}")
        else:
            s = refill_season(args.season)
            print(f"Filled: {s['filled'] or 'nothing'}")
        for rb in s["reblended"]:
            print(f"  R{rb['round']}: re-blended {rb['rebuilt']} recommendations"
                  + (f" ({rb['error']})" if rb.get("error") else ""))
        return 0

    if args.cmd == "fetch-team-lists":
        from nrltip.ingest.fetch_team_lists import fetch
        s = fetch(args.season, args.round_num)
        print(f"Team lists: {s['matches_processed']} matches, "
              f"{s['players_inserted']} players inserted, "
              f"{s['missing_players']} unmatched")
        return 0

    if args.cmd == "fetch-player-stats":
        from nrltip.ingest.fetch_player_stats import backfill_urls, fetch
        if args.backfill_urls:
            if args.season is None:
                parser.error("--backfill-urls needs --season")
            u = backfill_urls(args.season)
            print(f"Match-centre URLs: {u['filled']} filled, {u['unmatched']} unmatched")
        s = fetch(args.season, args.round_num, refetch=args.refetch)
        print(f"Player stats: {s['matches_processed']} matches, {s['rows_written']} rows, "
              f"{s['failed']} failed, {s['new_players']} new players")
        return 0

    if args.cmd == "compare-lineups":
        from nrltip.lineup_compare import compare
        r = compare([int(x) for x in args.seasons.split(",")])
        print(f"Sides compared: {r['sides']}; changed after announcement: "
              f"{r['sides_changed']} ({r['sides_changed'] / max(r['sides'], 1):.0%}); "
              f"announced players who didn't play: {r['players_out']} "
              f"({r['outs_seen_in_latest_snapshot']} caught by our last pre-kickoff capture)")
        for name, (c, n) in r["accuracy"].items():
            print(f"  {name:28s} {c}/{n} = {c / max(n, 1):.1%}")
        for name, (right, n) in r["flips"].items():
            print(f"  {name}: pick changed in {n} games; actual lineup right in {right}")
        return 0

    if args.cmd == "summarise":
        from nrltip.db import connect
        from nrltip.summaries import generate
        if args.match_id is not None:
            ids = [args.match_id]
        elif args.season is not None and args.round_num is not None:
            conn = connect()
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM matches WHERE season=? AND round=? AND completed=1 "
                "ORDER BY kickoff_utc", (args.season, args.round_num))]
            conn.close()
        else:
            parser.error("give --match, or --season and --round")
        for mid in ids:
            try:
                print(f"  match {mid}: {generate(mid)}")
            except ValueError as e:
                print(f"  match {mid}: skipped ({e})")
        return 0

    if args.cmd == "recompute":
        from nrltip.recompute import recompute
        s = recompute(args.season)
        print(f"Wrote {s['predictions_written']} predictions")
        return 0

    if args.cmd == "reconstruct-recommendation":
        from nrltip.reconstruct import reconstruct_round, reconstruct_season
        if args.round_num is not None:
            s = reconstruct_round(args.season, args.round_num,
                                  include_faithful=args.include_faithful)
            print(s)
        else:
            results = reconstruct_season(args.season, include_faithful=args.include_faithful)
            total_rebuilt = sum(r["rebuilt"] for r in results)
            total_matches = sum(r["matches"] for r in results)
            print(f"Reconstructed {total_rebuilt}/{total_matches} matches across "
                  f"{len(results)} rounds in season {args.season}")
        return 0

    if args.cmd == "train-recommender":
        from nrltip.db import connect
        from nrltip import recommender
        conn = connect()
        explicit = [int(s) for s in args.seasons.split(",")] if args.seasons else None
        window = explicit if explicit else f"last {args.last_n} seasons"
        print(f"=== Leave-one-season-out backtest (training pool: {window}) ===")
        results = recommender.backtest(conn, last_n=None if explicit else args.last_n)
        print(f"\n{'season':>6}  {'accuracy':>9}  {'(correct/total)':>17}")
        print("-" * 40)
        for r in results:
            print(f"{r['season']:>6}  {r['accuracy']:>8.1%}  ({r['correct']:>4}/{r['total']:<4})")
        total_c = sum(r['correct'] for r in results)
        total_n = sum(r['total'] for r in results)
        print(f"{'ALL':>6}  {total_c/total_n:>8.1%}  ({total_c:>4}/{total_n:<4})")
        print()
        print(f"=== Training canonical model ({window}) ===")
        trained = recommender.train(conn, seasons=explicit, last_n=args.last_n, persist=True)
        print(f"  intercept: {trained['intercept']:+.3f}")
        print(f"  trained on {trained['n_training_matches']} matches "
              f"across seasons {trained['training_seasons']}")
        print(f"  weights:")
        for name, w in sorted(trained['weights'].items(), key=lambda x: -abs(x[1])):
            bar = '#' * max(1, int(abs(w) * 5))
            print(f"    {name:12s} {w:+.3f}  {bar}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
