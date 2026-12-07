"""Local league history. GRID datasets remain in their own checkout."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
import io
import json
from pathlib import Path
import random
import re
import sqlite3

from champions import normalize

RUNTIME = Path(__file__).resolve().parent / ".draft-room"
GRID_DB = RUNTIME / "grid.sqlite3"
DRAFT_FEED_EVENTS = frozenset((
    "grid-started-feed", "series-started-game", "series-!started-game", "series-ended-game",
    "team-banned-character", "team-!banned-character",
))
DRAFT_FEED_EVENT_IN_LINE = re.compile("|".join(re.escape(json.dumps(kind)) for kind in DRAFT_FEED_EVENTS))
SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id TEXT PRIMARY KEY, series TEXT NOT NULL, played TEXT NOT NULL, number INTEGER NOT NULL,
    patch TEXT NOT NULL, team1 TEXT NOT NULL COLLATE NOCASE, side1 TEXT,
    team2 TEXT NOT NULL COLLATE NOCASE, side2 TEXT, ban_feed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS moves (
    game TEXT NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    team TEXT NOT NULL COLLATE NOCASE, kind TEXT NOT NULL, champion TEXT NOT NULL,
    PRIMARY KEY (game, team, kind, champion)
);
CREATE INDEX IF NOT EXISTS games_team1 ON games (team1, played);
CREATE INDEX IF NOT EXISTS games_team2 ON games (team2, played);
"""


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    return db


