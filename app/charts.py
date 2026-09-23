"""Geometry for the match-summary charts, rendered as inline SVG by
``match_summary.html``. Pure functions from a facts dict (nrltip.summaries) to
coordinates and labels — templates only draw what these return.

Colour follows the team: home is always series slot 1, away slot 2 (see the
CSS custom properties in style.css), on every chart.
"""
from __future__ import annotations

import math

PROGRESSION_W, PROGRESSION_H = 640, 260
PAD_L, PAD_R, PAD_T, PAD_B = 36, 110, 16, 28   # right pad holds the end labels


def _nice_max(v: float, step: int = 10) -> int:
    return max(step, int(math.ceil(v / step) * step))


def score_progression(facts: dict) -> dict:
    """Step lines of each side's running score by minute."""
    m, events = facts["match"], facts["scoring"]
    end_min = max([80] + [e["minute"] for e in events])
    y_max = _nice_max(max(m["home"]["score"], m["away"]["score"]))
    iw, ih = PROGRESSION_W - PAD_L - PAD_R, PROGRESSION_H - PAD_T - PAD_B

    def x(minute: float) -> float:
        return round(PAD_L + iw * minute / end_min, 1)

    def y(score: float) -> float:
        return round(PAD_T + ih * (1 - score / y_max), 1)

    series = {}
    for side in ("home", "away"):
        pts, cur = [(x(0), y(0))], 0
        dots = []
        for e in events:
            if e[side] != cur:
                pts.append((x(e["minute"]), y(cur)))
                pts.append((x(e["minute"]), y(e[side])))
                cur = e[side]
            if e["team"] == side and e["kind"] == "try":
                dots.append({"x": x(e["minute"]), "y": y(e[side])})
        pts.append((x(end_min), y(cur)))
        series[side] = {
            "path": "M" + " L".join(f"{px},{py}" for px, py in pts),
            "dots": dots, "end_x": x(end_min), "end_y": y(cur),
            "label": f"{m[side]['nickname']} {m[side]['score']}",
        }
    # Keep end labels from colliding: push apart to at least 16px.
    hy, ay = series["home"]["end_y"], series["away"]["end_y"]
    if abs(hy - ay) < 16:
        mid = (hy + ay) / 2
        top, bottom = mid - 8, mid + 8
        if hy <= ay:
            series["home"]["label_y"], series["away"]["label_y"] = top, bottom
        else:
            series["home"]["label_y"], series["away"]["label_y"] = bottom, top
    else:
        series["home"]["label_y"], series["away"]["label_y"] = hy, ay

    ticks_y = [{"y": y(v), "label": v} for v in range(0, y_max + 1, 10 if y_max <= 60 else 20)]
    ticks_x = [{"x": x(v), "label": f"{v}'"} for v in range(0, end_min + 1, 10)]
    # Minute-by-minute readout for the crosshair tooltip.
    timeline, idx, h, a = [], 0, 0, 0
    for minute in range(end_min + 1):
        notes = []
        while idx < len(events) and events[idx]["minute"] <= minute:
            e = events[idx]
            h, a = e["home"], e["away"]
            if e["minute"] == minute:
                who = m[e["team"]]["nickname"]
                notes.append(f"{e['player'] or who} {e['kind']} ({who})")
            idx += 1
        timeline.append({"minute": minute, "home": h, "away": a, "notes": notes})
    return {"w": PROGRESSION_W, "h": PROGRESSION_H, "series": series,
            "ticks_x": ticks_x, "ticks_y": ticks_y, "half_x": x(40),
            "plot": {"x0": PAD_L, "x1": PAD_L + iw, "y0": PAD_T, "y1": PAD_T + ih},
            "end_min": end_min, "timeline": timeline}


def _split_rows(stats: list[dict]) -> list[dict]:
    """Split bars: home's and away's share of the combined value, plus which
    side had the better of it (``better`` says whether high or low is good)."""
    rows = []
    for r in stats:
        total = r["home"] + r["away"]
        home_share = 0.5 if total == 0 else r["home"] / total
        edge = None
        if r["home"] != r["away"]:
            edge = "home" if (r["home"] > r["away"]) == (r["better"] == "high") else "away"
        rows.append({**r, "home_pct": round(home_share * 100, 1),
                     "away_pct": round(100 - home_share * 100, 1), "edge": edge})
    return rows


