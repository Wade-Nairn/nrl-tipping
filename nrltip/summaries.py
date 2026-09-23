"""Post-game match summaries: facts first, then words.

``build_facts`` turns a completed match's nrl.com match-centre payload plus
our own tables (player stats, predictions, results) into one JSON-able dict —
every number a summary page shows comes from here. ``write_up`` turns facts
into plain template sentences; it never adds a number that isn't in the facts.
``generate`` fetches the payload and upserts the result into
``match_summaries``, so pages render without touching nrl.com.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from nrltip.db import connect, init_schema
from nrltip.rounds import round_name, round_short

FACTS_VERSION = 2

# (payload stat title, our label, which way is better)
TEAM_STATS: list[tuple[str, str, str]] = [
    ("Possession %", "Possession", "high"),
    ("Completion Rate", "Completion rate", "high"),
    ("All Run Metres", "Run metres", "high"),
    ("Post Contact Metres", "Post-contact metres", "high"),
    ("Line Breaks", "Line breaks", "high"),
    ("Tackle Breaks", "Tackle breaks", "high"),
    ("Offloads", "Offloads", "high"),
    ("Kicking Metres", "Kick metres", "high"),
    ("Effective Tackle %", "Effective tackle %", "high"),
    ("Missed Tackles", "Missed tackles", "low"),
    ("Errors", "Errors", "low"),
    ("Penalties Conceded", "Penalties conceded", "low"),
]
PERCENT_STATS = {"Possession", "Completion rate", "Effective tackle %"}
TOP_PERFORMERS = 8
TIER_BANKER, TIER_LEAN = 0.70, 0.60  # same thresholds as the dashboard


def _team_stats(payload: dict) -> list[dict]:
    by_title = {s["title"]: s for g in (payload.get("stats") or {}).get("groups", [])
                for s in g.get("stats", [])}
    out = []
    for title, label, better in TEAM_STATS:
        s = by_title.get(title)
        if not s:
            continue
        h = (s.get("homeValue") or {}).get("value")
        a = (s.get("awayValue") or {}).get("value")
        if h is None or a is None:
            continue
        out.append({"label": label, "home": h, "away": a, "better": better,
                    "unit": "%" if label in PERCENT_STATS else ""})
    return out


def _scoring(payload: dict, home_nrl_id: int, names: dict[int, str]) -> list[dict]:
    """Scoring events with the running score after each. nrl.com omits a side's
    running score until it's non-zero, so carry the last value forward."""
    events, h, a = [], 0, 0
    for e in payload.get("timeline") or []:
        if e.get("type") not in ("Try", "Goal", "FieldGoal"):
            continue
        new_h = e.get("homeScore", h)
        new_a = e.get("awayScore", a)
        side = "home" if e.get("teamId") == home_nrl_id else "away"
        points = (new_h - h) if side == "home" else (new_a - a)
        title = e.get("title") or ""
        kind = ("try" if e["type"] == "Try" else
                "field goal" if e["type"] == "FieldGoal" or "Field" in title else
                "penalty goal" if "Penalty" in title else "conversion")
        events.append({"minute": (e.get("gameSeconds") or 0) // 60, "team": side,
                       "kind": kind, "points": points,
                       "player": names.get(e.get("playerId"), ""),
                       "home": new_h, "away": new_a})
        h, a = new_h, new_a
    return events


