"""Train and backtest Draft Room's estimates using authorized local GRID files."""

import argparse
from collections import Counter, defaultdict, deque
from contextlib import closing
from dataclasses import dataclass
import heapq
import json
from math import log
from pathlib import Path
from random import Random
import sqlite3
from tempfile import NamedTemporaryFile

from champions import Catalog
from draft_score import draft_factors
from history import GRID_DB, RUNTIME, csv_rows
from match_model import (BASE_KEYS, DRAFT_KEYS, MODEL_FILE, MODEL_VERSION,
                         draft_features, grid_database_signature,
                         sigmoid, strength_features, weighted_sum)


@dataclass(frozen=True)
class Game:
    day: str
    patch: str
    a: str
    b: str
    side_a: str
    side_b: str
    lineup_a: tuple
    lineup_b: tuple
    picks_a: tuple
    picks_b: tuple
    bans_a: tuple
    bans_b: tuple
    winner_a: int
    key: str = ""


def game_key(row):
    return f'{row["series_id"]}:{row["session"]}:{row["game_id"]}'


def read_results(root, database, catalog):
    results = {
        game_key(row): row
        for row in csv_rows(root / "meta/games.csv")
        if row["title"] == "lol" and row["session_valid"].lower() == "true"
        and row["finished"].lower() == "true" and row["winner_team_id"] in (row["team1_id"], row["team2_id"])
    }
    rosters = defaultdict(dict)
    for row in csv_rows(root / "meta/rosters.csv"):
        if (row["title"] == "lol" and row["participation_status"].lower() == "active"
                and row["player_id"] and row["character_name"]):
            rosters[game_key(row), row["team_id"]][row["player_id"]] = (
                catalog.resolve(row["character_name"]) or row["character_name"])
    grouped = defaultdict(list)
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        bans = defaultdict(list)
        for row in db.execute("SELECT game, team, champion FROM moves WHERE kind = 'ban'"):
            bans[row["game"], row["team"]].append(catalog.resolve(row["champion"]) or row["champion"])
        for row in db.execute("SELECT * FROM games ORDER BY played, number, id"):
            actual = results.get(row["id"])
            if actual is None or not row["played"]:
                continue
            a = rosters[row["id"], actual["team1_id"]]
            b = rosters[row["id"], actual["team2_id"]]
            grouped[row["series"]].append(Game(
                row["played"][:10], row["patch"], row["team1"].casefold(), row["team2"].casefold(),
                row["side1"], row["side2"], tuple(a.items()), tuple(b.items()), tuple(a.values()), tuple(b.values()),
                tuple(bans[row["id"], row["team1"]]), tuple(bans[row["id"], row["team2"]]),
                int(actual["winner_team_id"] == actual["team1_id"]), row["id"]))
    return list(grouped.values())


def as_history(records, side):
    same_side = [picks for played_side, picks in records if side and side == played_side]
    games = same_side if len(same_side) >= 8 else [picks for _, picks in records]
    games = games[:36]
    return {"games": len(games), "picks": Counter(cid for picks in games for cid in picks)}


