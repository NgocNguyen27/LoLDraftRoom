"""Build local outcome and near-15-minute gold summaries from the GRID archive."""

import argparse
from collections import defaultdict
from itertools import combinations, product
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import zstandard

from champions import Catalog, ROLES
from evaluate_draft import read_results
from history import GRID_DB, RUNTIME, csv_rows
from match_model import grid_database_signature

SCOUT_FILE = "grid-scouting.json"
SCOUT_VERSION = 3
LANE_CLOCK = re.compile(r'"currentSeconds"\s*:\s*(?:88[0-9]|89[0-9]|90[0-9]|91[0-9]|920)(?=[,}\s.])')
LANING_ROLES = frozenset(("Top", "Mid", "Bot"))
DUO_ROLES = {"Bot–Support": ("Bot", "Support"), "Mid–Jungle": ("Mid", "Jungle")}


def ordered_pair(a, b):
    return "|".join(sorted((a, b)))


def fixed_roles(picks, catalog, wanted=LANING_ROLES):
    """Find champions assigned the same role across every complete assignment."""
    roles = [catalog.by_id.get(cid, {}).get("roles", ()) for cid in picks]
    assignments = [row for row in product(*roles) if set(row) == set(ROLES)]
    if not assignments:
        return {}
    return {possible[0]: cid for cid, possible in zip(picks, zip(*assignments))
            if len(set(possible)) == 1 and possible[0] in wanted}


def gold_snapshots(path, wanted):
    """Read only complete earned-gold samples within 20 seconds of minute 15."""
    closest = {}
    session = 0
    with zstandard.open(path, "rt", encoding="utf-8") as lines:
        for line in lines:
            if "grid-started-feed" not in line and not LANE_CLOCK.search(line):
                continue
            for event in json.loads(line).get("events", ()):
                if event["type"] == "grid-started-feed":
                    session += 1
                for game in (event.get("seriesState") or {}).get("games", ()):
                    key = str(session or 1), str(game["id"])
                    if key not in wanted:
                        continue
                    second = (game.get("clock") or {}).get("currentSeconds")
                    if not isinstance(second, (int, float)) or not 880 <= second <= 920:
                        continue
                    distance = abs(900 - second)
                    if key in closest and distance >= closest[key][0]:
                        continue
                    gold = {str(player["id"]): player["totalMoneyEarned"]
                            for team in game.get("teams", ())
                            for player in team.get("players", ())
                            if isinstance(player.get("totalMoneyEarned"), (int, float))
                            and player["totalMoneyEarned"] > 0}
                    if wanted[key] <= gold.keys():
                        closest[key] = distance, gold
    return closest


def lane_summary(root, games, catalog):
    targets = defaultdict(dict)
    for game in games:
        a, b = fixed_roles(game.picks_a, catalog), fixed_roles(game.picks_b, catalog)
        roles = a.keys() & b.keys()
        if roles:
            series, session, gid = game.key.split(":", 2)
            targets[series][session, gid] = (game, [(role, a[role], b[role]) for role in sorted(roles)])
    stats = defaultdict(lambda: [0, 0])
    covered = 0
    for row in csv_rows(root / "lol/series.csv"):
        series = targets.get(row["series_id"])
        if not series:
            continue
        path = (root / row["file"]).resolve()
        if not path.is_relative_to((root / "lol").resolve()) or not path.is_file():
            continue
        wanted = {key: {pid for pid, _ in game.lineup_a + game.lineup_b}
                  for key, (game, _) in series.items()}
        for key, (_, gold) in gold_snapshots(path, wanted).items():
            covered += 1
            game, pairs = series[key]
            a = {cid: pid for pid, cid in game.lineup_a}
            b = {cid: pid for pid, cid in game.lineup_b}
            for role, own, rival in pairs:
                diff = gold[a[own]] - gold[b[rival]]
                record = stats[f"{role}|{ordered_pair(own, rival)}"]
                record[0] += diff if own < rival else -diff
                record[1] += 1
    return stats, covered