def _performers(conn, match_id: int, home_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT p.name, s.team_id, s.fantasy_points, s.run_metres, s.tackle_breaks,
                  s.line_breaks, s.tries, s.try_assists, s.tackles, s.minutes
           FROM player_match_stats s JOIN players p ON p.id = s.player_id
           WHERE s.match_id = ? ORDER BY s.fantasy_points DESC, s.run_metres DESC
           LIMIT ?""", (match_id, TOP_PERFORMERS),
    ).fetchall()
    return [{"name": r["name"], "team": "home" if r["team_id"] == home_id else "away",
             "fantasy": r["fantasy_points"] or 0, "run_metres": r["run_metres"] or 0,
             "tackle_breaks": r["tackle_breaks"] or 0, "line_breaks": r["line_breaks"] or 0,
             "tries": r["tries"] or 0, "try_assists": r["try_assists"] or 0,
             "tackles": r["tackles"] or 0, "minutes": r["minutes"] or 0} for r in rows]


def _tips(conn, match_id: int, home_id: int, winner_id: int | None) -> dict:
    preds = {}
    for r in conn.execute(
            """SELECT predictor_name, picked_team_id, probability FROM predictions
               WHERE match_id = ? AND picked_team_id IS NOT NULL""", (match_id,)):
        preds[r["predictor_name"]] = {
            "pick": "home" if r["picked_team_id"] == home_id else "away",
            "prob": r["probability"],
            "correct": None if winner_id is None else r["picked_team_id"] == winner_id,
        }
    final = preds.pop("recommendation", None)
    if final:
        p = final["prob"]
        final["tier"] = "banker" if p >= TIER_BANKER else "lean" if p >= TIER_LEAN else "coinflip"
    odds = preds.get("odds")
    return {"final": final, "predictors": preds,
            "upset": bool(odds and odds["correct"] is False)}


def _form_before(conn, team_id: int, kickoff: str, n: int = 10) -> list[str]:
    rows = conn.execute(
        """SELECT home_team_id, home_score, away_score FROM matches
           WHERE completed = 1 AND (home_team_id = ? OR away_team_id = ?)
             AND datetime(kickoff_utc) < datetime(?)
           ORDER BY datetime(kickoff_utc) DESC LIMIT ?""",
        (team_id, team_id, kickoff, n)).fetchall()
    out = []
    for r in rows:
        mine, theirs = ((r["home_score"], r["away_score"]) if r["home_team_id"] == team_id
                        else (r["away_score"], r["home_score"]))
        out.append("W" if mine > theirs else "L" if mine < theirs else "D")
    return out


# Timeline event → momentum category. Errors, penalties, ruck infringements and
# line breaks are logged against the side that committed them. ("Set Restart"
# is logged against the side that *receives* it, so ruck infringements are
# the conceding side's record of the same six-again.)
MOMENTUM_KINDS = {"Try": "try", "LineBreak": "line break", "Error": "error",
                  "Penalty": "penalty", "RuckInfringement": "six-again"}
NOT_A_PENALTY = {"On Report"}


def _momentum(payload: dict, home_nrl_id: int, names: dict[int, str]) -> list[dict]:
    out = []
    for e in payload.get("timeline") or []:
        kind = MOMENTUM_KINDS.get(e.get("type"))
        if kind is None or (kind == "penalty" and e.get("title") in NOT_A_PENALTY):
            continue
        out.append({"minute": round((e.get("gameSeconds") or 0) / 60, 2),
                    "team": "home" if e.get("teamId") == home_nrl_id else "away",
                    "kind": kind, "player": names.get(e.get("playerId"), ""),
                    "detail": re.sub(r"^Penalt(?:y|ies)\s*-\s*", "", e.get("title") or "")})
    return out


def _periods(scoring: list[dict]) -> list[dict]:
    """Points per 10-minute block (golden point, if any, as its own block)."""
    blocks = [{"label": f"{i * 10}–{i * 10 + 10}'", "home": 0, "away": 0} for i in range(8)]
    for e in scoring:
        if e["minute"] >= 80:
            if blocks[-1]["label"] != "Golden point":
                blocks.append({"label": "Golden point", "home": 0, "away": 0})
            blocks[-1][e["team"]] += e["points"]
        else:
            blocks[e["minute"] // 10][e["team"]] += e["points"]
    return blocks


def _discipline(momentum: list[dict]) -> list[dict]:
    """Penalties conceded by type, plus six-agains, per side."""
    rows: dict[str, dict] = {}
    for e in momentum:
        if e["kind"] == "penalty":
            label = e["detail"] or "Other"
        elif e["kind"] == "six-again":
            label = "Six-again (ruck)"
        else:
            continue
        rows.setdefault(label, {"label": label, "home": 0, "away": 0})[e["team"]] += 1
    return sorted(rows.values(), key=lambda r: (-(r["home"] + r["away"]), r["label"]))


# (title, jersey numbers, [(nrl.com stat, label, better)])
BATTLES = [
    ("Fullbacks", (1,), [("allRunMetres", "Run metres", "high"),
                         ("kickReturnMetres", "Kick return metres", "high"),
                         ("tackleBreaks", "Tackle breaks", "high"),
                         ("lineBreaks", "Line breaks", "high")]),
    ("Halves", (6, 7), [("tryAssists", "Try assists", "high"),
                        ("lineBreakAssists", "Line-break assists", "high"),
                        ("kickMetres", "Kick metres", "high"),
                        ("errors", "Errors", "low")]),
    ("Hookers", (9,), [("tacklesMade", "Tackles", "high"),
                       ("allRunMetres", "Run metres", "high"),
                       ("passes", "Passes", "high"),
                       ("errors", "Errors", "low")]),
    ("Middles", (8, 10, 13), [("allRunMetres", "Run metres", "high"),
                              ("postContactMetres", "Post-contact metres", "high"),
                              ("tacklesMade", "Tackles", "high"),
                              ("missedTackles", "Missed tackles", "low")]),
    ("Back row", (11, 12), [("allRunMetres", "Run metres", "high"),
                            ("tackleBreaks", "Tackle breaks", "high"),
                            ("tacklesMade", "Tackles", "high"),
                            ("missedTackles", "Missed tackles", "low")]),
    ("Outside backs", (2, 3, 4, 5), [("allRunMetres", "Run metres", "high"),
                                     ("lineBreaks", "Line breaks", "high"),
                                     ("tries", "Tries", "high"),
                                     ("errors", "Errors", "low")]),
]


def _battles(payload: dict) -> list[dict]:
    """Head-to-head by position group, from the jersey numbers that took the field."""
    stats = (payload.get("stats") or {}).get("players") or {}
    out = []
    for title, numbers, metrics in BATTLES:
        sides = {}
        for side, key in (("home", "homeTeam"), ("away", "awayTeam")):
            by_id = {p.get("playerId"): p for p in stats.get(key) or []}
            players = [p for p in (payload.get(key) or {}).get("players", [])
                       if p.get("number") in numbers]
            sides[side] = {
                "names": [p.get("lastName", "") for p in sorted(players, key=lambda p: p["number"])],
                "totals": {m: sum((by_id.get(p.get("playerId")) or {}).get(m) or 0
                                  for p in players) for m, _, _ in metrics + [("fantasyPointsTotal", "", "")]},
            }
        if not sides["home"]["names"] or not sides["away"]["names"]:
            continue
        rows = [{"label": label, "home": sides["home"]["totals"][m],
                 "away": sides["away"]["totals"][m], "better": better}
                for m, label, better in metrics]
        hf, af = (sides[x]["totals"]["fantasyPointsTotal"] for x in ("home", "away"))
        out.append({"title": title, "home_players": sides["home"]["names"],
                    "away_players": sides["away"]["names"], "rows": rows,
                    "home_fantasy": hf, "away_fantasy": af,
                    "edge": None if hf == af else ("home" if hf > af else "away")})
    return out


def _head_to_head(conn, m, n: int = 5) -> list[dict]:
    rows = conn.execute(
        """SELECT season, round, home_team_id, home_score, away_score FROM matches
           WHERE completed = 1 AND datetime(kickoff_utc) < datetime(?)
             AND ((home_team_id = ? AND away_team_id = ?) OR (home_team_id = ? AND away_team_id = ?))
           ORDER BY datetime(kickoff_utc) DESC LIMIT ?""",
        (m["kickoff_utc"], m["home_team_id"], m["away_team_id"],
         m["away_team_id"], m["home_team_id"], n)).fetchall()
    out = []
    for r in rows:
        same = r["home_team_id"] == m["home_team_id"]
        ours, theirs = ((r["home_score"], r["away_score"]) if same
                        else (r["away_score"], r["home_score"]))
        out.append({"season": r["season"], "round": r["round"],
                    "round_short": round_short(r["round"]),
                    "venue_side": "home" if same else "away",
                    "home": ours, "away": theirs, "margin": ours - theirs})
    return out


def _season_record(conn, m) -> list[dict]:
    """Each predictor's season-to-date record, including this match."""
    rows = conn.execute(
        """SELECT p.predictor_name AS name, COUNT(*) AS n,
                  SUM(p.picked_team_id = CASE WHEN x.home_score > x.away_score
                                              THEN x.home_team_id ELSE x.away_team_id END) AS correct
           FROM predictions p JOIN matches x ON x.id = p.match_id
           WHERE x.season = ? AND x.completed = 1 AND x.home_score != x.away_score
             AND p.picked_team_id IS NOT NULL
             AND datetime(x.kickoff_utc) <= datetime(?)
           GROUP BY p.predictor_name""", (m["season"], m["kickoff_utc"])).fetchall()
    return sorted(({"name": r["name"], "correct": r["correct"], "total": r["n"]} for r in rows),
                  key=lambda r: -r["correct"] / r["total"])


def _try_scorers(scoring: list[dict]) -> list[dict]:
    counts: dict[tuple[str, str], int] = {}
    for e in scoring:
        if e["kind"] == "try" and e["player"]:
            counts[(e["player"], e["team"])] = counts.get((e["player"], e["team"]), 0) + 1
    return [{"player": p, "team": t, "tries": n}
            for (p, t), n in sorted(counts.items(), key=lambda kv: -kv[1])]


def build_facts(conn, match_id: int, payload: dict) -> dict:
    m = conn.execute(
        """SELECT m.*, h.name AS home_name, a.name AS away_name FROM matches m
           JOIN teams h ON h.id = m.home_team_id JOIN teams a ON a.id = m.away_team_id
           WHERE m.id = ?""", (match_id,)).fetchone()
    if m is None or not m["completed"]:
        raise ValueError(f"match {match_id} is not a completed match")
    home_id, away_id = m["home_team_id"], m["away_team_id"]
    winner_id = (home_id if m["home_score"] > m["away_score"] else
                 away_id if m["away_score"] > m["home_score"] else None)
    names = {p.get("playerId"): f"{p.get('firstName', '')} {p.get('lastName', '')}".strip()
             for side in ("homeTeam", "awayTeam")
             for p in (payload.get(side) or {}).get("players", [])}

    def side(key: str, team_id: int, name: str, score: int) -> dict:
        t = payload.get(key) or {}
        form = _form_before(conn, team_id, m["kickoff_utc"])
        result = ("D" if winner_id is None else "W" if winner_id == team_id else "L")
        before = _run(form)
        after = before[1] + 1 if before[0] == result else 1
        return {"id": team_id, "name": name, "nickname": t.get("nickName") or name,
                "score": score, "half_time": (t.get("scoring") or {}).get("halfTimeScore"),
                "form_before": form,
                "streak_before": {"result": before[0], "length": before[1]},
                "streak_after": {"result": result, "length": after}}

    return {
        "version": FACTS_VERSION,
        "match": {
            "id": match_id, "season": m["season"], "round": m["round"],
            "round_name": round_name(m["round"]), "kickoff_utc": m["kickoff_utc"],
            "venue": m["venue"] or payload.get("venue"),
            "attendance": payload.get("attendance"),
            "home": side("homeTeam", home_id, m["home_name"], m["home_score"]),
            "away": side("awayTeam", away_id, m["away_name"], m["away_score"]),
            "winner": None if winner_id is None else ("home" if winner_id == home_id else "away"),
        },
        "scoring": (scoring := _scoring(payload, (payload.get("homeTeam") or {}).get("teamId"),
                                        names)),
        "try_scorers": _try_scorers(scoring),
        "team_stats": _team_stats(payload),
        "performers": _performers(conn, match_id, home_id),
        "tips": _tips(conn, match_id, home_id, winner_id),
        "momentum": (momentum := _momentum(payload, (payload.get("homeTeam") or {}).get("teamId"),
                                           names)),
        "periods": _periods(scoring),
        "discipline": _discipline(momentum),
        "battles": _battles(payload),
        "head_to_head": _head_to_head(conn, m),
        "season_record": _season_record(conn, m),
    }


def _fmt(v: float, unit: str = "") -> str:
    return f"{v:,.0f}{unit}" if float(v).is_integer() else f"{v:,.1f}{unit}"


def _run(form: list[str]) -> tuple[str | None, int]:
    """(result, length) of the streak at the head of a most-recent-first form list."""
    if not form:
        return None, 0
    n = 1
    while n < len(form) and form[n] == form[0]:
        n += 1
    return form[0], n


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def write_up(f: dict) -> list[str]:
    """Plain template sentences. Every number comes from ``f``."""
    m = f["match"]
    home, away = m["home"], m["away"]
    paras: list[str] = []
    if m["winner"] is None:
        lead = f"The {home['nickname']} and {away['nickname']} drew {home['score']}–{away['score']}"
    else:
        w, l = (home, away) if m["winner"] == "home" else (away, home)
        margin = w["score"] - l["score"]
        verb = "thrashed" if margin >= 24 else "beat" if margin >= 7 else "edged"
        lead = f"The {w['nickname']} {verb} the {l['nickname']} {w['score']}–{l['score']}"
    lead += f" at {m['venue']}" if m["venue"] else ""
    if m["attendance"]:
        lead += f" in front of {m['attendance']:,}"
    lead += f" in {m['round_name']}."
    if home["half_time"] is not None and away["half_time"] is not None and m["winner"]:
        w, l = (home, away) if m["winner"] == "home" else (away, home)
        if w["half_time"] > l["half_time"]:
            lead += f" They led {w['half_time']}–{l['half_time']} at half-time"
            lead += " and never looked back." if w["score"] - l["score"] >= 12 else " and held on."
        elif w["half_time"] < l["half_time"]:
            lead += (f" They came from behind, trailing {w['half_time']}–{l['half_time']} "
                     f"at the break.")
        else:
            lead += f" It was {w['half_time']}–all at half-time."
    if m["winner"]:
        w, l = (home, away) if m["winner"] == "home" else (away, home)
        wb, wa, lb = w["streak_before"], w["streak_after"], l["streak_before"]
        if wb["result"] == "L" and wb["length"] >= 3:
            lead += f" The win snapped a {wb['length']}-game losing streak."
        elif wa["length"] >= 3:
            lead += f" It was their {_ordinal(wa['length'])} straight win."
        if lb["result"] == "W" and lb["length"] >= 3:
            lead += f" It ended the {l['nickname']}' {lb['length']}-game winning run."
    paras.append(lead)

    best = f["performers"][0] if f["performers"] else None
    # The standout's own tries are covered in their sentence, so don't repeat them.
    multi = [(t["player"], t["tries"]) for t in f["try_scorers"]
             if t["tries"] >= 2 and not (best and t["player"] == best["name"])]
    stats = {s["label"]: s for s in f["team_stats"]}
    detail = []
    if multi:
        detail.append(" and ".join(f"{p} scored {n} tries" for p, n in multi) + ".")
    if best:
        b = best
        team = home if b["team"] == "home" else away
        bits = [f"{b['fantasy']} fantasy points"]
        if b["run_metres"] >= 100:
            bits.append(f"{b['run_metres']} run metres")
        if b["tackle_breaks"] >= 3:
            bits.append(f"{b['tackle_breaks']} tackle breaks")
        if b["tries"]:
            bits.append(f"{b['tries']} {'try' if b['tries'] == 1 else 'tries'}")
        losing = m["winner"] is not None and b["team"] != m["winner"]
        detail.append(f"{b['name']} ({team['nickname']}) was the standout"
                      + (" in a losing side" if losing else "") + " with "
                      + ", ".join(bits[:-1]) + (" and " if len(bits) > 1 else "")
                      + bits[-1] + ".")
    rm, er = stats.get("Run metres"), stats.get("Errors")
    if rm and m["winner"]:
        w_side = m["winner"]
        l_side = "away" if w_side == "home" else "home"
        wn = (home if w_side == "home" else away)["nickname"]
        if rm[w_side] > rm[l_side]:
            detail.append(f"The {wn} won the metres battle {_fmt(rm[w_side])} to {_fmt(rm[l_side])}"
                          + (f" and made fewer errors ({_fmt(er[w_side])} to {_fmt(er[l_side])})."
                             if er and er[w_side] < er[l_side] else "."))
    if detail:
        paras.append(" ".join(detail))

    final = f["tips"]["final"]
    if final and final["correct"] is not None:
        picked = (home if final["pick"] == "home" else away)["nickname"]
        tier = {"banker": "a Banker", "lean": "a Lean", "coinflip": "a coin flip"}[final["tier"]]
        verdict = "and got it right" if final["correct"] else "and got it wrong"
        s = (f"Our Final Tip had the {picked} at {final['prob'] * 100:.0f}% ({tier}) {verdict}.")
        if f["tips"]["upset"]:
            s += " The bookies had the other side as favourites, so this one was an upset."
        paras.append(s)
    return paras


def _fact_numbers(obj) -> set[str]:
    out: set[str] = set()
    if isinstance(obj, dict):
        for v in obj.values():
            out |= _fact_numbers(v)
    elif isinstance(obj, list):
        for v in obj:
            out |= _fact_numbers(v)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out.add(f"{obj:g}")
        if 0 < obj < 1:
            out.add(f"{obj * 100:.0f}")  # probabilities are written as percentages
        if isinstance(obj, float) and obj.is_integer():
            out.add(str(int(obj)))
    elif isinstance(obj, str):
        out |= set(re.findall(r"\d+", obj))
    return out


def unsupported_numbers(paragraphs: list[str], facts: dict) -> list[str]:
    """Numbers in the text that don't appear anywhere in the facts. Must be
    empty before anything is published — the guard for generated text."""
    known = _fact_numbers(facts)
    found = re.findall(r"\d[\d,]*(?:\.\d+)?", " ".join(paragraphs))
    return [n for n in found if n.replace(",", "") not in known
            and f"{float(n.replace(',', '')):g}" not in known]


def generate(match_id: int, db_path=None) -> dict:
    """Fetch the match centre, build facts + write-up, upsert into match_summaries."""
    from nrltip.ingest.fetch_team_lists import BASE, _scrape_one

    conn = connect(db_path)
    init_schema(conn)
    row = conn.execute("SELECT match_centre_url FROM matches WHERE id = ?", (match_id,)).fetchone()
    if row is None or not row["match_centre_url"]:
        conn.close()
        raise ValueError(f"match {match_id} has no match-centre URL")
    url = row["match_centre_url"]
    payload = _scrape_one(url if url.startswith("http") else BASE + url)
    if payload is None or payload.get("matchState") != "FullTime":
        conn.close()
        raise ValueError(f"match {match_id}: match centre not at full time yet")
    facts = build_facts(conn, match_id, payload)
    text = write_up(facts)
    conn.execute(
        """INSERT INTO match_summaries (match_id, facts_json, text_json, version, generated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(match_id) DO UPDATE SET facts_json = excluded.facts_json,
             text_json = excluded.text_json, version = excluded.version,
             generated_at = excluded.generated_at""",
        (match_id, json.dumps(facts), json.dumps(text), FACTS_VERSION,
         datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    conn.close()
    return {"match_id": match_id, "scoring_events": len(facts["scoring"]),
            "performers": len(facts["performers"]), "paragraphs": len(text)}
