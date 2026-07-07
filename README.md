# NRL Tipping

Local Flask app that runs six predictors against upcoming NRL matches.

## Quick start

### Docker (recommended)

```bash
docker compose up --build            # http://localhost:5001
```

First boot auto-seeds 2021–2025 history. The SQLite file is volume-mounted at
`./data/nrl.db` so it survives rebuilds. Macs default to port 5001 because
macOS holds port 5000 for AirPlay Receiver.

The scheduler runs cron jobs on Mon 01:00 (results + ratings + recompute),
Tue 21:00, and Sat 09:00 (team lists), all Sydney time. **It does not fire
those jobs on container startup** — deploys/restarts are code-only. For a
brand-new install you'll need to bootstrap the current season manually:

```bash
docker compose exec web python -m nrltip fetch         # pull 2026 fixtures + odds
docker compose exec web python -m nrltip recompute     # compute predictions
```

Or click the **Recompute** button on `/admin` after the page comes up.

### Local Python

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .
python -m nrltip seed                # one-shot: load 2021-2025 history
flask --app app run                  # http://localhost:5000
```

## Predictors

1. **Baseline** — higher ladder position, home tiebreaker
2. **Form** — weighted recent W/L (Phase 2)
3. **Elo** — Grant592 formulas (Phase 2)
4. **Pythagorean** — `PF^x / (PF^x + PA^x)` (Phase 2)
5. **LogReg** — sklearn on Elo/form/rest/H2H (Phase 3)
6. **Odds** — The Odds API implied probability (Phase 3)

## Data

Historical match data sourced from
[uselessnrlstats](https://github.com/uselessnrlstats/uselessnrlstats) (MIT).
Upcoming fixtures + odds fetched weekly in Phase 3.

## Admin page

`/admin` exposes the scrape-run log, manual trigger buttons for each scrape
kind, and a per-match "Scrape this match" control for refreshing a finished
game's score on demand. It's gated by HTTP Basic Auth — any username, password
read from `ADMIN_PASSWORD`. Flash messages need a stable `SECRET_KEY` to
survive restarts; without it the app falls back to a per-process random key
and warns at boot.

Set both via `.env` locally and `fly secrets set ADMIN_PASSWORD=… SECRET_KEY=…`
in production.

Every scheduled and manual scrape is recorded in the `scrape_runs` table
(kind, trigger, params, status, duration, summary or traceback). Manual
triggers run in a background daemon thread per gunicorn worker; per-worker
in-process locks prevent the same kind firing twice concurrently from the
same worker. With `--workers > 1` two workers may briefly double-fire — the
ingest writes are idempotent so this is acceptable for a personal admin tool.

Rows left in `status='running'` for more than 6 hours (e.g. from a crashed
process) are flipped to `orphaned` automatically at app startup.
