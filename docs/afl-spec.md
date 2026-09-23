# AFL Tipping — Specification

Status: draft for review · Written 2026-09-23 · Target: live for Opening Round 2027 (early March)

## 1. Goal

Deliver AFL tips on the existing Tipping Club site, built the same way as the
NRL product: several independent predictors, picks frozen at kickoff, and a
Final Tip that blends the useful ones. It's built and tested as a separate
project, and its content is served through the existing site.

### Success criteria

The AFL is far more predictable than the current NRL. The NRL goal of
"67–68%" is **below** what AFL bookies usually achieve, so it's the wrong
benchmark. AFL targets are relative to the market and the public models:

| Metric (walk-forward backtest, 2023–2026, then live 2027) | Target |
|---|---|
| Final Tip accuracy vs bookies' favourite ("Punters" on Squiggle) | ≥ Punters over the 4-season total |
| Final Tip accuracy vs median Squiggle model | ≥ median in at least 3 of 4 seasons |
| Log-loss / Brier | ≤ Punters' implied probabilities |
| Calibration | Banker (70%+) tier hits ≥ 70% |

### Benchmarks (pulled live from the Squiggle API on 2026-09-23)

| Season | Games | Home win | Bookies' favourite | Median public model (of 26–30) | Best public model |
|---|---|---|---|---|---|
| 2022 | 207 | 59.9% | 71.4% | 72.3% | 76.2% |
| 2023 | 216 | 57.4% | 68.7% | 68.7% | 72.0% |
| 2024 | 216 | 56.9% | 62.4% | 64.2% | 71.8% |
| 2025 | 216 | 55.6% | 73.5% | 71.4% | 75.3% |
| 2026 | 217 | 58.5% | 73.8% | 71.4% | 74.3% |

The "best" column is a different model each year, so it's partly luck. The
bookies and the median are the stable reference points.

## 2. Architecture

### 2.1 Separate project, served through the existing site

- **New repo `afl-tipping`**, containing the Python package `afltip`. It holds
  ingest, predictors, backtests, the scheduler, the CLI **and a Flask
  blueprint** (`afltip.web`) with the AFL pages.
- **The site (`nrl-tipping`) installs `afltip` as a pinned dependency** and
  mounts the blueprint at `/afl`. It's one deployment, one domain and one Fly
  machine, but the codebases and test suites stay separate.
- **Separate database:** `/app/data/afl.db` on the same Fly volume. NRL's
  `nrl.db` is untouched.
- **Separate scheduler:** `python -m afltip schedule` runs as a second
  supervised loop next to the NRL scheduler.
- **Standalone dev:** `afltip` ships a minimal app factory
  (`afltip.web.dev_app`) and a stub base template. The AFL project can be
  developed and run with no dependency on the NRL site. When mounted in the
  site, its templates extend the site's real `base.html`.

Why this option:
- One domain and a shared look with no network hop between apps.
- AFL work can't break NRL: separate repo, tests and database. The site only
  changes when the pinned version is bumped.
- A later move to a separate Fly app is possible without rewriting anything
  (see 2.3).

### 2.2 Code reuse from NRL

**Copy, don't share, for v1.** Copy these modules from `nrl-tipping` and adapt
them:
- `db` (schema pattern), `scrape_log`, `recompute` (freeze logic),
  `recommender`, `refill`/`reconstruct`, `prekickoff`;
- `predictors/base`, `elo`, `form`, `pythag`, `odds`, `player_form`;
- `ingest/player_ids`.

A shared `tipcore` package would be neater. But refactoring NRL mid-flight to
extract it puts a working product at risk. Revisit after the 2027 season
starts, once both codebases have settled.

### 2.3 Alternative considered: separate Fly app + reverse proxy

AFL could run as its own Fly app (`afl-tipping-club`) with the site proxying
`/afl/*` to `afl-tipping-club.internal:5000`. That buys fully independent
deploys, but costs a second machine, proxy code, duplicated CSS/branding and
more moving parts. Only worth it if AFL traffic or memory outgrows the shared
machine.

### 2.4 Site changes (in `nrl-tipping`)

1. **Branding (decided)**
   - The site becomes **Tipping Club**. The brand bar has an **NRL | AFL**
     switcher, and the page title, footer and About text drop "NRL".