def stat_splits(facts: dict) -> list[dict]:
    return _split_rows(facts["team_stats"])


def performer_bars(facts: dict) -> dict:
    """Horizontal bars of fantasy points, one colour per team."""
    rows = facts["performers"]
    x_max = _nice_max(max([r["fantasy"] for r in rows] + [10]), 10)
    return {"x_max": x_max,
            "rows": [{**r, "pct": round(100 * r["fantasy"] / x_max, 1)} for r in rows]}


MOMENTUM_ROWS = [("try", "Tries"), ("line break", "Line breaks"), ("error", "Errors"),
                 ("penalty", "Penalties"), ("six-again", "Six-agains")]
MOM_W, MOM_PAD_L, MOM_PAD_R, MOM_ROW_H, MOM_PAD_T = 640, 92, 12, 30, 8


def momentum(facts: dict) -> dict:
    """One row per event type; each mark is one event, coloured by the side that made it."""
    events = facts.get("momentum", [])
    end_min = max([80] + [math.ceil(e["minute"]) for e in events])
    iw = MOM_W - MOM_PAD_L - MOM_PAD_R
    h = MOM_PAD_T + MOM_ROW_H * len(MOMENTUM_ROWS) + 26

    def x(minute: float) -> float:
        return round(MOM_PAD_L + iw * minute / end_min, 1)

    rows = []
    for i, (kind, label) in enumerate(MOMENTUM_ROWS):
        cy = MOM_PAD_T + MOM_ROW_H * i + MOM_ROW_H / 2
        marks = [{"x": x(e["minute"]), "y": cy + (-5 if e["team"] == "home" else 5),
                  "team": e["team"],
                  "tip": f"{int(e['minute'])}'|{e['player'] or facts['match'][e['team']]['nickname']}"
                         f" · {e['detail'] if kind in ('penalty',) else label[:-1].lower()}"
                         f" ({facts['match'][e['team']]['nickname']})"}
                 for e in events if e["kind"] == kind]
        counts = {s: sum(1 for e in events if e["kind"] == kind and e["team"] == s)
                  for s in ("home", "away")}
        rows.append({"label": label, "y": cy, "marks": marks, "counts": counts,
                     "top": MOM_PAD_T + MOM_ROW_H * i})
    return {"w": MOM_W, "h": h, "rows": rows, "x0": MOM_PAD_L, "x1": MOM_PAD_L + iw,
            "half_x": x(40), "axis_y": MOM_PAD_T + MOM_ROW_H * len(MOMENTUM_ROWS),
            "ticks": [{"x": x(v), "label": f"{v}'"} for v in range(0, end_min + 1, 10)]}


PER_W, PER_H, PER_PAD_L, PER_PAD_R, PER_PAD_T, PER_PAD_B = 640, 210, 32, 8, 18, 28
BAR_MAX = 24


def _column_path(x: float, w: float, top: float, base: float, r: float = 4) -> str:
    """Column with rounded top corners and a square foot on the baseline."""
    h = base - top
    if h <= 0:
        return ""
    r = min(r, w / 2, h)
    return (f"M{x:.1f},{base:.1f} V{top + r:.1f} Q{x:.1f},{top:.1f} {x + r:.1f},{top:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{top:.1f} {x + w:.1f},{top + r:.1f} V{base:.1f} Z")


def periods(facts: dict) -> dict:
    """Grouped columns: points per 10-minute block, home then away."""
    blocks = facts.get("periods") or [{"label": "", "home": 0, "away": 0}]
    y_max = _nice_max(max([b["home"] for b in blocks] + [b["away"] for b in blocks] + [1]), 5)
    iw, ih = PER_W - PER_PAD_L - PER_PAD_R, PER_H - PER_PAD_T - PER_PAD_B
    band = iw / len(blocks)
    bar = min(BAR_MAX, (band - 12) / 2)

    def y(v: float) -> float:
        return round(PER_PAD_T + ih * (1 - v / y_max), 1)

    cols = []
    for i, b in enumerate(blocks):
        cx = PER_PAD_L + band * i + band / 2
        for j, side in enumerate(("home", "away")):
            v = b[side]
            left = cx - bar - 1 if j == 0 else cx + 1   # 2px surface gap between the pair
            cols.append({"x": round(left, 1), "w": round(bar, 1), "y": y(v),
                         "h": round(PER_PAD_T + ih - y(v), 1), "team": side, "value": v,
                         "d": _column_path(left, bar, y(v), PER_PAD_T + ih),
                         "label_x": round(left + bar / 2, 1),
                         "tip": f"{v} pts|{facts['match'][side]['nickname']} · {b['label']}"})
        cols[-1]["block_x"] = round(cx, 1)
        cols[-1]["block_label"] = b["label"]
    step = 5 if y_max <= 20 else 10
    return {"w": PER_W, "h": PER_H, "cols": cols, "base_y": PER_PAD_T + ih,
            "x0": PER_PAD_L, "x1": PER_PAD_L + iw,
            "ticks": [{"y": y(v), "label": v} for v in range(0, y_max + 1, step)]}


