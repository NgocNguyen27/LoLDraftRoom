"""Replay observed GRID draft decisions with past-only scouting and evaluate ablations."""

import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
import heapq
from pathlib import Path
from random import Random

from draft_room.analysis.coach import complete_draft, legal_choices, projected_factors, ranked, score_balance, team_picks
from draft_room.analysis.draft_score import draft_factors
from draft_room.analysis.fearless_strategy import evaluate_fearless, future_games, pool_priority
from draft_room.analysis.match_model import BASE_KEYS, DRAFT_KEYS, GridMatchup, draft_features, strength_features
from draft_room.analysis.recommend_evidence import CATEGORIES, Scouting, evidence_points, scouting_points
from draft_room.artifacts import save_json
from draft_room.backtests.archive import archive
from draft_room.domain.champions import Catalog
from draft_room.domain.state import default_state, other, schedule
from draft_room.grid.evaluate import MatchHistory, fit_validated, metrics, observations, paired_interval, predict, read_results
from draft_room.grid.scouting import duo_summary, ordered_pair, outcome_summary
from draft_room.paths import GRID_DB, RUNTIME

FEARLESS = "Fearless"
FULL = "Full"
BASELINE = "Previous ranking"
POLICIES = {BASELINE: ((), False), FULL: (CATEGORIES, True),
            **{f"Without {key}": (tuple(category for category in CATEGORIES if category != key), True)
               for key in CATEGORIES},
            "Without Fearless": (CATEGORIES, False)}
WORKER_CATALOG = None


class History(MatchHistory):
    def __init__(self, lane, duo_catalog=None):
        super().__init__()
        self.scouting = outcome_summary(())
        self.duo_catalog = duo_catalog
        self.duo_assignments = {}
        if duo_catalog:
            self.scouting["duos"] = duo_summary((), duo_catalog)
        self.scouting["lane"] = defaultdict(lambda: [0, 0])
        self.recent = defaultdict(lambda: deque(maxlen=72))
        self.lane = lane

    def strength_at(self, game):
        a = tuple(pid for pid, _ in game.lineup_a)
        b = tuple(pid for pid, _ in game.lineup_b)
        return strength_features(game.a, game.b, game.side_a, a, b, self.teams, self.players)

    def release(self, rows):
        for game, strength in rows:
            super().add_result(game, strength)
            if len(game.picks_a) != 5 or len(game.picks_b) != 5 or len(set(game.picks_a + game.picks_b)) != 10:
                continue
            outcome_summary((game,), self.scouting)
            if self.duo_catalog:
                duo_summary((game,), self.duo_catalog, self.scouting["duos"], self.duo_assignments)
            self.recent[game.a].appendleft((game.side_a, game.picks_a, game.bans_a))
            self.recent[game.b].appendleft((game.side_b, game.picks_b, game.bans_b))
            for role, a, b, gold in self.lane.get(game.key, ()):
                stat = self.scouting["lane"][f"{role}|{ordered_pair(a, b)}"]
                stat[0] += gold if a < b else -gold
                stat[1] += 1

    def sample(self, team, side):
        all_games = self.recent[team]
        on_side = [row for row in all_games if row[0] == side]
        records = list(on_side if len(on_side) >= 8 else all_games)[:36]
        bans = [b for _, _, b in records if len(b) == 5]
        return {"games": len(records), "ban_games": len(bans),
                "picks": Counter(cid for _, picks, _ in records for cid in picks),
                "bans": Counter(cid for b in bans for cid in b)}

    def lineup_model(self, game, combined):
        lineups = {team: self.lineups.get(team, []) for team in (game.a, game.b)}
        form, patch = self.champion_features(game.patch)
        return {"lineups": lineups, "teams": {t: self.teams[t] for t in lineups},
                "players": {pid: self.players[pid] for lineup in lineups.values() for pid in lineup if pid in self.players},
                "profiles": self.profiles(pid for lineup in lineups.values() for pid in lineup),
                "champion_form": form, "patch_form": patch, "combined": combined}


