"""Infer pro roles from GRID rosters and sample early-game jungle proximity."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
import json
from math import log
from pathlib import Path
import re
from statistics import mean

import zstandard

from draft_room.analysis.match_model import grid_database_signature
from draft_room.artifacts import save_json
from draft_room.domain.champions import Catalog, ROLES
from draft_room.grid.evaluate import read_results
from draft_room.grid.history import csv_rows
from draft_room.paths import GRID_DB, RUNTIME

LANE_FILE = "grid-role-scouting.json"
CLOCK = re.compile(r'"currentSeconds"\s*:\s*(?:2[4-9]\d|[34]\d\d|5[0-4]\d)(?=[,.}\s])')


def resolve_rosters(games, catalog):
    """Anchor player roles to unambiguous picks across the archive."""
    players = defaultdict(Counter)
    for game in games:
        for pid, cid in game.lineup_a + game.lineup_b:
            roles = catalog.by_id.get(cid, {}).get("roles", ())
            if len(roles) == 1:
                players[pid][roles[0]] += 1

    def resolve(lineup):
        scores = []
        for pid, cid in lineup:
            champion_roles = catalog.by_id.get(cid, {}).get("roles", ())
            scores.append({role: log(.4 + players[pid][role] + 2 * (role in champion_roles)) for role in ROLES})
        ranked = sorted(((sum(scores[i][role] for i, role in enumerate(order)), order)
                         for order in permutations(ROLES)), reverse=True)
        if ranked[0][0] - ranked[1][0] < log(2):
            return None
        return {role: (pid, cid) for role, (pid, cid) in zip(ranked[0][1], lineup)}

    result = {}
    for game in games:
        if len(game.lineup_a) == len(game.lineup_b) == len(set(pid for pid, _ in game.lineup_a)) == len(
                set(pid for pid, _ in game.lineup_b)) == len(ROLES):
            a, b = resolve(game.lineup_a), resolve(game.lineup_b)
            if a and b:
                result[game.key] = (a, b)
    return result


def sample_series(path, targets):
    """Use the most complete alive-position snapshot in each 15-second bin."""
    snapshots = defaultdict(dict)
    dead = defaultdict(set)
    roster = {key: {pid for lineup in lineups for pid, _ in lineup.values()}
              for key, lineups in targets.items()}
    session = 0
    with zstandard.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if '"grid-started-feed"' not in line and not CLOCK.search(line):
                continue
            for event in json.loads(line).get("events", ()):
                if event["type"] == "grid-started-feed":
                    session += 1
                for game in (event.get("seriesState") or {}).get("games", ()):
                    key = (str(session or 1), str(game["id"]))
                    if key not in targets:
                        continue
                    second = (game.get("clock") or {}).get("currentSeconds")
                    if not isinstance(second, (int, float)) or not 240 <= second < 540:
                        continue
                    players = {str(p["id"]): p for t in game.get("teams", ()) for p in t.get("players", ())}
                    for pid, player in players.items():
                        if player.get("alive") is False:
                            dead[key].add(pid)
                        elif player.get("alive") is True:
                            dead[key].discard(pid)
                    sample = {}
                    for pid, player in players.items():
                        pos = player.get("position") or {}
                        x, y = pos.get("x"), pos.get("y")
                        gold = player.get("totalMoneyEarned")
                        if (pid in roster[key] and pid not in dead[key]
                                and all(isinstance(v, (int, float)) for v in (x, y, gold))):
                            if 2800 < x + y < 27200:
                                sample[pid] = (x, y, gold)
                    bucket = int(second) // 15
                    previous = snapshots[key].get(bucket)
                    quality = len(sample), second
                    if previous is None or quality >= previous[0]:
                        snapshots[key][bucket] = quality, sample
    observations = []
    for key, bins in snapshots.items():
        a, b = targets[key]
        for own, rival in ((a, b), (b, a)):
            jg = own["Jungle"][0]
            for role in ("Top", "Mid", "Bot"):
                pid, cid = own[role]
                other_pid, other_cid = rival[role]
                close, gold = [], []
                for bucket, (_, snap) in sorted(bins.items()):
                    if not {pid, jg, other_pid} <= snap.keys():
                        continue
                    x, y, earned = snap[pid]
                    jx, jy, _ = snap[jg]
                    close.append((x - jx) ** 2 + (y - jy) ** 2 <= 2000 ** 2)
                    if bucket >= 32:
                        gold.append(earned - snap[other_pid][2])
                if len(close) >= 8 and len(gold) >= 2 and mean(close) <= .20:
                    observations.append((role, cid, other_cid, mean(gold)))
    return observations


def build(root, database, catalog, sample_count):
    games = [game for series in read_results(root, database, catalog) for game in series]
    return build_from_games(root, database, catalog, sample_count, games)


def build_from_games(root, database, catalog, sample_count, games):
    assignments = resolve_rosters(games, catalog)
    archive, teams, patches = defaultdict(Counter), defaultdict(lambda: defaultdict(Counter)), defaultdict(
        lambda: defaultdict(Counter))
    targets = defaultdict(dict)
    for game in sorted(games, key=lambda item: item.day, reverse=True):
        roles = assignments.get(game.key)
        if not roles:
            continue
        series, session, gid = game.key.split(":")
        for team, lineup in zip((game.a, game.b), roles):
            for role, (_, cid) in lineup.items():
                archive[cid][role] += 1
                teams[team][cid][role] += 1
                patches[game.patch][cid][role] += 1
        if series in targets or len(targets) < sample_count:
            targets[series][session, gid] = roles
    files = []
    for row in csv_rows(root / "lol/series.csv"):
        key = row["series_id"]
        if key in targets:
            path = (root / row["file"]).resolve()
            if path.is_relative_to((root / "lol").resolve()) and path.is_file():
                files.append((path, targets[key]))
    low_support = defaultdict(lambda: [0.0, 0, 0])
    with ThreadPoolExecutor(max_workers=4) as pool:
        for observations in pool.map(lambda job: sample_series(*job), files):
            for role, cid, _, gold in observations:
                row = low_support[f"{role}|{cid}"]
                row[0] += gold
                row[1] += 1
                row[2] += int(gold >= -350)
    return {"version": 1, "database": grid_database_signature(database), "resolved": len(assignments),
            "games": len(games), "telemetrySeries": len(files), "archive": archive,
            "teams": teams, "patches": patches, "lowSupport": low_support}


def load_roles(path, database):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] == 1 and data["database"] == grid_database_signature(database):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid_root", type=Path)
    parser.add_argument("--sample-series", type=int, default=60)
    args = parser.parse_args()
    if args.sample_series < 0:
        parser.error("--sample-series must be nonnegative.")
    data = build(args.grid_root, GRID_DB, Catalog(RUNTIME / "champions.json"), args.sample_series)
    save_json(RUNTIME / LANE_FILE, data)
    print(f"Resolved {data['resolved']}/{data['games']} GRID games. "
          f"Sampled {data['telemetrySeries']} series for {len(data['lowSupport'])} champion-role profiles.")


if __name__ == "__main__":
    main()