2. **URLs (decided)**
   - NRL moves to **`/nrl`**. AFL is at **`/afl`**.
   - **`/` stays the landing page:** it redirects (302) to `/nrl`, keeping
     the query string, so old links like `/?season=2025` still work.
   - The NRL blueprint is registered with `url_prefix="/nrl"`. Admin moves
     to `/nrl/admin` and `/afl/admin`, and `/admin` redirects to
     `/nrl/admin`.
   - Update hard-coded `href="/"` links, and move the Fly health check to
     `/nrl/`.
3. **Blueprint mount:** `app/__init__.py` does
   `from afltip.web import bp as afl_bp; app.register_blueprint(afl_bp, url_prefix="/afl")`,
   guarded so the site still boots if `afltip` isn't installed.
4. **Templates**
   - AFL templates extend `base.html` and reuse the NRL CSS components: the
     scoreboard, match cards, pills and tier badges.
   - AFL team logos live in `afltip/web/static/logos/`.
   - Shared macros (`match_card`, `round_tab`) move into
     `app/templates/_macros.html` so both sports use them.
5. **Admin:** `/afl/admin` reuses the site's `require_admin`. AFL triggers and
   the scrape log read `afl.db`.
6. **Deploy**
   - `pyproject.toml` adds `afltip @ git+https://…/afl-tipping@vX.Y.Z`.
   - `Dockerfile` installs it. `docker-compose.yml` adds an `afl-scheduler`
     service.
   - `fly.toml` adds a second supervised loop:
     `(while true; do python -m afltip schedule; …; done) &`.
   - VM memory goes to **1 GB**: two schedulers plus sklearn fits won't fit
     reliably in 512 MB.

## 3. Data sources (checked live 2026-09-23)

| Need | Source | Status | Notes |
|---|---|---|---|
| Fixtures, results, venues, rounds (incl. Opening Round = round 0) | **Squiggle API** `api.squiggle.com.au/?q=games;year=Y` | ✅ 216/season, clean JSON | Includes goals/behinds, venue, tz, `is_final`. Squiggle asks for a descriptive User-Agent with contact details: `TippingClub/1.0 (+<site URL>; <contact email>)`, with values from env (`SQUIGGLE_CONTACT`). Cache aggressively; don't poll. |
| Ladder | Squiggle `q=standings` | ✅ | Or derive from results, as NRL does. |
| Public model tips (benchmark + Squiggle Consensus input) | Squiggle `q=tips;year=Y` | ✅ 41 sources incl. "Punters" and "Aggregate" | All sources stored for benchmarking; "Aggregate" feeds the Squiggle Consensus predictor (§5). |
| Official fixture/IDs | AFL API `aflapi.afl.com.au/afl/v2/matches?competitionId=1&compSeasonId=N` | ✅ no token | compSeason ids: 2026=85, 2025=73, 2024=62, 2023=52. Gives Champion Data `providerId` for joining. |
| Official lineups/match centre | AFL API `api.afl.com.au/cfs/afl/...` | ⚠️ needs a token (`WMCTok`); the plain POST was refused | Verify during M3; fall back to Footywire. |
| Historical results + per-player game stats | **AFL Tables** `afltables.com/afl/seas/Y.html` → `stats/games/Y/<id>.html` | ✅ | Per player per game: kicks, marks, handballs, disposals, goals, behinds, hitouts, tackles, rebound 50s, inside 50s, clearances, clangers, frees for/against, contested and uncontested possessions, contested marks, marks inside 50, one-percenters, bounces, goal assists, % time on ground. Back to 1897; we need ~2012+. Scrape politely (1 req/s, cache pages). |
| Team selections (ins/outs, emergencies) | **Footywire** `footywire.com/afl/footy/afl_team_selections` | ✅ page loads | Current round only, so history must be captured going forward. Parse selections plus emergencies. |
| Fantasy / SuperCoach scores per game | Footywire match stats pages | ✅ site loads; ⚠️ confirm the per-game fantasy/SC fields during M3 | Useful composite features for Player Form. |
| Closing odds history | **aussportsbetting** `historical_data/afl.xlsx` | ✅ 866 KB xlsx | Same source and parser pattern as NRL `backfill_odds`. |
| Live odds (pre-bounce) | AFL API match payload, or an odds API | ⚠️ verify | NRL gets live odds from nrl.com; the AFL equivalent needs confirming. Otherwise use an odds API, since `ODDS_API_KEY` is already in `.env`. |

