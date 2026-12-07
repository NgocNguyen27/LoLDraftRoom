"""Tune the pick and ban ranks on earlier GRID series, then replay frozen policies."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from itertools import product
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from backtest_archive import archive
from backtest_recommendations import prepare
from champions import Catalog
from coach import complete_draft, legal_choices, projected_factors, ranked, score_balance, team_picks
from draft import other, schedule
from duo_priority import DuoPlanner
from evaluate_draft import fit_validated, observations, paired_interval, read_results
from fearless_strategy import evaluate_fearless, future_games
from history import GRID_DB, RUNTIME
from match_model import BASE_KEYS, DRAFT_KEYS, GridMatchup, grid_database_signature
from pick_priority import PickPriority
from ranking_policy import (DRAFT_ONLY, LEGACY, RANK_FILE, RANK_VERSION, SHORTLIST_SIZE,
                            load_ranking, rank_components, rank_key, scout_score, scout_totals, shortlist_priority)
from recommend_evidence import CATEGORIES, evidence_points

CURRENT = "Current"
PREVIOUS = "Draft only"
TUNED = "Tuned"
FIT_ONLY = "Tuned fit only"
CATALOG = None


def candidate_policies():
    none = dict.fromkeys(CATEGORIES, 0.0)
    all_signals = dict.fromkeys(CATEGORIES, 1.0)
    masks = [none, all_signals, dict.fromkeys(CATEGORIES, .5),
             *({**none, key: 1.0} for key in CATEGORIES),
             *({**all_signals, key: 0.0} for key in CATEGORIES)]
    # Include projections-only, a blend with open-role/priority fit, and a
    # shortlist-led rank. Keep the search finite and shared across both actions.
    core = ((1.0, 0.0), (1.0, .4), (.5, 1.0), (0.0, 1.0))
    return {CURRENT: LEGACY, PREVIOUS: DRAFT_ONLY, **{
        f"policy {i + 1:02}": {"draft": draft, "shortlist": fit, "fearless": fear, "scouting": scout}
        for i, ((draft, fit), scout, fear) in enumerate(product(core, masks, (0.0, .5, 1.0)))
    }}


def initialize():
    global CATALOG
    CATALOG = Catalog(RUNTIME / "champions.json")


def make_job(index, state, actual, kind, home, enemy, scouting, model, catalog, *, policies):
    config = state["config"]
    side = config["side"]
    variants = policies[kind]
    allies, rivals = team_picks(state, side), team_picks(state, other(side))
    choices = legal_choices(state, catalog)
    order = schedule(config["first"])
    slot = len(state["actions"])
    priority = (PickPriority(order[slot], scouting, catalog, allies, rivals, enemy)
                if kind == "pick" and any(p.get("phase_priority") for p in variants.values()) else None)
    duo = (DuoPlanner(catalog, scouting, config, order, slot, allies, rivals, {row["id"] for row in choices})
           if any(p.get("duo_priority") for p in variants.values()) else None)
    rows = ranked(kind, choices, allies, rivals, home, enemy, (), catalog, limit=None, scouting=scouting,
                  include_all=True, pick_priority=priority, duo_planner=duo)
    features = [(row["id"], row["score"], scout_totals(row["scoutingReasons"]), bool(row["reasons"]),
                 catalog.name(row["id"]), row["stagePoints"], row["duoPoints"]) for row in rows]

    # Project each candidate once across all variants. Phase and duo weights
    # enter both the shortlist and the final rank, as they do in Draft Room.
    shortlists, by_policy = {}, {}
    for name, policy in variants.items():
        weights = policy["scouting"]
        phase, pairs = bool(policy.get("phase_priority")), bool(policy.get("duo_priority"))
        mask = tuple(weights[key] for key in CATEGORIES) + (phase, pairs)
        if mask not in shortlists:
            options = []
            for cid, base, totals, grounded, label, stage_points, duo_points in features:
                scout = scout_score(totals, weights)
                stage = stage_points if phase else 0.0
                duo_value = duo_points if pairs else 0.0
                if grounded or scout or stage > 0 or duo_value > 0:
                    options.append((cid, base, scout, shortlist_priority(base, scout + stage + duo_value),
                                    label, stage, duo_value))
            shortlists[mask] = sorted(options, key=lambda row: (-row[3], row[4]))[:SHORTLIST_SIZE]
        by_policy[name] = mask
    # With sufficient legal champions, these projections will all complete.
    # Skip them when none of the evaluated policies uses either output.
    project = len(choices) < len(order) - slot or any(p["draft"] or p["fearless"] for p in variants.values())
    return index, state, actual, kind, home, enemy, model, shortlists, by_policy, variants, project


def project_options(state, home, enemy, model, options, kind):
    config = state["config"]
    matchup = GridMatchup(model, config["team"], config["opponent"], config["side"])
    factors, full, locks = projected_factors(state, CATALOG, home, enemy, matchup)
    score = score_balance(factors, matchup)["ours"]
    future = future_games(state)
    projections = {}
    for cid in sorted({row[0] for slate in options for row in slate}):
        changed = complete_draft(state, CATALOG, home, enemy, until=len(state["actions"]) + 1, forced=cid)
        after, complete, new_locks = projected_factors(changed, CATALOG, home, enemy, matchup)
        if full and complete:
            swing = round(score_balance(after, matchup)["ours"] - score, 1)
            fear = evidence_points(evaluate_fearless(cid, kind, CATALOG, (), home, enemy, locks, new_locks, future))
        else:
            swing, fear = None, 0.0
        projections[cid] = swing, fear
    return projections


def score_job(job):
    index, state, actual, kind, home, enemy, model, shortlists, by_policy, policies, project = job
    projections = project_options(state, home, enemy, model, shortlists.values(), kind) if project else {}
    ranks = {}
    for name, policy in policies.items():
        options = shortlists[by_policy[name]]
        scored = []
        for cid, base, scout, priority, label, stage, duo in options:
            swing, fear = projections.get(cid, (0.0, 0.0))
            _, _, _, score = rank_components(swing, base, scout, fear, policy)
            scored.append((rank_key(swing, round(score + stage + duo, 3), priority, label), cid))
        ranks[name] = next((i for i, (_, cid) in enumerate(sorted(scored), 1) if cid == actual), 0)
    return index, kind, ranks


def replay(pool, jobs, stage):
    results = []
    for result in pool.map(score_job, jobs, chunksize=3):
        results.append(result)
        if len(results) % 100 == 0:
            print(f"{stage}: replayed {len(results)}/{len(jobs)} decisions.", flush=True)
    return results


def measures(ranks):
    n = len(ranks)
    return {"top1": sum(rank == 1 for rank in ranks) / n,
            "top3": sum(0 < rank <= 3 for rank in ranks) / n,
            "mrr": sum(1 / rank for rank in ranks if rank) / n,
            "mrr_at_3": sum(1 / rank for rank in ranks if 0 < rank <= 3) / n}


def select(results, options):
    weights, evidence = {}, {}
    for kind in ("ban", "pick"):
        rows = [row[2] for row in results if row[1] == kind]
        stats = {name: measures([row[name] for row in rows]) for name in options}

        def objective(name):
            policy = options[name]
            active = sum(value > 0 for value in policy["scouting"].values()) + int(policy["fearless"] > 0)
            return stats[name]["mrr_at_3"], stats[name]["top3"], -active

        chosen = max(options, key=objective)
        weights[kind] = options[chosen]
        evidence[kind] = {"decisions": len(rows), "selection": chosen, "current": stats[CURRENT],
                          "selected": stats[chosen], "draft_only": stats[PREVIOUS]}
        print(f"Validation {kind}: selected {chosen} · MRR@3 "
              f"{stats[CURRENT]['mrr_at_3']:.3f} → {stats[chosen]['mrr_at_3']:.3f} · {weights[kind]}", flush=True)
    return weights, evidence


def audit_policies(weights):
    return {kind: {
        PREVIOUS: DRAFT_ONLY, CURRENT: LEGACY, TUNED: policy,
        FIT_ONLY: {**policy, "scouting": dict.fromkeys(CATEGORIES, 0.0), "fearless": 0.0},
        **{f"Without {key}": {**policy, "scouting": {**policy["scouting"], key: 0.0}}
           for key, value in policy["scouting"].items() if value},
        **({"Without Fearless": {**policy, "fearless": 0.0}} if policy["fearless"] else {}),
    } for kind, policy in weights.items()}


def evidence_audit(results):
    output = {}
    for kind in ("ban", "pick"):
        rows = [(i, ranks) for i, action, ranks in results if action == kind]
        ids = [i for i, _ in rows]
        tuned = [int(0 < ranks[TUNED] <= 3) for _, ranks in rows]
        stats = {}
        for name in rows[0][1]:
            if name in (TUNED, CURRENT, PREVIOUS):
                continue
            hits = [int(0 < ranks[name] <= 3) for _, ranks in rows]
            stats[name] = {"top3": sum(hits) / len(rows), "tuned_delta": (sum(tuned) - sum(hits)) / len(rows),
                           "tuned_delta_ci": paired_interval(ids, [1] * len(rows), hits, tuned)}
            lo, hi = stats[name]["tuned_delta_ci"]
            print(f"Audit {kind}, {name}: {stats[name]['top3']:.2%} → {sum(tuned)/len(rows):.2%}, "
                  f"95% CI [{lo:+.2%}, {hi:+.2%}].")
        output[kind] = stats
    return output


def compare(results):
    output = {}
    for kind in ("ban", "pick", "all"):
        rows = [(i, row) for i, action, row in results if kind == "all" or action == kind]
        ids = [i for i, _ in rows]
        scores = {name: measures([row[name] for _, row in rows]) for name in (PREVIOUS, CURRENT, TUNED)}
        base = [int(0 < row[CURRENT] <= 3) for _, row in rows]
        changed = [int(0 < row[TUNED] <= 3) for _, row in rows]
        ci = paired_interval(ids, [1] * len(rows), base, changed)
        output[kind] = {"decisions": len(rows), "series": len(set(ids)), "scores": scores, "top3_delta_ci": ci}
        print(f"Holdout {kind} ({len(rows)}): Top 3 {scores[CURRENT]['top3']:.2%} → {scores[TUNED]['top3']:.2%} "
              f"({scores[TUNED]['top3'] - scores[CURRENT]['top3']:+.2%}; 95% CI [{ci[0]:+.2%}, {ci[1]:+.2%}]).")
    return output


def final_model(rows, subset):
    start, cutoff = subset
    return fit_validated([example for _, games in rows[:start] for example in games],
                         [example for _, games in rows[start:cutoff] for example in games], BASE_KEYS + DRAFT_KEYS)


def save_json(path, result):
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as target:
        temp = Path(target.name)
        json.dump(result, target, indent=2)
        target.write("\n")
    temp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid_root", type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=6)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--save-weights", action="store_true")
    modes.add_argument("--audit-weights", action="store_true", help="Replay frozen saved weights with each active signal removed.")
    args = parser.parse_args()
    catalog = Catalog(RUNTIME / "champions.json")
    grouped = read_results(args.grid_root, GRID_DB, catalog)
    source = archive(args.grid_root, grouped, catalog)
    warmup, tuning, held_out = (int(len(grouped) * portion) for portion in (.50, .60, .75))
    baseline, _ = observations(grouped, catalog)
    holdout_model = final_model(baseline, (tuning, held_out))
    report_path = RUNTIME / "ranking-tuning-backtest.json"
    if args.audit_weights:
        weights = load_ranking(RUNTIME / RANK_FILE, GRID_DB)
        if not weights:
            parser.error("Run with --save-weights to save the validated weights first.")
        report = json.loads((RUNTIME / RANK_FILE).read_text(encoding="utf-8"))
        builder = partial(make_job, policies=audit_policies(weights))
        _, jobs, _ = prepare(grouped, source, catalog, holdout_model, held_out,
                             build_job=builder, include_outcomes=False)
        with ProcessPoolExecutor(max_workers=args.workers, initializer=initialize) as pool:
            tested = replay(pool, jobs, "Holdout audit")
        report["holdout"] = compare(tested)
        report["evidence_audit"] = evidence_audit(tested)
        save_json(report_path, report)
        print(f"Saved {report_path}.")
        return

    early_model = final_model(baseline, (warmup, tuning))
    options = candidate_policies()
    builder = partial(make_job, policies=dict.fromkeys(("ban", "pick"), options))
    _, validation_jobs, _ = prepare(grouped, source, catalog, early_model, tuning, stop=held_out,
                                    build_job=builder, include_outcomes=False)
    print(f"Tuning {len(options)} profiles on {len(validation_jobs)} validation decisions.", flush=True)
    with ProcessPoolExecutor(max_workers=args.workers, initializer=initialize) as pool:
        validation = replay(pool, validation_jobs, "Validation")
        weights, selection = select(validation, options)
        frozen = {kind: {PREVIOUS: DRAFT_ONLY, CURRENT: LEGACY, TUNED: weights[kind]} for kind in weights}
        builder = partial(make_job, policies=frozen)
        _, holdout_jobs, coverage = prepare(grouped, source, catalog, holdout_model, held_out,
                                            build_job=builder, include_outcomes=False)
        print(f"Replaying {len(holdout_jobs)} held-out decisions with frozen weights.", flush=True)
        tested = replay(pool, holdout_jobs, "Holdout")
    report = {"version": RANK_VERSION, "database_sha256": grid_database_signature(GRID_DB),
              "dates": {"validation_start": grouped[tuning][0].day, "holdout_start": grouped[held_out][0].day,
                        "holdout_end": max(game.day for group in grouped[held_out:] for game in group)},
              "profiles": len(options), "validation": selection, "coverage": coverage,
              "holdout": compare(tested), "weights": weights}
    save_json(report_path, report)
    print(f"Saved {report_path}.")
    if args.save_weights:
        save_json(RUNTIME / RANK_FILE, report)
        print(f"Saved {RUNTIME / RANK_FILE}.")


if __name__ == "__main__":
    main()

