"""Ingest package: shared HTTP helper for the fetchers."""
from __future__ import annotations

import sys
import time

import requests


def get_with_retry(url: str, *, attempts: int = 3, backoff: float = 2.0,
                   timeout: float = 30, **kwargs) -> requests.Response:
    """requests.get with simple retries on transient failures.

    Retries on connection errors, timeouts, and 5xx responses with exponential
    backoff (backoff, backoff*2, ...). 4xx responses raise immediately — they
    won't get better by retrying.
    """
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            r = requests.get(url, timeout=timeout, **kwargs)
            if r.status_code >= 500:
                r.raise_for_status()
            return r
        except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status is not None and status < 500:
                raise
            last_exc = e
            if attempt < attempts - 1:
                delay = backoff * (2 ** attempt)
                print(f"  ! {url} failed ({e}); retrying in {delay:.0f}s", file=sys.stderr)
                time.sleep(delay)
    raise last_exc  # type: ignore[misc]