**Not used:** the Wayback Machine or other archives (per Wade), and paid Champion Data feeds.

## 4. Data model (`afl.db`)

Same conventions as NRL: UTC ISO kickoffs, append-only history tables, and
predictions frozen at kickoff.

| Table | Purpose / key columns |
|---|---|
| `teams` | 18 clubs: `id`, `name`, `nickname`, `squiggle_id`, `afl_id`, `home_state`, `base_lat`, `base_lon` |
| `venues` | `id`, `name`, aliases, `city`, `state`, `lat`, `lon`. Needed for ground advantage; Squiggle venue names are the canonical key. |
| `matches` | `id`, `squiggle_id` UNIQUE, `afl_provider_id`, `season`, `round` (0 = Opening Round), `is_final`, `kickoff_utc`, `venue_id`, home/away team, `home_goals`, `home_behinds`, `home_score` (and away), `completed` |
| `ladder` | Per season/round, derived |
| `odds_snapshots` | As NRL: `match_id`, `bookmaker`, decimals, `fetched_at` |
| `predictions` | **Identical semantics to NRL**: `UNIQUE(match_id, predictor_name)`, `predicted_at`, `locked_at`, `is_backfilled`, `model_trained_at`, plus `predicted_margin REAL` (AFL models predict margins) |
| `players` | `id`, `afl_tables_id`, `afl_provider_id` UNIQUE, `name`, `name_key`, `team_id`, `position` |
| `player_match_stats` | `(match_id, player_id)` PK, `team_id`, `pct_tog`, and the AFL Tables stat set above, `fantasy_points`, `supercoach_points` |
| `match_players` | Latest selected side: `jersey`, `position`, `is_emergency`, `is_sub` |
| `team_list_snapshots` | Append-only, as NRL, with `is_emergency`. The announced vs final comparison comes from here. |
| `squiggle_tips` | `(match_id, source)`: `tip_team_id`, `confidence`, `margin`. Benchmark only. |
| `recommender_model`, `scrape_runs`, `backtest_results` | As NRL |

## 5. Predictors

Every predictor gets a no-lookahead rule, and a unit test that proves it:
a prediction made as of kickoff must not change when data from that match or
later is added. This was the NRL "Team News" lesson.