def recorded_board(game, saved, previous):
    if not saved or {game.side_a, game.side_b} != {"blue", "red"}:
        return None
    best_of, moves = saved
    if len({move[2] for move in moves}) != 20:
        return None
    first = moves[0][1]
    turns = schedule(first)
    if any((kind, side) != (turn["kind"], turn["side"]) for (kind, side, _), turn in zip(moves, turns)):
        return None
    picks = {side: {cid for kind, drafter, cid in moves if kind == "pick" and side == drafter}
             for side in (game.side_a, game.side_b)}
    if picks[game.side_a] != set(game.picks_a) or picks[game.side_b] != set(game.picks_b):
        return None
    # Riot extended Full Fearless to the archived leagues from their 2025
    # second split (the earliest in this archive starts on March 29).
    # Exclude incompatible continuations without inspecting later games.
    fearless = game.day >= "2025-03-29" and best_of > 1
    if previous is None:
        return None
    prior_picks = {move["id"] for entry in previous for move in entry["actions"] if move["kind"] == "pick"}
    if fearless and prior_picks.intersection(cid for _, _, cid in moves):
        return None
    actions = [{**turn, "id": cid} for turn, (_, _, cid) in zip(turns, moves)]
    return best_of, first, fearless, actions


def state_for(game, board, previous, side):
    best_of, first, fearless, _ = board
    a = side == game.side_a
    state = default_state()
    state["config"].update(team=game.a if a else game.b, opponent=game.b if a else game.a, source="grid",
                           side=side, first=first, format=best_of, fearless=fearless)
    # Riot 26.13 (GRID 16.13) introduced the only new champion during this holdout.
    patch = game.patch.removeprefix("26.") if game.patch.startswith("26.") else game.patch.removeprefix("16.")
    if game.day < "2026-06-24" or (patch.split(".")[0].isdigit() and int(patch.split(".")[0]) < 13):
        state["config"]["disabled"] = ["Locke"]
    state["games"] = [{**entry, "winner": "us" if entry["winner_a"] == a else "them"} for entry in previous]
    return state


def ordered_ranks(actual, masks, projections):
    result = {}
    for name, candidates in masks.items():
        ordered = sorted(candidates, key=lambda row: (projections[row[0]][0] is None,
                         -round((projections[row[0]][0] or 0) + row[1] +
                                (projections[row[0]][1] if POLICIES[name][1] else 0), 3),
                         -row[2], row[3]))
        ids = [row[0] for row in ordered]
        result[name] = ids.index(actual) + 1 if actual in ids else 0
    return result


def initialize_worker():
    global WORKER_CATALOG
    WORKER_CATALOG = Catalog(RUNTIME / "champions.json")


def replay_task(task):
    series, board, candidates, home, enemy, model, actual, kind, lane_available = task
    catalog = WORKER_CATALOG
    config = board["config"]
    matchup = GridMatchup(model, config["team"], config["opponent"], config["side"])
    factors, full, locks = projected_factors(board, catalog, home, enemy, matchup)
    score = score_balance(factors, matchup)["ours"]
    future = future_games(board)
    projections = {}
    for cid in sorted({row[0] for rows in candidates.values() for row in rows}):
        changed = complete_draft(board, catalog, home, enemy, until=len(board["actions"]) + 1, forced=cid)
        after, complete, new_locks = projected_factors(changed, catalog, home, enemy, matchup)
        if not (full and complete):
            projections[cid] = None, 0
            continue
        swing = round(score_balance(after, matchup)["ours"] - score, 1)
        fear = evidence_points(evaluate_fearless(cid, kind, catalog, (), home, enemy, locks, new_locks, future))
        projections[cid] = swing, fear
    ranks = ordered_ranks(actual, candidates, projections)
    return series, kind, bool(future[0]), lane_available, ranks