def outcome_summary(games, data=None):
    if data is None:
        data = {"totals": defaultdict(lambda: [0, 0]),
                "picks": defaultdict(lambda: defaultdict(lambda: [0, 0])),
                "pairs": defaultdict(lambda: defaultdict(lambda: [0, 0])),
                "versus": defaultdict(lambda: [0, 0])}
    totals, picks, pairs, versus = (data[key] for key in ("totals", "picks", "pairs", "versus"))

    def visit(record, result):
        record[0] += result
        record[1] += 1

    for game in games:
        for team, champs, winner in ((game.a, game.picks_a, game.winner_a),
                                     (game.b, game.picks_b, 1 - game.winner_a)):
            for scope in ("*", team):
                visit(totals[scope], winner)
                for cid in champs:
                    visit(picks[scope][cid], winner)
                for a, b in combinations(champs, 2):
                    visit(pairs[scope][ordered_pair(a, b)], winner)
        for a in game.picks_a:
            for b in game.picks_b:
                visit(versus[ordered_pair(a, b)], game.winner_a if a < b else 1 - game.winner_a)
    return data


def duo_summary(games, catalog, data=None, assignments=None):
    if data is None:
        data = {
            kind: {"lineups": defaultdict(int),
                   "pairs": defaultdict(lambda: defaultdict(lambda: [0, 0])),
                   "members": defaultdict(lambda: defaultdict(lambda: [0, 0]))}
            for kind in DUO_ROLES
        }
    if assignments is None:
        assignments = {}
    for game in games:
        for team, picks, winner in ((game.a, game.picks_a, game.winner_a),
                                    (game.b, game.picks_b, 1 - game.winner_a)):
            key = tuple(sorted(picks))
            if key not in assignments:
                assignments[key] = fixed_roles(key, catalog, ROLES)
            roles = assignments[key]
            for kind, (role_a, role_b) in DUO_ROLES.items():
                if role_a not in roles or role_b not in roles:
                    continue
                a, b = roles[role_a], roles[role_b]
                group = data[kind]
                for scope in ("*", team):
                    group["lineups"][scope] += 1
                    for record in (group["pairs"][scope][f"{a}|{b}"],
                                   group["members"][scope][f"{role_a}|{a}"],
                                   group["members"][scope][f"{role_b}|{b}"]):
                        record[0] += winner
                        record[1] += 1
    return data


def load_scouting(path, database):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] in (2, SCOUT_VERSION) and data["database_sha256"] == grid_database_signature(database):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid_root", type=Path)
    parser.add_argument("--reuse-lane", action="store_true", help="Reuse lane telemetry from the same database import.")
    args = parser.parse_args()
    catalog = Catalog(RUNTIME / "champions.json")
    rows = read_results(args.grid_root, GRID_DB, catalog)
    games = [game for series in rows for game in series
             if len(set(game.picks_a + game.picks_b)) == 10 and len(game.picks_a) == len(game.picks_b) == 5]
    if not games:
        parser.error("No validated games with two complete lineups.")
    data = outcome_summary(games)
    data["duos"] = duo_summary(games, catalog)
    cached = load_scouting(RUNTIME / SCOUT_FILE, GRID_DB) if args.reuse_lane else None
    if cached and "lane" in cached and "lane_games" in cached:
        data["lane"], covered = cached["lane"], cached["lane_games"]
    else:
        print(f"Summarized picks and outcomes for {len(games)} games. Reading local lane telemetry.", flush=True)
        data["lane"], covered = lane_summary(args.grid_root, games, catalog)
    data.update(version=SCOUT_VERSION, database_sha256=grid_database_signature(GRID_DB), games=len(games),
                lane_games=covered, through=max(game.day for game in games))
    with NamedTemporaryFile("w", encoding="utf-8", dir=RUNTIME, suffix=".tmp", delete=False) as output:
        staged = Path(output.name)
        json.dump(data, output, separators=(",", ":"))
    staged.replace(RUNTIME / SCOUT_FILE)
    print(f"Built local scouting from {len(games)} games, including {covered} with inferred lane gold.")
    for kind, group in data["duos"].items():
        print(f"{kind}: {len(group['pairs']['*'])} pairs in {group['lineups']['*']} role-resolved team drafts.")


if __name__ == "__main__":
    main()