| Name (display) | What it does | AFL-specific notes |
|---|---|---|
| `ladder` (Ladder) | Higher ladder position wins | Baseline only |
| `form` (Recent Form) | Weighted W/L over last N | Tune N |
| `pythag` (Scoring) | Pythagorean expected win % | Refit the exponent on AFL scores (NRL's value won't carry over) |
| `elo_margin` (Power Rating) | **Margin-based Elo** | Predicts a margin (update ∝ margin error, capped). Win probability = normal CDF of margin/σ, with σ fitted (~35–40 pts, to verify). Season-start regression to mean fitted. **Ground advantage replaces a flat home bonus:** interstate travel for the away side, plus a venue-familiarity term (share of each team's last ~20 games at the venue). This matters because several Melbourne clubs share the MCG and Marvel. |
| `odds` (Bookies) | De-vigged favourite, latest snapshot before kickoff | As NRL |
| `player_form` (Player Form) | EWMA of each selected player's per-game stats over the named 22/23, walk-forward logistic fit | Features: disposals, contested possessions, clearances, inside 50s, marks, tackles, hitouts (ruck), goals, score involvements if available, clangers, % time on ground, fantasy/SC points. Rucks are few and high-impact, so test a ruck-specific term. |
| `squiggle` (Squiggle Consensus) | Squiggle's "Aggregate" tip and confidence for the match | **Decided: trial as a Final Tip input.** Only tips stored before kickoff count. Live: captured by the pre-bounce job. History: Squiggle's archived tips, which models submit pre-game; spot-check their `updated` timestamps against kickoff before trusting the backfill. Shown on the dashboard as its own tile. |
| `recommendation` (Final Tip) | Walk-forward blend (logistic on p_home), calibrated | **Predictor set chosen by the backtest.** Candidates: Bookies + Player Form + Power Rating (the NRL winner), with and without Squiggle Consensus. Squiggle stays in only if it beats the version without it on the 2024–26 holdout. Only add predictors that survive the walk-forward test. |

### Deliberately deferred
- Weather/wet-track and roof adjustments (Marvel has a roof).
- Rest/travel as separate features. They're folded into `elo_margin` ground advantage first; test separately only if the backtest shows residual signal.

## 6. Backtesting (built before any predictor ships)

- **Harness:** walk-forward. Before each round, fit on matches kicked off
  before round start (window: last 3 seasons, tunable), then predict the round.
  This is the NRL `/tmp/ft_sweep.py` approach, promoted to a proper module
  (`afltip.backtest`) with a CLI: `python -m afltip backtest --seasons 2023-2026`.
- **Metrics:** accuracy, log-loss, Brier, and tier hit rates. Each is reported
  against Punters and against the median Squiggle model for the same games.
  Once Squiggle Consensus is an input, "beating the median model" is partly
  circular, so the headline comparison becomes Punters and the top 5 Squiggle
  models.
- **Read-only by default:** the harness writes nothing unless `--save` is
  given.
- **Tuning discipline:** tune on 2019–2023 and hold out 2024–2026. Report how
  many variants were tried. A lead of fewer than ~12 games over 3 seasons is
  treated as noise.
- **History to load:** 2012–2026 results and player stats, so there are
  enough seasons to tune on. Odds from 2013+ (aussportsbetting coverage, to
  verify).

## 7. Decisions

| # | Question | Decision (2026-09-23) |
|---|---|---|
| 1 | Use Squiggle's public tips in the Final Tip? | **Yes, as an input.** Kept only if the backtest shows it helps (§5). |
| 2 | URL structure | **NRL moves to `/nrl`, AFL at `/afl`; `/` redirects to `/nrl`** so it stays the landing page. |
| 3 | Brand | **Tipping Club**, with an NRL / AFL switcher. |
| 4 | Squiggle contact | **Open:** a website URL and an email address for the User-Agent header. |
| 5 | Can AFL tips change until each game starts? | **Yes.** The pre-bounce job (final teams + odds + Squiggle tips ~50 min before) is worth building. |

## 8. Milestones

| # | Milestone | Deliverable / acceptance | Target |
|---|---|---|---|
| M0 | Project skeleton | `afl-tipping` repo, `afltip` package, schema, CI tests, standalone dev app | mid-Oct 2026 |
| M1 | History ingest | Squiggle fixtures/results 2012–2026, AFL Tables player stats, aussportsbetting odds, venues table with coordinates; row-count checks per season | late Oct |
| M2 | Backtest harness + core predictors | ladder, form, pythag, elo_margin, odds; walk-forward report vs Punters/median | mid-Nov |
| M3 | Player Form | Footywire/AFL API player IDs resolved; player_form in the backtest; lineup source verified | early Dec |
| M4 | Final Tip | Predictor set and window chosen on 2019–23, reported on the 2024–26 holdout; freeze + reconstruct tooling | mid-Dec |
| M5 | Site integration | Rebrand to Tipping Club; NRL moved to `/nrl` with redirects from `/` and `/admin`; AFL blueprint at `/afl`; shared macros, sport switcher, admin, docker-compose + fly.toml changes, 1 GB VM | Jan 2027 |
| M6 | Live ops | Scheduler: results Mon, selections Thu evening, nightly odds, pre-bounce job (−50 min) capturing final teams, odds and Squiggle tips; freshness warnings in admin | Feb 2027 |
| M7 | Dry run | Tips for 2027 pre-season games (not scored) to shake out ingest | late Feb |
| — | **Go live** | Opening Round 2027 | early Mar 2027 |

## 9. Risks

| Risk | Mitigation |
|---|---|
| Scraper breakage (AFL Tables, Footywire layout changes) | Parser sanity checks as in NRL (skip rows, don't store wrong columns); admin freshness warnings; fixtures and results come from Squiggle's stable JSON |
| Terms of use / rate limits | Polite rates, caching, descriptive User-Agent; no archive scraping; no paid-data redistribution |
| AFL lineup source (API token) | Footywire fallback; history only collected going forward, as with NRL |
| Memory on the shared machine | 1 GB VM; the AFL scheduler fits once per round, not per request |
| Overfitting during tuning | Held-out 2024–26; variant count reported; NRL lesson that small blends win |
| Look-ahead in backfills | As-of cutoffs everywhere, `is_backfilled` flags, no-lookahead tests per predictor |
