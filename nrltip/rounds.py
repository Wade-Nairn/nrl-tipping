"""Round numbering, including finals.

Finals get synthetic round numbers after the 27 regular rounds — the same
numbers nrl.com's draw uses (?round=28..31) and seed.FINALS_ROUND_MAP assigns.
"""
from __future__ import annotations

import re

GRAND_FINAL_ROUND = 31

# round -> (long name, short pill label)
FINALS: dict[int, tuple[str, str]] = {
    28: ("Finals Week 1", "FW1"),
    29: ("Finals Week 2", "FW2"),
    30: ("Preliminary Finals", "PF"),
    GRAND_FINAL_ROUND: ("Grand Final", "GF"),
}

# nrl.com draw page titles -> round number
_FINALS_TITLES = {
    "finals week 1": 28,
    "finals week 2": 29,
    "finals week 3": 30,
    "grand final": GRAND_FINAL_ROUND,
}


def round_from_title(title: str | None) -> int | None:
    """'Round 5' -> 5, 'Finals Week 2' -> 29, 'Grand Final' -> 31, else None."""
    t = (title or "").strip()
    m = re.match(r"Round\s+(\d+)$", t)
    if m:
        return int(m.group(1))
    return _FINALS_TITLES.get(t.lower())


def round_name(n: int | None) -> str:
    if n is None:
        return ""
    return FINALS[n][0] if n in FINALS else f"Round {n}"


def round_short(n: int | None) -> str:
    if n is None:
        return ""
    return FINALS[n][1] if n in FINALS else f"R{n}"
