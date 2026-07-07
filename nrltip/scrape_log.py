"""Persistent log of data-scrape invocations.

Wraps scraper callables in a `with scrape_run(...)` block that INSERTs a
`running` row on entry and UPDATEs it to `ok`/`error` on exit, recording the
returned summary dict or a traceback tail. The context manager owns short-lived
DB connections — it never holds a transaction across the scrape body, so
ingest writes don't fight the log row.
"""
from __future__ import annotations

import json
import sqlite3
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from nrltip.db import connect


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class RunHandle:
    """Yielded from `scrape_run`. Assign `.summary` from inside the block to
    have the returned dict captured into `summary_json`."""
    id: int
    summary: Any = field(default=None)


@contextmanager
def scrape_run(kind: str, trigger: str,
               params: dict | None = None,
               db_path=None) -> Iterator[RunHandle]:
    """Record a scrape run. On exception, the row is marked 'error' with the
    last frames of the traceback; the exception is re-raised so callers still
    see failures."""
    conn = connect(db_path)
    cur = conn.execute(
        """INSERT INTO scrape_runs (kind, trigger, params_json, status, started_at)
           VALUES (?, ?, ?, 'running', ?)""",
        (kind, trigger, json.dumps(params or {}, default=str), _utc_now_iso()),
    )
    run_id = cur.lastrowid
    conn.commit()
    conn.close()

    handle = RunHandle(id=run_id)
    started = time.monotonic()
    try:
        yield handle
    except Exception:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        conn = connect(db_path)
        conn.execute(
            """UPDATE scrape_runs
               SET status='error', finished_at=?, duration_ms=?,
                   summary_json=?, error_text=?
               WHERE id=?""",
            (_utc_now_iso(), elapsed_ms,
             json.dumps(handle.summary, default=str) if handle.summary is not None else None,
             "".join(traceback.format_exc().splitlines(keepends=True)[-12:]),
             run_id),
        )
        conn.commit()
        conn.close()
        raise
    else:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        conn = connect(db_path)
        conn.execute(
            """UPDATE scrape_runs
               SET status='ok', finished_at=?, duration_ms=?, summary_json=?
               WHERE id=?""",
            (_utc_now_iso(), elapsed_ms,
             json.dumps(handle.summary, default=str) if handle.summary is not None else None,
             run_id),
        )
        conn.commit()
        conn.close()


def recent(limit: int = 50, db_path=None) -> list[sqlite3.Row]:
    conn = connect(db_path)
    rows = conn.execute(
        """SELECT id, kind, trigger, params_json, status, started_at,
                  finished_at, duration_ms, summary_json, error_text
           FROM scrape_runs ORDER BY id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    conn.close()
    return rows


def in_flight_kinds(db_path=None) -> set[str]:
    conn = connect(db_path)
    rows = conn.execute(
        "SELECT DISTINCT kind FROM scrape_runs WHERE status='running'"
    ).fetchall()
    conn.close()
    return {r["kind"] for r in rows}


def mark_orphans(max_age_hours: int = 6, db_path=None) -> int:
    """Flip any 'running' rows older than max_age_hours to 'orphaned'.
    Cleans up rows left behind by crashed processes."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
              ).strftime("%Y-%m-%d %H:%M:%S")
    conn = connect(db_path)
    cur = conn.execute(
        """UPDATE scrape_runs
           SET status='orphaned', finished_at=?
           WHERE status='running' AND started_at < ?""",
        (_utc_now_iso(), cutoff),
    )
    conn.commit()
    n = cur.rowcount
    conn.close()
    return n
