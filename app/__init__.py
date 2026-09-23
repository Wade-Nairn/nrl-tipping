"""Flask app factory."""
from __future__ import annotations

import os

from flask import Flask
from flask_compress import Compress

from nrltip.rounds import round_name, round_short

# Casual nicknames for the "Our Pick" line and similar tight spaces.
# Full club names stay in the headline "team vs team" row.
TEAM_NICKNAMES: dict[str, str] = {
    "Brisbane Broncos":               "Broncos",
    "Canberra Raiders":               "Raiders",
    "Canterbury Bankstown Bulldogs":  "Bulldogs",
    "Cronulla Sutherland Sharks":     "Sharks",
    "Dolphins":                       "Dolphins",
    "Gold Coast Titans":              "Titans",
    "Manly Warringah Sea Eagles":     "Sea Eagles",
    "Melbourne Storm":                "Storm",
    "Newcastle Knights":              "Knights",
    "New Zealand Warriors":           "Warriors",
    "North Queensland Cowboys":       "Cowboys",
    "Parramatta Eels":                "Eels",
    "Penrith Panthers":               "Panthers",
    "South Sydney Rabbitohs":         "Rabbitohs",
    "St George Illawarra Dragons":    "Dragons",
    "Sydney Roosters":                "Roosters",
    "Wests Tigers":                   "Tigers",
}

# Full team name → logo filename (in app/static/logos/<slug>.svg)
TEAM_LOGO_SLUGS: dict[str, str] = {
    "Brisbane Broncos":               "broncos",
    "Canberra Raiders":               "raiders",
    "Canterbury Bankstown Bulldogs":  "bulldogs",
    "Cronulla Sutherland Sharks":     "sharks",
    "Dolphins":                       "dolphins",
    "Gold Coast Titans":              "titans",
    "Manly Warringah Sea Eagles":     "sea-eagles",
    "Melbourne Storm":                "storm",
    "Newcastle Knights":              "knights",
    "New Zealand Warriors":           "warriors",
    "North Queensland Cowboys":       "cowboys",
    "Parramatta Eels":                "eels",
    "Penrith Panthers":               "panthers",
    "South Sydney Rabbitohs":         "rabbitohs",
    "St George Illawarra Dragons":    "dragons",
    "Sydney Roosters":                "roosters",
    "Wests Tigers":                   "tigers",
}


def create_app() -> Flask:
    app = Flask(__name__)
    # Gzip responses: the dashboard is ~700KB of HTML; compressed it fits the
    # kernel socket buffer, so a slow/stalled client can't pin a worker mid-send.
    Compress(app)
    # SECRET_KEY is required for flash messages. Outside explicit dev mode a
    # missing key is a hard error: the old per-process os.urandom fallback
    # meant each gunicorn worker signed cookies with a different key, so
    # sessions/flashes broke intermittently depending on which worker answered.
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY")
    if not app.config["SECRET_KEY"]:
        if os.environ.get("FLASK_DEBUG") or os.environ.get("FLASK_ENV") == "development":
            app.config["SECRET_KEY"] = os.urandom(32)
            app.logger.warning(
                "SECRET_KEY not set — using a per-process random key (dev only)."
            )
        else:
            raise RuntimeError(
                "SECRET_KEY is not set. Set it in the environment (see .env.example); "
                "with multiple workers a random fallback breaks sessions silently."
            )

    @app.template_filter("nickname")
    def _nickname(team_name: str | None) -> str:
        if not team_name:
            return team_name or ""
        return TEAM_NICKNAMES.get(team_name, team_name)

    app.add_template_filter(round_name, "round_name")
    app.add_template_filter(round_short, "round_short")

    _logos_dir = os.path.join(app.root_path, "static", "logos")

    @app.template_filter("team_logo")
    def _team_logo(team_name: str | None) -> str | None:
        """Return logo filename (e.g. 'broncos.svg') if the file exists and is non-empty,
        else None — so the template can quietly skip teams whose logos aren't there yet."""
        if not team_name:
            return None
        slug = TEAM_LOGO_SLUGS.get(team_name)
        if not slug:
            return None
        path = os.path.join(_logos_dir, f"{slug}.svg")
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            return None
        return f"{slug}.svg"

    from app.routes import bp
    app.register_blueprint(bp)
    from app.admin import bp as admin_bp
    app.register_blueprint(admin_bp)

    # Schema setup once per process (scrape_log and the routes assume the
    # tables/columns exist), then clean up any 'running' rows left behind by
    # a crashed prior process.
    from nrltip import scrape_log
    from nrltip.db import connect, init_schema
    try:
        conn = connect()
        init_schema(conn)
        conn.close()
        scrape_log.mark_orphans()
    except Exception:
        app.logger.exception("startup schema/orphan cleanup failed — continuing")

    return app


app = create_app()
