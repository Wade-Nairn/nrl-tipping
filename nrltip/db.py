"""SQLite schema and connection helper. Single source of truth for tables."""
from __future__ import annotations

import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "nrl.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    short_name TEXT,
    abbr TEXT
);

CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY,
    external_id INTEGER UNIQUE,
    season INTEGER NOT NULL,
    round INTEGER NOT NULL,
    kickoff_utc TEXT NOT NULL,
    venue TEXT,
    home_team_id INTEGER NOT NULL REFERENCES teams(id),
    away_team_id INTEGER NOT NULL REFERENCES teams(id),
    home_score INTEGER,
    away_score INTEGER,
    completed INTEGER NOT NULL DEFAULT 0,
    is_golden_point INTEGER NOT NULL DEFAULT 0,
    match_centre_url TEXT
);
-- columns added later need ALTER TABLE since CREATE IF NOT EXISTS won't add them

CREATE INDEX IF NOT EXISTS idx_matches_season_round ON matches(season, round);
CREATE INDEX IF NOT EXISTS idx_matches_kickoff ON matches(kickoff_utc);

CREATE TABLE IF NOT EXISTS ladder (
    season INTEGER NOT NULL,
    round INTEGER NOT NULL,
    team_id INTEGER NOT NULL REFERENCES teams(id),
    position INTEGER NOT NULL,
    points INTEGER NOT NULL,
    played INTEGER NOT NULL,
    wins INTEGER NOT NULL,
    losses INTEGER NOT NULL,
    draws INTEGER NOT NULL,
    score_for INTEGER NOT NULL,
    score_against INTEGER NOT NULL,
    PRIMARY KEY (season, round, team_id)
);

CREATE TABLE IF NOT EXISTS predictions (
    id INTEGER PRIMARY KEY,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    predictor_name TEXT NOT NULL,
    picked_team_id INTEGER REFERENCES teams(id),
    probability REAL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    predicted_at TEXT,                        -- when the values were computed
    locked_at TEXT,                           -- non-NULL = frozen, never overwrite
    is_backfilled INTEGER NOT NULL DEFAULT 0, -- 1 = written after kickoff (reconstructed)
    model_trained_at TEXT,                    -- recommender model provenance
    UNIQUE (match_id, predictor_name)
);