def task_for(index, state, actual, kind, home, enemy, scouting, model, catalog):
    side = state["config"]["side"]
    candidates = ranked(kind, legal_choices(state, catalog), team_picks(state, side), team_picks(state, other(side)),
                        home, enemy, (), catalog, limit=None, scouting=scouting, include_all=True)
    masks = {}
    for name, (categories, _) in POLICIES.items():
        scores = [(row["id"], scouting_points(row["scoutingReasons"], categories), row["score"], row["reasons"])
                  for row in candidates]
        options = [(cid, scout, base + 24 * scout, catalog.name(cid)) for cid, scout, base, reasons in scores
                   if reasons or scout]
        masks[name] = sorted(options, key=lambda entry: (-entry[2], entry[3]))[:12]
    shortlisted = {r[0] for m in masks.values() for r in m}
    lane = any(row["id"] in shortlisted and scouting_points(row["scoutingReasons"], (CATEGORIES[3],))
               for row in candidates)
    return index, state, masks, home, enemy, model, actual, kind, lane


def outcome_features(game, board, prior, history, samples, catalog):
    home, enemy = samples[game.side_a]
    shape = draft_factors(game.picks_a, game.picks_b, game.bans_a, game.bans_b, home, enemy, (), catalog)
    line_a = tuple(pid for pid, _ in game.lineup_a)
    line_b = tuple(pid for pid, _ in game.lineup_b)
    form, patch = history.champion_features(game.patch)
    draft = draft_features(shape, game.picks_a, game.picks_b, line_a, line_b,
                           history.profiles(line_a + line_b), form, patch)
    values = {key: 0.0 for key in CATEGORIES + (FEARLESS,)}
    # Compare the evidence attached to actions actually taken. No outcome from
    # this game or gold recorded during it enters the scouting table.
    partial = {side: [] for side in samples}
    unavailable = {move["id"] for entry in prior for move in entry["actions"] if move["kind"] == "pick"} if board[2] else set()
    values[FEARLESS] = sum(pool_priority(cid, home, enemy) for cid in unavailable)
    scouts = {side: Scouting(history.scouting, state_for(game, board, prior, side)["config"], catalog)
              for side in samples}
    restrictions = state_for(game, board, prior, game.side_a)["config"]["disabled"]
    pool = set(catalog.by_id) - unavailable - set(restrictions)
    for move in board[3]:
        a, cid, kind = move["side"], move["id"], move["kind"]
        b = other(a)
        signals = scouts[a].evaluate(cid, kind, partial[a], partial[b], sorted(pool))
        for signal in signals:
            if signal.get("category") in values:
                values[signal["category"]] += signal["points"] if a == game.side_a else -signal["points"]
        pool.discard(cid)
        if kind == "pick":
            partial[a].append(cid)
    return {**history.strength_at(game), **draft, **{key: val / 3 for key, val in values.items()}}



def sampled_slots(candidate_games, rng):
    # Keep the original benchmark sampling stable.
    game, board, prior = rng.choice(candidate_games)
    phases = dict.fromkeys(move["phase"] for move in board[3])
    for phase in phases:
        slot = rng.choice([i for i, move in enumerate(board[3]) if move["phase"] == phase])
        yield game, board, prior, slot