def mirrored(rows: list[dict]) -> dict:
    """Counts as bars growing out from a centre label, on one shared scale."""
    top = max([r["home"] for r in rows] + [r["away"] for r in rows] + [1])
    return {"rows": [{**r, "home_pct": round(100 * r["home"] / top, 1),
                      "away_pct": round(100 * r["away"] / top, 1)} for r in rows]}


def battles(facts: dict) -> list[dict]:
    return [{**b, "rows": _split_rows(b["rows"])} for b in facts.get("battles", [])]


TIP_W, TIP_PAD_L, TIP_PAD_R, TIP_ROW_H, TIP_PAD_T = 640, 124, 132, 26, 22


def tip_strip(facts: dict, display_names: dict[str, str]) -> dict:
    """Dot plot: the chance each model gave the eventual winner (right of 50% =
    tipped correctly), with its season-to-date record alongside."""
    m, tips = facts["match"], facts["tips"]
    record = {r["name"]: r for r in facts.get("season_record", [])}
    entries = []
    if tips["final"]:
        entries.append(("recommendation", tips["final"]))
    entries += sorted(tips["predictors"].items(), key=lambda kv: display_names.get(kv[0], kv[0]))
    iw = TIP_W - TIP_PAD_L - TIP_PAD_R

    def x(p: float) -> float:
        return round(TIP_PAD_L + iw * p, 1)

    rows = []
    for i, (name, t) in enumerate(entries):
        if m["winner"] is None:
            continue
        p_winner = t["prob"] if t["pick"] == m["winner"] else 1 - t["prob"]
        rec = record.get(name)
        rows.append({"label": display_names.get(name, name), "final": name == "recommendation",
                     "x": x(p_winner), "y": TIP_PAD_T + TIP_ROW_H * i + TIP_ROW_H / 2,
                     "correct": t["correct"], "p": round(p_winner * 100),
                     "record": f"{rec['correct']}/{rec['total']} ({100 * rec['correct'] / rec['total']:.0f}%)" if rec else "—",
                     "tip": f"{round(p_winner * 100)}% on the {m[m['winner']]['nickname']}|"
                            f"{display_names.get(name, name)} tipped the {m[t['pick']]['nickname']}"
                            f" at {t['prob'] * 100:.0f}%"})
    h = TIP_PAD_T + TIP_ROW_H * len(rows) + 28
    return {"w": TIP_W, "h": h, "rows": rows, "x0": x(0), "x50": x(0.5), "x1": x(1),
            "axis_y": TIP_PAD_T + TIP_ROW_H * len(rows) + 4,
            "ticks": [{"x": x(v / 100), "label": f"{v}%"} for v in (0, 25, 50, 75, 100)],
            "record_x": TIP_W - TIP_PAD_R + 16}


def head_to_head(facts: dict) -> dict:
    """Diverging bars: each past meeting's margin from this match's home side's view."""
    games = facts.get("head_to_head", [])
    top = _nice_max(max([abs(g["margin"]) for g in games] + [6]), 6)
    wins = {"home": sum(g["margin"] > 0 for g in games), "away": sum(g["margin"] < 0 for g in games)}
    return {"top": top, "wins": wins, "draws": sum(g["margin"] == 0 for g in games),
            "rows": [{**g, "pct": round(50 * abs(g["margin"]) / top, 1),
                      "winner": "home" if g["margin"] > 0 else "away" if g["margin"] < 0 else None}
                     for g in games]}
