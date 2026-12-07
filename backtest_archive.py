"""Read the local draft-order and time-stamped lane observations for offline replay."""

from collections import defaultdict
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import zstandard

from grid_scouting import LANE_CLOCK, fixed_roles
from history import GRID_DB, RUNTIME, csv_rows
from match_model import grid_database_signature

CACHE = RUNTIME / "grid-draft-replay.json"
VERSION = 1
BOUNDARY = re.compile(r'"(?:grid-started-feed|grid-ended-feed|series-ended-game)"')


def scan_series(path, series, metadata, catalog):
    drafts, best_gold = {}, {}
    game_ids = {tuple(game.key.split(":", 2)[1:]): game for game in series}
    lineups = {}
    for key, game in game_ids.items():
        roles_a, roles_b = fixed_roles(game.picks_a, catalog), fixed_roles(game.picks_b, catalog)
        ids = {cid: pid for pid, cid in game.lineup_a + game.lineup_b}
        lineups[key] = [(role, roles_a[role], roles_b[role], ids[roles_a[role]], ids[roles_b[role]])
                        for role in sorted(roles_a.keys() & roles_b.keys())]
    session = 0
    with zstandard.open(path, "rt", encoding="utf-8") as lines:
        for line in lines:
            if not BOUNDARY.search(line) and not LANE_CLOCK.search(line):
                continue
            for event in json.loads(line).get("events", ()):
                if event["type"] == "grid-started-feed":
                    session += 1
                state = event.get("seriesState") or {}
                for observation in state.get("games", ()):
                    key = (str(session or 1), str(observation["id"]))
                    if key not in game_ids:
                        continue
                    game = game_ids[key]
                    actions = observation.get("draftActions", ())
                    format_value = state.get("format", "")
                    if observation.get("finished") and len(actions) == 20 and format_value in (
                            "best-of-1", "best-of-3", "best-of-5"):
                        teams = metadata[game.key]
                        picks = [(entry.get("type"), teams.get(str(entry.get("drafter", {}).get("id"))),
                                  catalog.resolve(entry.get("draftable", {}).get("name", "")))
                                 for entry in sorted(actions, key=lambda entry: entry["sequenceNumber"])]
                        if all(side and cid and kind in ("pick", "ban") for kind, side, cid in picks):
                            drafts[game.key] = [int(format_value[-1]), picks]
                    second = (observation.get("clock") or {}).get("currentSeconds")
                    if not lineups[key] or not isinstance(second, (float, int)) or not 880 <= second <= 920:
                        continue
                    distance = abs(second - 900)
                    if key in best_gold and distance >= best_gold[key][0]:
                        continue
                    gold = {str(p["id"]): p["totalMoneyEarned"] for team in observation.get("teams", ())
                            for p in team.get("players", ()) if isinstance(p.get("totalMoneyEarned"), (int, float))
                            and p["totalMoneyEarned"] > 0}
                    if not {pid for pid, _ in game.lineup_a + game.lineup_b} <= gold.keys():
                        continue
                    best_gold[key] = distance, [(role, a, b, gold[pa] - gold[pb])
                                                for role, a, b, pa, pb in lineups[key]]
    return drafts, {game_ids[key].key: values for key, (_, values) in best_gold.items()}


def archive(root, grouped, catalog, refresh=False):
    signature = grid_database_signature(GRID_DB)
    if not refresh and CACHE.is_file():
        data = json.loads(CACHE.read_text(encoding="utf-8"))
        if data["version"] == VERSION and data["database_sha256"] == signature:
            return data
    indexed = {group[0].key.split(":", 1)[0]: group for group in grouped}
    metadata = {}
    for row in csv_rows(root / "meta/games.csv"):
        if row["title"] == "lol":
            key = f'{row["series_id"]}:{row["session"]}:{row["game_id"]}'
            sides = {"blue": "blue", "red": "red", "blueSide": "blue", "redSide": "red"}
            metadata[key] = {row[f"team{i}_id"]: sides.get(row[f"team{i}_side"]) for i in (1, 2)}
    order, lane = {}, {}
    for item in csv_rows(root / "lol/series.csv"):
        series = indexed.get(item["series_id"])
        if not series:
            continue
        feed = (root / item["file"]).resolve()
        if not feed.is_relative_to((root / "lol").resolve()) or not feed.is_file():
            continue
        picks, gold = scan_series(feed, series, metadata, catalog)
        order.update(picks)
        lane.update(gold)
    data = {"version": VERSION, "database_sha256": signature, "drafts": order, "lane": lane}
    with NamedTemporaryFile("w", encoding="utf-8", dir=RUNTIME, delete=False, suffix=".tmp") as target:
        staged = Path(target.name)
        json.dump(data, target, separators=(",", ":"))
    staged.replace(CACHE)
    return data