CREATE TABLE IF NOT EXISTS odds_snapshots (
    id INTEGER PRIMARY KEY,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    bookmaker TEXT NOT NULL,
    home_decimal REAL,
    away_decimal REAL,
    draw_decimal REAL,
    fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS player_rating_history (
    id INTEGER PRIMARY KEY,
    player_id INTEGER NOT NULL REFERENCES players(id),
    rating REAL,
    percentile REAL,
    fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_player_rating_history
    ON player_rating_history(player_id, fetched_at);

CREATE TABLE IF NOT EXISTS elo_history (
    id INTEGER PRIMARY KEY,
    team_id INTEGER NOT NULL REFERENCES teams(id),
    match_id INTEGER NOT NULL REFERENCES matches(id),
    rating_before REAL NOT NULL,
    rating_after REAL NOT NULL,
    season INTEGER NOT NULL,
    round INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS backtest_results (
    predictor_name TEXT NOT NULL,
    season INTEGER NOT NULL,
    picks INTEGER NOT NULL,
    correct INTEGER NOT NULL,
    accuracy REAL NOT NULL,
    log_loss REAL,
    brier REAL,
    PRIMARY KEY (predictor_name, season)
);

CREATE TABLE IF NOT EXISTS recommender_model (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    trained_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    intercept REAL NOT NULL,
    weights_json TEXT NOT NULL,
    predictor_order_json TEXT NOT NULL,
    training_seasons_json TEXT NOT NULL,
    n_training_matches INTEGER NOT NULL,
    calibration_json TEXT              -- Platt {a, b} mapping stated -> true confidence
);

CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY,
    nrl_player_id INTEGER UNIQUE,
    name TEXT NOT NULL,
    name_key TEXT UNIQUE NOT NULL,    -- lowercase first+last for matching
    team_id INTEGER REFERENCES teams(id),
    position TEXT,
    rating REAL,
    percentile REAL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_players_team ON players(team_id);

CREATE TABLE IF NOT EXISTS match_players (
    match_id INTEGER NOT NULL REFERENCES matches(id),
    team_id INTEGER NOT NULL REFERENCES teams(id),
    player_id INTEGER NOT NULL REFERENCES players(id),
    jersey_number INTEGER,
    position TEXT,
    is_on_field INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (match_id, player_id)
);
CREATE INDEX IF NOT EXISTS idx_match_players_match ON match_players(match_id);

-- Append-only history of every team list scraped for a match (match_players
-- only holds the latest). Stage — announced vs pre-kickoff — is derived from
-- captured_at relative to kickoff.
CREATE TABLE IF NOT EXISTS team_list_snapshots (
    match_id INTEGER NOT NULL REFERENCES matches(id),
    team_id INTEGER NOT NULL REFERENCES teams(id),
    player_id INTEGER NOT NULL REFERENCES players(id),
    jersey_number INTEGER,
    position TEXT,
    captured_at TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (match_id, player_id, captured_at)
);
CREATE INDEX IF NOT EXISTS idx_team_list_snapshots_match
    ON team_list_snapshots(match_id, captured_at);

-- Per-player box score from the nrl.com match centre (completed matches only).
-- Feeds the Player Form predictor; only players who took the field are stored.
CREATE TABLE IF NOT EXISTS player_match_stats (
    match_id INTEGER NOT NULL REFERENCES matches(id),
    team_id INTEGER NOT NULL REFERENCES teams(id),
    player_id INTEGER NOT NULL REFERENCES players(id),
    minutes INTEGER,
    run_metres INTEGER,
    post_contact_metres INTEGER,
    line_breaks INTEGER,
    line_break_assists INTEGER,
    tackle_breaks INTEGER,
    tries INTEGER,
    try_assists INTEGER,
    offloads INTEGER,
    tackles INTEGER,
    missed_tackles INTEGER,
    errors INTEGER,
    penalties INTEGER,
    kick_metres INTEGER,
    kicks_defused INTEGER,
    intercepts INTEGER,
    fantasy_points INTEGER,
    PRIMARY KEY (match_id, player_id)
);
CREATE INDEX IF NOT EXISTS idx_player_match_stats_player ON player_match_stats(player_id);

-- Post-game summaries (see nrltip.summaries): the facts every number on the
-- page comes from, plus the generated write-up. Regenerated when data changes.
CREATE TABLE IF NOT EXISTS match_summaries (
    match_id INTEGER PRIMARY KEY REFERENCES matches(id),
    facts_json TEXT NOT NULL,
    text_json TEXT NOT NULL,
    version INTEGER NOT NULL,
    generated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scrape_runs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    trigger TEXT NOT NULL,
    params_json TEXT,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    duration_ms INTEGER,
    summary_json TEXT,
    error_text TEXT
);
CREATE INDEX IF NOT EXISTS idx_scrape_runs_started ON scrape_runs(started_at DESC);
"""


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL lets the dashboard read while the scheduler/admin jobs write; the
    # busy timeout covers the remaining writer-vs-writer contention.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # Lightweight idempotent column adds for live databases that pre-date the column.
    existing = {row[1] for row in conn.execute("PRAGMA table_info(matches)")}
    if "match_centre_url" not in existing:
        conn.execute("ALTER TABLE matches ADD COLUMN match_centre_url TEXT")

    model_cols = {row[1] for row in conn.execute("PRAGMA table_info(recommender_model)")}
    if "calibration_json" not in model_cols:
        conn.execute("ALTER TABLE recommender_model ADD COLUMN calibration_json TEXT")

    pred_cols = {row[1] for row in conn.execute("PRAGMA table_info(predictions)")}
    if "locked_at" not in pred_cols:
        conn.execute("ALTER TABLE predictions ADD COLUMN predicted_at TEXT")
        conn.execute("ALTER TABLE predictions ADD COLUMN locked_at TEXT")
        conn.execute("ALTER TABLE predictions ADD COLUMN is_backfilled INTEGER NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE predictions ADD COLUMN model_trained_at TEXT")
        # Existing rows on completed matches are of unknown provenance — some
        # were written pre-kickoff, some rebuilt later. Freeze them as-is and
        # flag them so faithful vs reconstructed history stays distinguishable.
        conn.execute(
            """UPDATE predictions SET locked_at = created_at, is_backfilled = 1
               WHERE match_id IN (SELECT id FROM matches WHERE completed = 1)""")

    # Monthly zerotackle blocks were once stamped at the 1st of their month,
    # which let a match see votes cast after it kicked off. Move them to the
    # month's last second (see fetch_player_ratings.fetch_monthly). Idempotent:
    # rewritten rows no longer match the pattern.
    conn.execute(
        """UPDATE player_rating_history
           SET fetched_at = datetime(fetched_at, '+1 month', '-1 second')
           WHERE fetched_at LIKE '____-__-01 00:00:00'""")

    # Backfilled historical odds are closing odds, but earlier backfills stamped
    # them with the wall-clock time of the backfill run — anchor them just
    # before kickoff so the OddsPredictor's as-of filter treats them as the
    # pre-match snapshot they represent. Idempotent (recomputed from kickoff).
    conn.execute(
        """UPDATE odds_snapshots
           SET fetched_at = strftime('%Y-%m-%d %H:%M:%S',
               datetime((SELECT kickoff_utc FROM matches WHERE id = match_id), '-1 hour'))
           WHERE bookmaker = 'aussportsbetting'""")

    # Cap duplicate odds snapshots: dedupe once, then enforce uniqueness so the
    # fetchers' INSERT OR IGNORE keeps re-runs idempotent.
    conn.execute(
        """DELETE FROM odds_snapshots WHERE id NOT IN (
               SELECT MIN(id) FROM odds_snapshots
               GROUP BY match_id, bookmaker, fetched_at)""")
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_odds_snapshot_uniq
           ON odds_snapshots(match_id, bookmaker, fetched_at)""")
    conn.commit()