class MatchHistory:
    def __init__(self):
        self.teams = defaultdict(lambda: 1500.0)
        self.players = {}
        self.team_picks = defaultdict(lambda: deque(maxlen=72))
        self.player_picks = defaultdict(lambda: deque(maxlen=45))
        self.lineups = {}
        self.lineup_days = {}
        self.form = defaultdict(lambda: [0.0, 0])
        self.form_by_patch = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
        self.latest_day = ""
        self.latest_patch = ""

    def profiles(self, lineup):
        return {pid: (len(self.player_picks[pid]), Counter(self.player_picks[pid])) for pid in lineup}

    def champion_features(self, patch):
        base = {cid: total / (n + 35) for cid, (total, n) in self.form.items()}
        recent = {cid: (total - n * base.get(cid, 0.0)) / (n + 20)
                  for cid, (total, n) in self.form_by_patch.get(patch, {}).items()}
        return base, recent

    def add_result(self, game, strength):
        residual = game.winner_a - sigmoid(strength["Team strength"])
        team_change = 20.0 * residual
        self.teams[game.a] += team_change
        self.teams[game.b] -= team_change
        player_change = 30.0 * (game.winner_a - sigmoid(strength["Roster strength"]))
        both_lineups = len(game.lineup_a) == len(game.lineup_b) == 5
        expected = sigmoid(.78 * strength["Team strength"] + .22 * strength["Roster strength"]
                           + .10 * strength["Map side"])
        for team, side, lineup, picks, sign in (
            (game.a, game.side_a, game.lineup_a, game.picks_a, 1),
            (game.b, game.side_b, game.lineup_b, game.picks_b, -1),
        ):
            if len(lineup) != 5:
                continue
            if game.day >= self.lineup_days.get(team, ""):
                self.lineup_days[team] = game.day
                self.lineups[team] = [pid for pid, _ in lineup]
            self.team_picks[team].appendleft((side, picks))
            for pid, cid in lineup:
                self.player_picks[pid].appendleft(cid)
                rating, count = self.players.get(pid, (1500.0, 0))
                if both_lineups:
                    self.players[pid] = (rating + sign * player_change, count + 1)
                result = sign * (game.winner_a - expected)
                for bucket in (self.form[cid], self.form_by_patch[game.patch][cid]):
                    bucket[0] += result
                    bucket[1] += 1
        if game.day >= self.latest_day:
            self.latest_day = game.day
            self.latest_patch = game.patch

    def snapshot(self):
        form, patch = self.champion_features(self.latest_patch)
        return {"teams": dict(self.teams), "players": self.players, "lineups": self.lineups,
                "profiles": self.profiles(self.player_picks), "champion_form": form, "patch_form": patch,
                "data_through": self.latest_day, "latest_patch": self.latest_patch}


def observations(grouped, catalog):
    history = MatchHistory()
    pending = []
    series_rows = []
    for index, series in enumerate(grouped):
        start = series[0].day
        # An overlapping series cannot supply outcomes or picks for this series.
        # The source has start times, so release its results only after its final UTC game day.
        while pending and pending[0][0] < start:
            _, _, completed = heapq.heappop(pending)
            for game, pregame in completed:
                history.add_result(game, pregame)
        known = []
        rows = []
        for game in series:
            lineup_a = tuple(pid for pid, _ in game.lineup_a)
            lineup_b = tuple(pid for pid, _ in game.lineup_b)
            strength = strength_features(game.a, game.b, game.side_a, lineup_a, lineup_b,
                                         history.teams, history.players)
            if (len(lineup_a) == len(lineup_b) == len(game.bans_a) == len(game.bans_b) == 5):
                factors = draft_factors(game.picks_a, game.picks_b, game.bans_a, game.bans_b,
                                        as_history(history.team_picks[game.a], game.side_a),
                                        as_history(history.team_picks[game.b], game.side_b), (), catalog)
                form, patch = history.champion_features(game.patch)
                draft = draft_features(factors, game.picks_a, game.picks_b, lineup_a, lineup_b,
                                       history.profiles(lineup_a + lineup_b), form, patch)
                rows.append(({**strength, **draft, "Old draft edge": sum(factors.values()) / 15.0}, game.winner_a))
            known.append((game, strength))
        heapq.heappush(pending, (series[-1].day, index, known))
        series_rows.append((index, rows))
    while pending:
        _, _, completed = heapq.heappop(pending)
        for game, pregame in completed:
            history.add_result(game, pregame)
    return series_rows, history.snapshot()


def fit(examples, keys, penalty):
    rows = [(tuple(row[key] for key in keys), result) for row, result in examples]
    weights = [0.0] * len(keys)
    # All features are team-A minus team-B. No intercept preserves symmetry.
    for _ in range(340):
        gradient = [0.0] * len(keys)
        for values, winner in rows:
            error = sigmoid(sum(w * x for w, x in zip(weights, values))) - winner
            for i, value in enumerate(values):
                gradient[i] += error * value
        for i in range(len(keys)):
            weights[i] -= .20 * (gradient[i] / len(rows) + penalty * weights[i])
    return dict(zip(keys, weights))


def predict(examples, weights):
    return [sigmoid(weighted_sum(weights, row)) for row, _ in examples]


def metrics(probs, outcomes):
    pairs = tuple(zip(probs, outcomes))
    size = len(pairs)
    return {"brier": sum((p - y) ** 2 for p, y in pairs) / size,
            "log_loss": -sum(y * log(p) + (1 - y) * log(1 - p) for p, y in pairs) / size,
            "accuracy": sum(int(p >= .5) == y for p, y in pairs) / size}


