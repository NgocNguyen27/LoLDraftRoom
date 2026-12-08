"""Ablate the live draft strategy signals on chronological GRID series."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from functools import partial
import json
from pathlib import Path

from draft_room.analysis.coach import (FLEX_REASON_LABELS, flex_candidates, legal_choices, ranked,
                   recommendation_priority, team_picks)
from draft_room.analysis.draft_strategy import DraftStrategy
from draft_room.analysis.duo_priority import DuoPlanner
from draft_room.analysis.fearless_strategy import future_games
from draft_room.analysis.match_model import grid_database_signature
from draft_room.analysis.pick_priority import PickPriority
from draft_room.analysis.ranking_policy import RANK_FILE, SHORTLIST_SIZE, load_ranking, rank_components, rank_key, shortlist_priority
from draft_room.artifacts import save_json
from draft_room.backtests.archive import archive
from draft_room.backtests.recommendations import prepare
from draft_room.backtests.tune_ranking import final_model, initialize, measures, project_options
from draft_room.domain.champions import Catalog
from draft_room.domain.state import other, schedule
from draft_room.grid.evaluate import observations, paired_interval, read_results
from draft_room.grid.lane_scouting import build_from_games
from draft_room.paths import GRID_DB, RUNTIME

BASE = "Previous phase + duo ranking"
ROLES_ONLY = "Role inference only"
FULL = "All strategy"
TUNED = "Tuned primary-lane ranking"
WITH_FLEX = "Tuned ranking with optional flex"
RANKED_FLEX = "Tuned ranking with flex promotion"
FEATURES = {
    "pick": {
        "Flex": FLEX_REASON_LABELS,
        "Blind-pick risk": {"Blind-pick risk"},
        "Low jungle attention": {"Can hold with less jungle attention"},
        "Composition": {"Peel against dive", "Reach against poke", "Hold against siege",
                        "Poke / siege", "Protect the hypercarry", "Side-lane pressure"},
    },
    "ban": {
        "Protect a pick": {"Protect the pick"},
        "Squeeze a role": {"Squeeze the role pool"},
        "Deny composition answer": {"Deny an answer to dive"},
    },
}


def sample_slots(candidate_games, rng, *, per_phase):
    for game, board, prior in candidate_games:
        by_phase = defaultdict(list)
        for slot, move in enumerate(board[3]):
            by_phase[move["phase"]].append(slot)
        for slots in by_phase.values():
            for slot in sorted(rng.sample(slots, min(per_phase, len(slots)))):
                yield game, board, prior, slot


def sample_picks(candidate_games, rng, *, per_phase):
    for game, board, prior, slot in sample_slots(candidate_games, rng, per_phase=per_phase):
        if board[3][slot]["kind"] == "pick":
            yield game, board, prior, slot


def masks_for(kind):
    groups = FEATURES[kind]
    available = frozenset(groups)
    return {BASE: frozenset(), ROLES_ONLY: frozenset(), FULL: available,
            **{group: frozenset((group,)) for group in groups},
            **{f"Without {group}": available - {group} for group in groups}}


def make_job(index, state, actual, kind, home, enemy, scouting, model, catalog, *, policies, role_data,
             audit_only=False, audit_ranked=False):
    config = state["config"]
    side = config["side"]
    allies, rivals = team_picks(state, side), team_picks(state, other(side))
    choices = legal_choices(state, catalog)
    available = {row["id"] for row in choices}
    if actual not in available:
        raise ValueError("Recorded champion is outside the evaluation pool.")
    order = schedule(config["first"])
    slot = len(state["actions"])
    role_context = {**role_data, "lane": scouting.data["lane"]}
    historical_config = {**config, "patch": state["historicalPatch"]}
    policy = policies[kind]

    def option(row):
        cid = row["id"]
        return (cid, row["score"], row["scoutingPoints"], recommendation_priority(row), catalog.name(cid),
                row["stagePoints"], row["duoPoints"], row["strategyPoints"])

    def candidates(advisor, planner, *, include_all=True):
        priority = PickPriority(order[slot], scouting, catalog, allies, rivals, enemy, advisor)
        return ranked(kind, choices, allies, rivals, home, enemy, (), catalog, limit=None, scouting=scouting,
                      include_all=include_all, policy=policy, pick_priority=priority, duo_planner=planner, strategy=advisor)

    tuned_options, optional = [], []
    if kind == "pick":
        primary = DraftStrategy(catalog, role_context, historical_config, allies, rivals, available, primary_only=True)
        planner = DuoPlanner(catalog, scouting, config, order, slot, allies, rivals, available, primary)
        tuned = candidates(primary, planner, include_all=False)
        tuned_options = [option(row) for row in tuned if row["primaryFit"]][:SHORTLIST_SIZE]
        flexes = flex_candidates(tuned)
        optional = [(row["id"], priority == 2, detail) for priority, row, detail in flexes[:4]]
    projects = (len(choices) < len(order) - slot or policy["draft"]
                or (policy["fearless"] and future_games(state)[1]))
    if audit_ranked:
        alternatives = [(option(row), detail) for _, row, detail in flexes if not row["primaryFit"]][:SHORTLIST_SIZE]
        possible = {row["id"] for _, row, _ in flexes}
        return (index, state, actual, home, enemy, model, tuned_options, alternatives, possible,
                policy, order[slot]["phase"], bool(projects))
    if audit_only:
        return (index, state, actual, kind, home, enemy, model, {TUNED: tuned_options}, policy,
                order[slot]["phase"], set(), bool(projects), optional)

    duo = DuoPlanner(catalog, scouting, config, order, slot, allies, rivals, available)
    strategy = DraftStrategy(catalog, role_context, historical_config, allies, rivals, available)
    current = candidates(strategy, duo)
    previous = candidates(None, duo) if kind == "pick" else current
    contributions = {}
    for row in current:
        reasons = {entry["label"]: entry["points"] for entry in row["strategyReasons"]}
        contributions[row["id"]] = {
            group: round(sum(reasons.get(label, 0.0) for label in sorted(labels)), 3)
            for group, labels in FEATURES[kind].items()
        }

    shortlists = {}
    for name, groups in masks_for(kind).items():
        options = []
        for row in previous if name == BASE else current:
            cid = row["id"]
            strat = min(.9, max(-.9, round(sum(contributions[cid][g] for g in sorted(groups)), 3)))
            stage, duo_points, scout = row["stagePoints"], row["duoPoints"], row["scoutingPoints"]
            if row["reasons"] or scout or stage > 0 or duo_points > 0 or strat > 0:
                score = shortlist_priority(row["score"], scout + stage + duo_points + strat)
                options.append((cid, row["score"], scout, score, catalog.name(cid), stage, duo_points, strat))
        shortlists[name] = sorted(options, key=lambda row: (-row[3], row[4]))[:SHORTLIST_SIZE]
    shortlists[TUNED] = tuned_options if kind == "pick" else shortlists[BASE]
    active = {
        group for group in FEATURES[kind]
        if any(contributions[row[0]][group] for name in (ROLES_ONLY, group, FULL, f"Without {group}")
               for row in shortlists[name])
    }
    return (index, state, actual, kind, home, enemy, model, shortlists, policy, order[slot]["phase"],
            active, bool(projects), optional)


def score_job(job):
    index, state, actual, kind, home, enemy, model, shortlists, policy, phase, active, projects, optional = job
    projections = project_options(state, home, enemy, model, shortlists.values(), kind) if projects else {}
    ranks = {}
    flex = None
    for name, options in shortlists.items():
        scored = []
        for cid, base, scout, priority, label, stage, duo, strategy in options:
            swing, fear = projections.get(cid, (0.0, 0.0))
            _, _, _, score = rank_components(swing, base, scout, fear, policy)
            scored.append((rank_key(swing, round(score + stage + duo + strategy, 3), priority, label), cid))
        ordered = [cid for _, cid in sorted(scored)]
        ranks[name] = ordered.index(actual) + 1 if actual in ordered else 0
        if name == TUNED and kind == "pick":
            main = ordered[:3]
            offer = next((offer for offer in optional if offer[0] not in main), None)
            if offer:
                cid, counter, detail = offer
                flex = {"id": cid, "counter": counter, "detail": detail, "position": len(main) + 1}
            choices = main + ([flex["id"]] if flex else [])
            ranks[WITH_FLEX] = choices.index(actual) + 1 if actual in choices else 0
    return index, phase, active, ranks, flex


def ranked_rows(options, projections, policy):
    scored = []
    for cid, base, scout, priority, label, stage, duo, strategy in options:
        swing, fear = projections.get(cid, (0.0, 0.0))
        _, _, _, points = rank_components(swing, base, scout, fear, policy)
        score = round(points + stage + duo + strategy, 3)
        scored.append((rank_key(swing, score, priority, label), {"id": cid, "draftDelta": swing, "rankScore": score}))
    return [row for _, row in sorted(scored, key=lambda item: (item[0], item[1]["id"]))]


def replay_flex_promotion(usual, alternatives):
    """Reproduce the retired Draft Edge promotion rule for the comparison."""
    shown = list(usual)
    projected = [row for row in alternatives if row["draftDelta"] is not None]
    for row in sorted(projected, key=lambda row: (-row["draftDelta"], -row["rankScore"])):
        cutoff = shown[-1]["draftDelta"] if len(shown) == 3 else None
        if cutoff is not None and row["draftDelta"] <= cutoff:
            continue
        row["promoted"] = True
        if len(shown) == 3:
            shown.pop()
        index = len(shown)
        while index > 0 and (shown[index - 1]["draftDelta"] is None
                             or row["draftDelta"] > shown[index - 1]["draftDelta"]):
            index -= 1
        shown.insert(index, row)
    return shown


def score_ranked_flex(job):
    index, state, actual, home, enemy, model, usual, alternatives, possible, policy, phase, projects = job
    projections = {}
    if projects or alternatives:
        # When the rank has no projection term and the pool can finish the
        # draft, only the three ranked usual picks need an edge for promotion.
        pool = usual if projects else ranked_rows(usual, {}, policy)[:3]
        if not projects:
            ids = {row["id"] for row in pool}
            pool = [row for row in usual if row[0] in ids]
        projections = project_options(state, home, enemy, model,
                                      (pool, [row for row, _ in alternatives]), "pick")
    main = ranked_rows(usual, projections, policy)[:3]
    flex_rows = {row["id"]: row for row in ranked_rows([row for row, _ in alternatives], projections, policy)}
    shown = replay_flex_promotion(main, [flex_rows[row[0]] for row, _ in alternatives])
    before, after = ([row["id"] for row in group] for group in (main, shown))
    ranks = {TUNED: before.index(actual) + 1 if actual in before else 0,
             RANKED_FLEX: after.index(actual) + 1 if actual in after else 0}
    promoted = sum(bool(row.get("promoted")) for row in shown)
    return (index, phase, None, ranks, len(set(after) & possible), promoted, actual in set(after) - set(before),
            actual in set(before) - set(after), state["historicalGame"], len(state["actions"]))


def comparison(rows, before, after):
    n = len(rows)
    if not n:
        return {"decisions": 0, "series": 0}
    series = [row[0] for row in rows]
    old = [row[3][before] for row in rows]
    new = [row[3][after] for row in rows]
    base, tested = measures(old), measures(new)
    return {"decisions": n, "series": len(set(series)), "baseline": base, "candidate": tested,
            "top3_delta": tested["top3"] - base["top3"],
            "top3_ci95": paired_interval(series, [1] * n, [int(0 < r <= 3) for r in old],
                                         [int(0 < r <= 3) for r in new]),
            "top1_delta": tested["top1"] - base["top1"]}


def summarize(rows):
    summary = {}
    for kind, phases in (("pick", (2, 4)), ("ban", (1, 3))):
        group = [row for row in rows if row[1] in phases]
        if not group:
            continue
        bundle = {"overall": comparison(group, BASE, FULL),
                  "tuned_vs_previous": comparison(group, BASE, TUNED),
                  "tuned_vs_full": comparison(group, FULL, TUNED),
                  "role_inference": comparison(group, BASE, ROLES_ONLY),
                  "by_phase": {phase: comparison([row for row in group if row[1] == phase], BASE, FULL)
                               for phase in phases},
                  "signals": {}}
        bundle["tuned_by_phase"] = {
            phase: comparison([row for row in group if row[1] == phase], FULL, TUNED) for phase in phases
        }
        if kind == "pick":
            bundle["optional_flex"] = {
                "shown": sum(bool(row[4]) for row in group),
                "additional_matches": sum(0 < row[3][WITH_FLEX] and not 0 < row[3][TUNED] <= 3 for row in group),
                "top_four_agreement": sum(row[3][WITH_FLEX] > 0 for row in group) / len(group),
            }
        for name in FEATURES[kind]:
            active = [row for row in group if name in row[2]]
            bundle["signals"][name] = {
                "alone": comparison(group, ROLES_ONLY, name),
                "added_to_others": comparison(group, f"Without {name}", FULL),
                "active_only": comparison(active, f"Without {name}", FULL),
            }
        summary[kind] = bundle
    return summary


def role_snapshot(root, catalog, grouped, cutoff):
    path = RUNTIME / "strategy-backtest-roles.json"
    signature = grid_database_signature(GRID_DB)
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] == 1 and data["database"] == signature and data["cutoff"] == cutoff:
            return data
    games = [game for group in grouped if max(game.day for game in group) < cutoff for game in group]
    data = build_from_games(root, GRID_DB, catalog, 60, games)
    data["cutoff"] = cutoff
    save_json(path, data)
    return data


def print_comparison(label, result):
    count = result["decisions"]
    if count:
        lo, hi = result["top3_ci95"]
        print(f"{label:<39} {count:>5}  {result['baseline']['top3']:>7.2%} → "
              f"{result['candidate']['top3']:>7.2%}  ({result['top3_delta']:+.2%}, 95% CI {lo:+.2%} to {hi:+.2%})",
              flush=True)


def flex_audit(jobs):
    initialize()
    by_phase = defaultdict(lambda: {"pick_decisions": 0, "fourth_cards": 0, "counter_avoidance": 0})
    examples = []
    for job in jobs:
        _, phase, _, _, offer = score_job(job)
        stats = by_phase[phase]
        stats["pick_decisions"] += 1
        if not offer or offer["position"] != 4:
            continue
        stats["fourth_cards"] += 1
        if not offer["counter"]:
            continue
        stats["counter_avoidance"] += 1
        state, actual = job[1:3]
        config = state["config"]
        examples.append({
            "game": state["historicalGame"], "patch": state["historicalPatch"], "team": config["team"],
            "opponent": config["opponent"], "phase": phase, "pick_number": 1 + sum(
                move["kind"] == "pick" and move["side"] == config["side"] for move in state["actions"]),
            "allies": team_picks(state, config["side"]), "opponents": team_picks(state, other(config["side"])),
            "actual": actual, "recommended": offer["id"], "detail": offer["detail"],
        })
    return {"by_phase": dict(by_phase), "examples": examples,
            "series": len({job[0] for job in jobs})}


def promotion_summary(rows):
    result = comparison(rows, TUNED, RANKED_FLEX)
    return {**result, "flex_decisions": sum(row[4] > 0 for row in rows),
            "flex_cards": sum(row[4] for row in rows), "promotion_decisions": sum(row[5] > 0 for row in rows),
            "promoted_cards": sum(row[5] for row in rows), "correct_added": sum(row[6] for row in rows),
            "correct_displaced": sum(row[7] for row in rows)}


def restored_audit(jobs, previous_sample):
    initialize()
    counts = defaultdict(Counter)
    for job in jobs:
        _, phase, _, ranks, offer = score_job(job)
        state, actual = job[1:3]
        scopes = ["all_picks", "early_picks" if phase == 2 else "late_picks"]
        if (state["historicalGame"], len(state["actions"])) in previous_sample:
            scopes.append("previous_sample")
        in_top_three = 0 < ranks[TUNED] <= 3
        fourth_shown = bool(offer and offer["position"] == 4)
        for scope in scopes:
            row = counts[scope]
            row["pick_decisions"] += 1
            row["top_one_matches"] += ranks[TUNED] == 1
            row["top_three_matches"] += in_top_three
            row["fourth_shown"] += fourth_shown
            row["fourth_added_matches"] += bool(fourth_shown and offer["id"] == actual and not in_top_three)
    for row in counts.values():
        n = row["pick_decisions"]
        row["top_one_agreement"] = row["top_one_matches"] / n
        row["top_three_agreement"] = row["top_three_matches"] / n
        row["top_three_or_fourth_agreement"] = (row["top_three_matches"] + row["fourth_added_matches"]) / n
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid_root", type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 13), default=8)
    parser.add_argument("--slots-per-phase", type=int, choices=range(1, 7), default=2)
    parser.add_argument("--max-series", type=int, default=0, help="Limit the holdout for a smoke run.")
    audit = parser.add_mutually_exclusive_group()
    audit.add_argument("--audit-flex", action="store_true", help="Count fourth-card counter-avoidance offers.")
    audit.add_argument("--audit-ranked-flex", action="store_true", help="Compare flex promotion on all held-out picks.")
    audit.add_argument("--audit-restored", action="store_true", help="Verify the usual-lane top three and fourth card.")
    args = parser.parse_args()
    policies = load_ranking(RUNTIME / RANK_FILE, GRID_DB)
    if not policies:
        parser.error("The independently tuned ranking weights are required.")
    catalog = Catalog(RUNTIME / "champions.json")
    grouped = read_results(args.grid_root, GRID_DB, catalog)
    data = archive(args.grid_root, grouped, catalog)
    validation, holdout = (int(len(grouped) * fraction) for fraction in (.60, .75))
    cutoff = grouped[holdout][0].day
    stop = holdout + args.max_series if args.max_series else len(grouped)
    print(f"Freezing role and early telemetry features before {cutoff}.", flush=True)
    roles = role_snapshot(args.grid_root, catalog, grouped[:holdout], cutoff)
    print(f"Role evidence covers {roles['resolved']}/{roles['games']} earlier games and "
          f"{roles['telemetrySeries']} earlier telemetry series.", flush=True)
    base, _ = observations(grouped, catalog)
    combined = final_model(base, (validation, holdout))
    print("Preparing paired draft prefixes with rolling past-only scouting.", flush=True)
    previous_sample = set()

    def all_pick_slots(candidate_games, rng):
        previous_sample.update((game.key, slot) for game, _, _, slot in
                               sample_picks(candidate_games, rng, per_phase=2))
        for game, board, prior in candidate_games:
            for slot, move in enumerate(board[3]):
                if move["kind"] == "pick":
                    yield game, board, prior, slot

    select_slots = (all_pick_slots if args.audit_ranked_flex or args.audit_restored else
                    partial(sample_picks if args.audit_flex else sample_slots, per_phase=args.slots_per_phase))
    _, jobs, coverage = prepare(grouped, data, catalog, combined, holdout, stop=stop,
                                 include_outcomes=False, include_duos=True,
                                 select_slots=select_slots,
                                 build_job=partial(make_job, policies=policies, role_data=roles,
                                                   audit_only=args.audit_flex or args.audit_restored,
                                                   audit_ranked=args.audit_ranked_flex))
    if not jobs:
        parser.error("No compatible held-out drafts.")
    sampled_end = max(game.day for series in grouped[holdout:stop] for game in series)
    print(f"Scoring {len(jobs)} decisions across {coverage['replayed']} replayed games through {sampled_end}.",
          flush=True)
    if args.audit_restored:
        results = restored_audit(jobs, previous_sample)
        path = RUNTIME / ("restored-ranking-smoke.json" if args.max_series else "restored-ranking-backtest.json")
        save_json(path, {"dates": {"start": cutoff, "end": sampled_end}, "coverage": coverage,
                         "series": len({job[0] for job in jobs}), "results": results})
        for scope, row in results.items():
            print(f"{scope}: top 3 {row['top_three_matches']}/{row['pick_decisions']} "
                  f"({row['top_three_agreement']:.2%}), fourth added {row['fourth_added_matches']}, "
                  f"combined {row['top_three_or_fourth_agreement']:.2%}.", flush=True)
        print(f"Saved {path}.", flush=True)
        return
    if args.audit_flex:
        result = flex_audit(jobs)
        result.update(dates={"start": cutoff, "end": sampled_end}, coverage=coverage,
                      slots_per_phase=args.slots_per_phase)
        if args.max_series:
            filename = "counter-flex-audit-smoke.json"
        elif args.slots_per_phase == 6:
            filename = "counter-flex-audit-all-picks.json"
        else:
            filename = "counter-flex-audit.json"
        path = RUNTIME / filename
        save_json(path, result)
        print(f"Fourth-card audit by phase {result['by_phase']}. Saved {path}.", flush=True)
        return
    scored = []
    scorer = score_ranked_flex if args.audit_ranked_flex else score_job
    with ProcessPoolExecutor(max_workers=args.workers, initializer=initialize) as pool:
        for row in pool.map(scorer, jobs, chunksize=4):
            scored.append(row)
            if len(scored) % 250 == 0:
                print(f"Scored {len(scored)}/{len(jobs)} decisions.", flush=True)
    if args.audit_ranked_flex:
        results = {"all_picks": promotion_summary(scored),
                   "previous_sample": promotion_summary([row for row in scored if row[-2:] in previous_sample]),
                   "by_phase": {phase: promotion_summary([row for row in scored if row[1] == phase])
                                for phase in (2, 4)}}
        path = RUNTIME / ("ranked-flex-backtest-smoke.json" if args.max_series else "ranked-flex-backtest.json")
        save_json(path, {"dates": {"start": cutoff, "end": sampled_end}, "coverage": coverage,
                         "results": results})
        print_comparison("Ranked flex · all picks", results["all_picks"])
        print_comparison("Ranked flex · previous sample", results["previous_sample"])
        print(f"Saved {path}.", flush=True)
        return
    result = summarize(scored)
    path = RUNTIME / ("strategy-tuned-backtest-smoke.json" if args.max_series else "strategy-tuned-backtest.json")
    save_json(path, {"dates": {"start": cutoff, "end": sampled_end}, "coverage": coverage,
                     "strategy_role_games": roles["resolved"], "strategy_telemetry_series": roles["telemetrySeries"],
                     "decisions": len(scored), "series": len({row[0] for row in scored}),
                     "slots_per_phase": args.slots_per_phase, "results": result})
    for kind, bundle in result.items():
        print(f"\n{kind.title()} decisions · recorded action in top 3", flush=True)
        print_comparison("All strategy", bundle["overall"])
        print_comparison("Tuned vs previous", bundle["tuned_vs_previous"])
        print_comparison("Tuned vs all strategy", bundle["tuned_vs_full"])
        for phase, comparison_result in bundle["tuned_by_phase"].items():
            print_comparison(f"Phase {phase} · tuned vs all strategy", comparison_result)
        if kind == "pick":
            print(f"  Optional flex · {bundle['optional_flex']}", flush=True)
        print_comparison("Role inference only", bundle["role_inference"])
        for phase, comparison_result in bundle["by_phase"].items():
            print_comparison(f"Phase {phase} · all strategy", comparison_result)
        for name, signal in bundle["signals"].items():
            print_comparison(f"{name} · alone", signal["alone"])
            print_comparison(f"{name} · added to others", signal["added_to_others"])
            print_comparison(f"{name} · active only", signal["active_only"])
    print(f"\nSaved {path}.", flush=True)


if __name__ == "__main__":
    main()