def demo_db():
    db = connect(":memory:")
    rng = random.Random(24)
    pools = {
        "Cloud9 Kia": ["Aatrox Jax Renekton Ornn", "Vi Sejuani XinZhao Wukong", "Orianna Ahri Taliyah Azir",
                       "Jinx Xayah Ezreal Kaisa", "Rakan Rell Nautilus Lulu"],
        "FlyQuest": ["Gnar Renekton Rumble Ornn", "Sejuani Sejuani Vi XinZhao", "Azir Azir Ahri Orianna",
                     "Kaisa Kaisa Kalista Xayah", "Rell Nautilus Rakan Renata"],
        "Team Liquid Alienware": ["Jax Ksante Aatrox Gnar", "Vi Wukong LeeSin Sejuani", "Ahri Corki Orianna Taliyah",
                                  "Xayah Kaisa Varus Jinx", "Nautilus Rakan Rell Braum"],
        "LYON": ["Ambessa Gnar Kled Rumble", "Wukong Trundle Sejuani Vi", "Azir Orianna Viktor Ahri",
                 "Varus Kaisa Lucian Xayah", "Alistar Nautilus Rell Bard"],
    }
    names = list(pools)
    for i in range(48):
        a, b = rng.sample(names, 2)
        game = f"demo-{i + 1}"
        db.execute("INSERT INTO games VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (game, f"demo-series-{i // 3}", f"{i:04}", i % 3 + 1, "Example", a, "blue", b, "red", 1))
        occupied = set()
        for team in (a, b):
            for role in pools[team]:
                eligible = [cid for cid in role.split() if cid not in occupied]
                if eligible:
                    cid = rng.choice(eligible)
                    occupied.add(cid)
                    db.execute("INSERT INTO moves VALUES (?,?,?,?)", (game, team, "pick", cid))
        for team in (a, b):
            for cid in rng.sample(["Yone", "Kalista", "Azir", "Rumble", "Skarner", "Caitlyn",
                                   "Aurora", "Ksante", "Zeri", "Leblanc", "Ivern", "Gwen"], 5):
                if cid not in occupied:
                    occupied.add(cid)
                    db.execute("INSERT INTO moves VALUES (?,?,?,?)", (game, team, "ban", cid))
    return db


def status(path):
    if not path.is_file():
        return {"games": 0, "teams": []}
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='games'").fetchone():
            return {"games": 0, "teams": []}
        teams = db.execute("SELECT team1 FROM games UNION SELECT team2 FROM games ORDER BY 1").fetchall()
        return {"games": db.execute("SELECT count(*) FROM games").fetchone()[0], "teams": [r[0] for r in teams]}


def team_history(db, team, side, catalog, limit=36):
    games = db.execute(
        """SELECT * FROM games WHERE team1=? OR team2=? ORDER BY played DESC, number DESC LIMIT ?""",
        (team, team, limit * 2)).fetchall()
    matching = [game for game in games
                if (game["side1"] if game["team1"].casefold() == team.casefold() else game["side2"]) == side]
    use_side = len(matching) >= 8
    games = (matching if use_side else games)[:limit]
    result = {"games": len(games), "ban_games": sum(game["ban_feed"] for game in games),
              "side": side if use_side else None, "picks": Counter(), "bans": Counter()}
    if games:
        query = "SELECT * FROM moves WHERE team=? AND game IN (" + ",".join("?" for _ in games) + ")"
        for move in db.execute(query, (team, *[game["id"] for game in games])):
            cid = catalog.resolve(move["champion"]) or move["champion"]
            result["picks" if move["kind"] == "pick" else "bans"][cid] += 1
    return result


def analytics_history(state, catalog, path):
    config = state["config"]
    if config["source"] == "grid" and not status(path)["games"]:
        empty = {"games": 0, "ban_games": 0, "side": None, "picks": Counter(), "bans": Counter()}
        return empty, empty
    db = (sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
          if config["source"] == "grid" else demo_db())
    db.row_factory = sqlite3.Row
    try:
        from draft import other
        return (team_history(db, config["team"], config["side"], catalog),
                team_history(db, config["opponent"], other(config["side"]), catalog))
    finally:
        db.close()


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        yield from csv.DictReader(source)


def team_keys(root, selected):
    keys = {normalize(name) for name in selected}
    for row in csv_rows(root / "meta/teams.csv"):
        if row.get("title", "lol") != "lol":
            continue
        names = [row["name"], *row.get("other_names", "").split(";")]
        if keys.intersection(map(normalize, names)):
            keys.update(map(normalize, filter(None, names)))
    return keys


def read_bans(path, character_ids, game_ids, valid_sessions):
    from zstandard import ZstdDecompressor

    bans = defaultdict(list)
    session = 0
    current_game = None
    with path.open("rb") as source, ZstdDecompressor().stream_reader(source) as binary:
        for line in io.TextIOWrapper(binary, encoding="utf-8"):
            # Most telemetry lines contain no draft actions or game boundaries.
            if not DRAFT_FEED_EVENT_IN_LINE.search(line):
                continue
            envelope = json.loads(line)
            for event in envelope.get("events", []):
                kind = event.get("type", "")
                if kind not in DRAFT_FEED_EVENTS:
                    continue
                if kind == "grid-started-feed":
                    session += 1
                    current_game = None
                session_id = str(session or 1)
                if session_id not in valid_sessions:
                    continue
                target = event.get("target") or {}
                if kind == "series-started-game":
                    current_game = str(target.get("id", ""))
                    if current_game not in game_ids.get(session_id, set()):
                        candidates = [str(game["id"]) for game in (event.get("seriesState") or {}).get("games", [])
                                      if str(game.get("id")) in game_ids.get(session_id, set())
                                      and not game.get("finished")]
                        if len(candidates) == 1:
                            current_game = candidates[0]
                    continue
                if kind in ("series-!started-game", "series-ended-game"):
                    if kind == "series-!started-game" and current_game:
                        bans.pop((session_id, current_game), None)
                    current_game = None
                    continue
                game_ids_in_event = [str(game.get("id")) for game in
                                     (event.get("seriesState") or {}).get("games", [])
                                     if str(game.get("id")) in game_ids.get(session_id, set())]
                game = game_ids_in_event[0] if len(game_ids_in_event) == 1 else current_game
                if game not in game_ids.get(session_id, set()):
                    continue
                actor = event.get("actor") or {}
                cid = character_ids.get(str(target.get("id"))) or (target.get("state") or {}).get("name")
                if not (cid and actor.get("id")):
                    continue
                key = (str(actor["id"]), cid)
                found = bans[(session_id, game)]
                if kind == "team-banned-character":
                    found.append(key)
                elif key in found:
                    found.remove(key)
    return bans


def import_grid(root, db_path, selected, max_series):
    keys = team_keys(root, selected) if selected else set()
    index = [row for row in csv_rows(root / "lol/series.csv")
             if not keys or any(normalize(name) in keys for name in row["teams"].split(" vs "))]
    index.sort(key=lambda row: row["scheduled_start"], reverse=True)
    index = {row["series_id"]: row for row in (index[:max_series] if max_series else index)}
    if not index:
        raise ValueError("No selected series were found in the GRID index.")
    metadata = defaultdict(list)
    for row in csv_rows(root / "meta/games.csv"):
        if (row.get("title", "lol") == "lol" and row["series_id"] in index
                and row["session_valid"].lower() == "true" and row["finished"].lower() == "true"):
            metadata[row["series_id"]].append(row)
    rosters = defaultdict(list)
    for row in csv_rows(root / "meta/rosters.csv"):
        if row.get("title", "lol") == "lol" and row["series_id"] in metadata and row.get("character_name"):
            rosters[(row["series_id"], row["session"], row["game_id"])].append(row)
    characters = {row["character_id"]: row["name"] for row in csv_rows(root / "meta/characters.csv")
                  if row.get("title", "lol") == "lol"}
    aliases = {row["team_id"]: row["name"] for row in csv_rows(root / "meta/teams.csv")
               if row.get("title", "lol") == "lol"}
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = connect(db_path)
    count = 0
    ban_count = 0
    try:
        for series, games in metadata.items():
            game_ids = defaultdict(set)
            for row in games:
                game_ids[row["session"]].add(row["game_id"])
            feed = (root / index[series]["file"]).resolve()
            if not feed.is_relative_to((root / "lol").resolve()):
                raise ValueError("Invalid GRID feed path.")
            bans = read_bans(feed, characters, game_ids, set(game_ids)) if feed.is_file() else {}
            with db:
                db.execute("DELETE FROM games WHERE series=?", (series,))
                for row in games:
                    gid = f'{series}:{row["session"]}:{row["game_id"]}'
                    teams = {row[f"team{i}_id"]: aliases.get(row[f"team{i}_id"], row[f"team{i}_name"])
                             for i in (1, 2)}
                    draft_bans = [(teams[team], champ) for team, champ in bans.get((row["session"], row["game_id"]), [])
                                  if team in teams]
                    # Only include normally complete feed bans in frequency denominators.
                    has_bans = (len(draft_bans) == 10 and len(set(draft_bans)) == 10
                                and sorted(Counter(team for team, _ in draft_bans).values()) == [5, 5])
                    sides = {"blue": "blue", "red": "red", "blueSide": "blue", "redSide": "red"}
                    db.execute("INSERT INTO games VALUES (?,?,?,?,?,?,?,?,?,?)", (
                        gid, series, row["started_at"], int(row["game_number"]), row["patch"],
                        teams[row["team1_id"]], sides.get(row["team1_side"]),
                        teams[row["team2_id"]], sides.get(row["team2_side"]), int(has_bans)))
                    picks = rosters[(series, row["session"], row["game_id"])]
                    moves = [(gid, teams[r["team_id"]], "pick", r["character_name"])
                             for r in picks if r["team_id"] in teams]
                    if has_bans:
                        moves += [(gid, team, "ban", champ) for team, champ in draft_bans]
                    db.executemany("INSERT OR IGNORE INTO moves VALUES (?,?,?,?)", moves)
                    count += 1
                    ban_count += has_bans
    finally:
        db.close()
    return count, ban_count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Import a licensed local GRID starter data checkout.")
    parser.add_argument("root", type=Path)
    parser.add_argument("--team", action="append", default=[], help="Filter by team. May be repeated.")
    parser.add_argument("--max-series", type=int, default=40, help="Newest series limit. 0 selects all matches.")
    args = parser.parse_args()
    if args.max_series < 0:
        parser.error("--max-series must be nonnegative.")
    count, ban_count = import_grid(args.root.resolve(), GRID_DB, args.team, args.max_series)
    print(f"Imported {count} games ({ban_count} with complete ban logs) into {GRID_DB}.")
