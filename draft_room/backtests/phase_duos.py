"""Compare the deployed pick-phase and duo heuristics on chronological GRID holdout drafts."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

from draft_room.analysis.ranking_policy import RANK_FILE, load_ranking
from draft_room.artifacts import save_json
from draft_room.backtests.archive import archive
from draft_room.backtests.recommendations import prepare
from draft_room.backtests.tune_ranking import final_model, initialize, make_job, measures, score_job
from draft_room.domain.champions import Catalog
from draft_room.domain.state import schedule
from draft_room.grid.evaluate import observations, paired_interval, read_results
from draft_room.paths import GRID_DB, RUNTIME

BASE = "Previous ranking"
PHASE = "Phase weights only"
DUO = "Duo weights only"
FULL = "Phase and duo weights"
VARIANTS = (BASE, PHASE, DUO, FULL)


def relevant_slots(candidate_games, _rng):
    for game, board, prior in candidate_games:
        for slot, move in enumerate(board[3]):
            if move["kind"] == "pick" or move["phase"] == 3:
                yield game, board, prior, slot


def paired_result(job):
    series, _, ranks = score_job(job)
    state = job[1]
    phase = schedule(state["config"]["first"])[len(state["actions"])]["phase"]
    shortlists, masks = job[7:9]
    denial_available = phase == 3 and any(row[6] > 0 for row in shortlists[masks[FULL]])
    return series, phase, denial_available, ranks


def compare(rows):
    counts = len(rows)
    series = [row[0] for row in rows]
    scores = {policy: measures([row[3][policy] for row in rows]) for policy in VARIANTS}
    hits = {policy: [int(0 < row[3][policy] <= 3) for row in rows] for policy in VARIANTS}
    deltas = {}
    for baseline, candidate in ((BASE, PHASE), (BASE, DUO), (BASE, FULL), (PHASE, FULL), (DUO, FULL)):
        deltas[f"{candidate} vs {baseline}"] = {
            "delta": scores[candidate]["top3"] - scores[baseline]["top3"],
            "ci95": paired_interval(series, [1] * counts, hits[baseline], hits[candidate]),
        }
    return {"decisions": counts, "series": len(set(series)), "scores": scores, "top3_deltas": deltas}


def summarize(results):
    subsets = {
        "All picks": [row for row in results if row[1] in (2, 4)],
        "Early picks": [row for row in results if row[1] == 2],
        "Late picks": [row for row in results if row[1] == 4],
        "Second-phase bans": [row for row in results if row[1] == 3],
        "Second-phase bans with duo denial on shortlist": [row for row in results if row[2]],
    }
    output = {}
    for label, rows in subsets.items():
        if not rows:
            continue
        group = compare(rows)
        output[label] = group
        print(f"\n{label} · {group['decisions']} decisions in {group['series']} series")
        for policy, score in group["scores"].items():
            diff = group["top3_deltas"].get(f"{policy} vs {BASE}")
            note = ""
            if diff:
                lo, hi = diff["ci95"]
                note = f"   Top-3 Δ {diff['delta']:+.2%} [{lo:+.2%}, {hi:+.2%}]"
            print(f"  {policy:<23} top 1 {score['top1']:.2%}   top 3 {score['top3']:.2%}   MRR {score['mrr']:.3f}{note}")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid_root", type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=6)
    args = parser.parse_args()
    weights = load_ranking(RUNTIME / RANK_FILE, GRID_DB)
    if not weights:
        parser.error("Save the independently tuned base weights with tune_ranking.py --save-weights first.")
    catalog = Catalog(RUNTIME / "champions.json")
    grouped = read_results(args.grid_root, GRID_DB, catalog)
    data = archive(args.grid_root, grouped, catalog)
    validation, holdout = (int(len(grouped) * fraction) for fraction in (.60, .75))
    base, _ = observations(grouped, catalog)
    combined = final_model(base, (validation, holdout))
    policies = {kind: {
        BASE: policy,
        PHASE: {**policy, "phase_priority": True},
        DUO: {**policy, "duo_priority": True},
        FULL: {**policy, "phase_priority": True, "duo_priority": True},
    } for kind, policy in weights.items()}

    print("Building paired replay jobs from rolling, past-only scouting and duo records.", flush=True)
    _, jobs, coverage = prepare(grouped, data, catalog, combined, holdout, include_outcomes=False,
                                 include_duos=True, select_slots=relevant_slots,
                                 build_job=partial(make_job, policies=policies))
    if not jobs:
        parser.error("No ordered holdout drafts matched the evaluation rules.")
    print(f"Scoring {len(jobs)} decisions from {coverage['replayed']}/{coverage['imported']} holdout games.", flush=True)
    results = []
    with ProcessPoolExecutor(max_workers=args.workers, initializer=initialize) as pool:
        for row in pool.map(paired_result, jobs, chunksize=6):
            results.append(row)
            if len(results) % 750 == 0:
                print(f"Replayed {len(results)}/{len(jobs)} decisions.", flush=True)
    summary = summarize(results)
    report = {
        "dates": {"holdout_start": grouped[holdout][0].day,
                  "holdout_end": max(game.day for series in grouped[holdout:] for game in series)},
        "coverage": coverage, "decisions": len(results), "base_weights": weights, "results": summary,
    }
    report_path = RUNTIME / "phase-duo-backtest.json"
    save_json(report_path, report)
    print(f"\nSaved {report_path}.")


if __name__ == "__main__":
    main()