def fit_validated(train, validation, keys):
    outcomes = [winner for _, winner in validation]
    candidates = (.008, .03, .12, .5)
    best_penalty = min(candidates, key=lambda penalty: metrics(
        predict(validation, fit(train, keys, penalty)), outcomes)["log_loss"])
    return fit(train + validation, keys, best_penalty)


def paired_interval(series_ids, outcomes, baseline, candidate):
    losses = defaultdict(list)
    for series, y, before, after in zip(series_ids, outcomes, baseline, candidate):
        losses[series].append((before - y) ** 2 - (after - y) ** 2)
    groups = [(sum(rows), len(rows)) for rows in losses.values()]
    rng = Random(23)
    samples = []
    for _ in range(1000):
        selection = rng.choices(groups, k=len(groups))
        samples.append(sum(total for total, _ in selection) / sum(n for _, n in selection))
    samples.sort()
    return [samples[25], samples[974]]


def save_local_model(database, snapshot, models, metrics_by_model, draft_interval):
    path = RUNTIME / MODEL_FILE
    data = {**snapshot, "version": MODEL_VERSION, "database_sha256": grid_database_signature(database),
            "strength": models["Team, players and side"], "combined": models["Strength + learned draft"],
            "validation": {"models": metrics_by_model, "draft_interval": draft_interval,
                           "draft_supported": draft_interval[0] > 0.0}}
    with NamedTemporaryFile("w", encoding="utf-8", dir=RUNTIME, suffix=".tmp", delete=False) as out:
        staged = Path(out.name)
        json.dump(data, out, separators=(",", ":"))
    staged.replace(path)
    print(f"Saved local model to {path}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid_root", type=Path, help="Authorized GRID checkout matching the local import.")
    parser.add_argument("--database", type=Path, default=GRID_DB)
    parser.add_argument("--save-model", action="store_true", help="Save the evaluated model locally for Draft Room.")
    args = parser.parse_args()
    catalog = Catalog(RUNTIME / "champions.json")
    series = read_results(args.grid_root, args.database, catalog)
    by_series, snapshot = observations(series, catalog)
    train_end = int(len(by_series) * .60)
    test_start = int(len(by_series) * .75)
    train = [example for _, group in by_series[:train_end] for example in group]
    validation = [example for _, group in by_series[train_end:test_start] for example in group]
    held_out = [(i, example) for i, group in by_series[test_start:] for example in group]
    if not (train and validation and held_out):
        parser.error("The database needs complete drafts in training, validation and holdout series.")
    ids, test = zip(*held_out)
    outcomes = [winner for _, winner in test]
    definitions = {
        "Team and side": ("Team strength", "Map side"),
        "Team, players and side": BASE_KEYS,
        "Old draft only": ("Old draft edge",),
        "Learned draft only": DRAFT_KEYS,
        "Strength + old draft": BASE_KEYS + ("Old draft edge",),
        "Strength + learned draft": BASE_KEYS + DRAFT_KEYS,
    }
    print(f"Train: {len(train)} games · Validation: {len(validation)} games · "
          f"Holdout: {len(test)} later games in {len(set(ids))} series.")
    print("Model                            Brier    Log loss   Accuracy")
    models = {}
    predictions = {}
    results = {}
    for label, keys in definitions.items():
        models[label] = fit_validated(train, validation, keys)
        predictions[label] = predict(test, models[label])
        results[label] = metrics(predictions[label], outcomes)
        m = results[label]
        print(f"{label:<32} {m['brier']:.4f}   {m['log_loss']:.4f}     {m['accuracy']:.1%}")
    for before, after in (
        ("Team and side", "Team, players and side"),
        ("Team, players and side", "Strength + learned draft"),
        ("Strength + old draft", "Strength + learned draft"),
    ):
        interval = paired_interval(ids, outcomes, predictions[before], predictions[after])
        improvement = results[before]["brier"] - results[after]["brier"]
        print(f"{before} → {after}: Brier improvement {improvement:+.4f}, "
              f"95% series bootstrap [{interval[0]:+.4f}, {interval[1]:+.4f}].")
        if before == "Team, players and side":
            draft_interval = interval
    if args.save_model:
        save_local_model(args.database, snapshot, models, results, draft_interval)


if __name__ == "__main__":
    main()

