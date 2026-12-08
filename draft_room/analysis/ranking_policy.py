"""Shared ban and pick ranking weights for Draft Room and its replay."""

import json

from draft_room.analysis.match_model import grid_database_signature
from draft_room.analysis.recommend_evidence import CATEGORIES, evidence_points

RANK_FILE = "grid-rank-weights.json"
RANK_VERSION = 1
SHORTLIST_SIZE = 12
SHORTLIST_SCALE = 24.0
SCOUT_CAP = 2.0

LEGACY = {"draft": 1.0, "shortlist": 0.0, "fearless": 1.0,
          "scouting": dict.fromkeys(CATEGORIES, 1.0)}
DRAFT_ONLY = {**LEGACY, "scouting": dict.fromkeys(CATEGORIES, 0.0), "fearless": 0.0}


def load_ranking(path, database):
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved["version"] != RANK_VERSION or saved["database_sha256"] != grid_database_signature(database):
            return {}
        policies = saved["weights"]
        for kind in ("ban", "pick"):
            row = policies[kind]
            values = [row["draft"], row["shortlist"], row["fearless"], *(row["scouting"][key] for key in CATEGORIES)]
            if not all(isinstance(value, (float, int)) and 0 <= value <= 4 for value in values):
                return {}
        return policies
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def scout_totals(rows):
    return {key: evidence_points(row for row in rows if row.get("category") == key) for key in CATEGORIES}


def scout_score(totals, weights):
    weighted = round(sum(round(totals[key] * weights[key], 3) for key in CATEGORIES), 3)
    return min(SCOUT_CAP, max(-SCOUT_CAP, weighted))


def scout_breakdown(rows, weights):
    parts = []
    running = dict.fromkeys(CATEGORIES, 0.0)
    for row in rows:
        key = row.get("category")
        if key is None:
            continue
        raw = row["points"]
        old = running[key]
        running[key] = round(old + raw, 3)
        # Allocate rounding within each category so its displayed items agree
        # with the capped category totals used to rank the option.
        points = round(round(running[key] * weights[key], 3) - round(old * weights[key], 3), 3)
        parts.append({**row, "points": points, "rawPoints": raw, "weight": weights[key]})
    uncapped = evidence_points(parts)
    applied = scout_score(running, weights)
    if uncapped != applied:
        parts.append({"label": "Scouting adjustment limit", "detail": "Caps the combined scouting adjustment.",
                      "points": round(applied - uncapped, 3)})
    return parts, applied


def shortlist_priority(base, scout):
    return base + SHORTLIST_SCALE * scout


def rank_components(draft, base, scout, fearless, policy):
    draft_points = round((draft or 0.0) * policy["draft"], 3)
    fit_points = round(base / SHORTLIST_SCALE * policy["shortlist"], 3)
    fearless_points = round(fearless * policy["fearless"], 3)
    total = round(draft_points + fit_points + scout + fearless_points, 3)
    return draft_points, fit_points, fearless_points, total


def rank_key(draft, score, shortlist, name):
    return draft is None, -score, -shortlist, name

