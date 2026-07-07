#!/bin/sh
set -e

# Seed on first boot only (idempotent — checks if matches table is empty).
python - <<'PY'
import sys
from nrltip.db import connect, init_schema
conn = connect()
init_schema(conn)
row = conn.execute("SELECT COUNT(*) FROM matches").fetchone()
count = row[0]
conn.close()
if count == 0:
    print(f"[entrypoint] empty database — seeding default season range", flush=True)
    from nrltip.ingest.seed import seed
    summary = seed()
    print(f"[entrypoint] seeded: {summary}", flush=True)
else:
    print(f"[entrypoint] database has {count} matches — skipping seed", flush=True)
PY

exec "$@"
