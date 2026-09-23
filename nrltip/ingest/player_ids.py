"""Resolve nrl.com players to rows in the local `players` table.

nrl.com payloads (team lists and match-centre stats) carry a stable
``playerId``; zerotackle only gives names. We key on ``players.nrl_player_id``
first, then fall back to the normalised name (linking the two the first time
they meet), and finally insert an unrated player so every nrl.com player has
a row — the rating-based predictor ignores rows with NULL ratings.
"""
from __future__ import annotations

import re


def normalise_name(first: str, last: str) -> str:
    s = f"{first.strip()} {last.strip()}".lower()
    s = re.sub(r"[^\w\s'-]", "", s)
    s = re.sub(r"\s+", " ", s)
    return s


class PlayerResolver:
    def __init__(self, cur):
        self.cur = cur
        self.by_nrl: dict[int, int] = {}
        self.by_key: dict[str, tuple[int, int | None]] = {}
        for row in cur.execute("SELECT id, name_key, nrl_player_id FROM players"):
            self.by_key[row["name_key"]] = (row["id"], row["nrl_player_id"])
            if row["nrl_player_id"] is not None:
                self.by_nrl[row["nrl_player_id"]] = row["id"]
        self.inserted = 0

    def resolve(self, nrl_id: int | None, first: str, last: str,
                team_id: int, position: str | None = None) -> int | None:
        if nrl_id is not None and nrl_id in self.by_nrl:
            return self.by_nrl[nrl_id]
        key = normalise_name(first, last)
        if not key:
            return None
        hit = self.by_key.get(key)
        if hit is not None and (hit[1] is None or nrl_id is None):
            player_id = hit[0]
            if nrl_id is not None:
                self.cur.execute("UPDATE players SET nrl_player_id = ? WHERE id = ?",
                                 (nrl_id, player_id))
                self.by_key[key] = (player_id, nrl_id)
                self.by_nrl[nrl_id] = player_id
            return player_id
        if nrl_id is None:
            return None
        if hit is not None:
            # Same name, different nrl.com player — keep them apart.
            key = f"{key} #{nrl_id}"
        self.cur.execute(
            """INSERT INTO players (nrl_player_id, name, name_key, team_id, position)
               VALUES (?, ?, ?, ?, ?)""",
            (nrl_id, f"{first.strip()} {last.strip()}", key, team_id, position),
        )
        player_id = self.cur.lastrowid
        self.by_key[key] = (player_id, nrl_id)
        self.by_nrl[nrl_id] = player_id
        self.inserted += 1
        return player_id