def prepare(grouped, archive_data, catalog, combined, start, *, stop=None,
            build_job=task_for, include_outcomes=True, include_duos=False, select_slots=sampled_slots):
    history = History(archive_data["lane"], catalog if include_duos else None)
    delayed = []
    examples = []
    jobs = []
    era_games = Counter()
    rng = Random(723)
    for index, series in enumerate(grouped[:stop]):
        day = series[0].day
        while delayed and delayed[0][0] < day:
            _, _, completed = heapq.heappop(delayed)
            history.release(completed)
        previous = []
        historical = []
        candidate_games = []
        for game in series:
            historical.append((game, history.strength_at(game)))
            if index >= start:
                era_games["imported"] += 1
            board = recorded_board(game, archive_data["drafts"].get(game.key), previous)
            if board is None:
                previous = None
                continue
            if index >= start:
                era_games["replayed"] += 1
                candidate_games.append((game, board, list(previous)))
            samples = {}
            for side, home, enemy in ((game.side_a, game.a, game.b), (game.side_b, game.b, game.a)):
                samples[side] = history.sample(home, side), history.sample(enemy, other(side))
            if include_outcomes and len(game.bans_a) == len(game.bans_b) == 5:
                features = outcome_features(game, board, previous, history, samples, catalog)
                examples.append((index, features, game.winner_a, bool(previous and board[2])))
            previous.append({"actions": board[3], "winner_a": bool(game.winner_a),
                             "side": game.side_a, "first": board[1]})

        if candidate_games:
            models = {}
            for game, board, prior, slot in select_slots(candidate_games, rng):
                if game.key not in models:
                    models[game.key] = history.lineup_model(game, combined)
                actual = board[3][slot]
                state = state_for(game, board, prior, actual["side"])
                state["historicalPatch"] = game.patch
                state["historicalGame"] = game.key
                state["actions"] = board[3][:slot]
                config = state["config"]
                home = history.sample(config["team"], config["side"])
                enemy = history.sample(config["opponent"], other(config["side"]))
                scouting = Scouting(history.scouting, config, catalog)
                jobs.append(build_job(index, state, actual["id"], actual["kind"], home, enemy, scouting,
                                      models[game.key], catalog))
        heapq.heappush(delayed, (series[-1].day, index, historical))
    return examples, jobs, dict(era_games)


def replay_summary(results):
    summary = {}
    tests = [("All", lambda row: True), ("Pick", lambda row: row[1] == "pick"),
             ("Ban", lambda row: row[1] == "ban"), ("Lane signal available", lambda row: row[3]),
             ("Later Fearless game possible", lambda row: row[2])]
    for label, eligible in tests:
        rows = [row for row in results if eligible(row)]
        if not rows:
            continue
        ids = [row[0] for row in rows]
        rank = {name: [row[4][name] for row in rows] for name in POLICIES}
        hits = {name: [int(0 < r <= 3) for r in values] for name, values in rank.items()}
        table = {}
        for name, values in rank.items():
            table[name] = {"top1": sum(r == 1 for r in values) / len(rows),
                           "top3": sum(hits[name]) / len(rows),
                           "mrr": sum(1 / r for r in values if r) / len(rows),
                           "vs_full_top3_ci": paired_interval(ids, [1] * len(ids), hits[name], hits[FULL])}
        summary[label] = {"decisions": len(rows), "series": len(set(ids)), "ranking": table}
    return summary


def forecast_summary(examples, train_end, test_start):
    train = [(row, y) for i, row, y, _ in examples if i < train_end]
    validation = [(row, y) for i, row, y, _ in examples if train_end <= i < test_start]
    holdout = [(i, row, y, later) for i, row, y, later in examples if i >= test_start]
    extra = CATEGORIES + (FEARLESS,)
    base = BASE_KEYS + DRAFT_KEYS
    definitions = {"Previous draft model": base, "With all new evidence": base + extra,
                   **{f"Without {key}": base + tuple(k for k in extra if k != key) for key in extra}}
    models = {name: fit_validated(train, validation, keys) for name, keys in definitions.items()}
    summary = {}
    tests = (("All", lambda row, later: True), ("Lane observed in earlier drafts", lambda row, later: bool(row["Lane gold"])),
             ("Later Fearless game", lambda row, later: later))
    for label, eligible in tests:
        rows = [(i, row, y) for i, row, y, later in holdout if eligible(row, later)]
        if not rows:
            continue
        ids = [row[0] for row in rows]
        outcomes = [row[2] for row in rows]
        probabilities = {name: predict([(row, y) for _, row, y in rows], model) for name, model in models.items()}
        stats = {name: {**metrics(probs, outcomes),
                        "vs_full_brier_ci": paired_interval(ids, outcomes, probs, probabilities["With all new evidence"])}
                 for name, probs in probabilities.items()}
        summary[label] = {"games": len(rows), "series": len(set(ids)), "metrics": stats}
    return summary


def print_summary(ranking, forecast):
    all_rows = ranking["All"]
    print(f"\nChronological policy replay: {all_rows['decisions']} decisions across {all_rows['series']} series")
    print("Ranking                     Top 1    Top 3    MRR      Full minus row (Top 3, 95% CI)")
    for name, stats in all_rows["ranking"].items():
        lo, hi = stats["vs_full_top3_ci"]
        print(f"{name:<27} {stats['top1']:>6.1%}   {stats['top3']:>6.1%}   {stats['mrr']:.3f}    [{lo:+.1%}, {hi:+.1%}]")
    for label, without in (("Lane signal available", "Without Lane gold"), ("Later Fearless game possible", "Without Fearless")):
        if label in ranking:
            rows = ranking[label]
            full, partial = rows["ranking"][FULL], rows["ranking"][without]
            lo, hi = partial["vs_full_top3_ci"]
            print(f"{label}: {rows['decisions']} decisions, Top 3 {partial['top3']:.1%} → "
                  f"{full['top3']:.1%}, 95% CI [{lo:+.1%}, {hi:+.1%}]")
    all_games = forecast["All"]
    print(f"\nCompleted-draft winner forecasts: {all_games['games']} games across {all_games['series']} series")
    print("Features                    Brier     Log loss    Accuracy  Full improvement (Brier, 95% CI)")
    for name, row in all_games["metrics"].items():
        lo, hi = row["vs_full_brier_ci"]
        print(f"{name:<27} {row['brier']:.6f}    {row['log_loss']:.6f}       {row['accuracy']:>6.1%}   [{lo:+.6f}, {hi:+.6f}]")
    for label, without in (("Lane observed in earlier drafts", "Without Lane gold"), ("Later Fearless game", "Without Fearless")):
        if label in forecast:
            rows = forecast[label]
            full, partial = rows["metrics"]["With all new evidence"], rows["metrics"][without]
            lo, hi = partial["vs_full_brier_ci"]
            print(f"{label}: {rows['games']} games, Brier {partial['brier']:.6f} → "
                  f"{full['brier']:.6f}, 95% CI [{lo:+.6f}, {hi:+.6f}]")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid_root", type=Path)
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 9))
    parser.add_argument("--report", type=Path, default=RUNTIME / "recommendation-backtest.json")
    args = parser.parse_args()
    catalog = Catalog(RUNTIME / "champions.json")
    grouped = read_results(args.grid_root, GRID_DB, catalog)
    data = archive(args.grid_root, grouped, catalog)
    train_end, test_start = int(len(grouped) * .60), int(len(grouped) * .75)
    baseline, _ = observations(grouped, catalog)
    train = [row for _, rows in baseline[:train_end] for row in rows]
    validation = [row for _, rows in baseline[train_end:test_start] for row in rows]
    combined = fit_validated(train, validation, BASE_KEYS + DRAFT_KEYS)
    examples, jobs, coverage = prepare(grouped, data, catalog, combined, test_start)
    if not jobs:
        parser.error("No compatible held-out drafts for replay.")
    print(f"Prepared {len(jobs)} replay decisions. Scoring {coverage['replayed']}/{coverage['imported']} ordered holdout games for coverage.",
          flush=True)
    if args.workers == 1:
        initialize_worker()
        results = list(map(replay_task, jobs))
    else:
        with ProcessPoolExecutor(max_workers=args.workers, initializer=initialize_worker) as pool:
            results = []
            for row in pool.map(replay_task, jobs, chunksize=3):
                results.append(row)
                if len(results) % 60 == 0:
                    print(f"Replayed {len(results)}/{len(jobs)} decisions.", flush=True)
    ranking = replay_summary(results)
    forecast = forecast_summary(examples, train_end, test_start)
    print_summary(ranking, forecast)
    dates = {"holdout_start": grouped[test_start][0].day,
             "holdout_end": max(game.day for group in grouped[test_start:] for game in group)}
    save_json(args.report, {"dates": dates, "coverage": coverage, "ranking": ranking, "forecast": forecast}, indent=2)
    print(f"\nSaved aggregate results to {args.report}.")


if __name__ == "__main__":
    main()
