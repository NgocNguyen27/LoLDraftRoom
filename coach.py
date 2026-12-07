"""Combine tournament legality, local team history, and draft heuristics."""

from champions import CARRY, COMPOSITION_TRAITS, ENGAGE, FRONTLINE, MAGIC, PAIRINGS, ROLES
from draft import blocked, next_move, other, schedule
from draft_score import balance, draft_factors, factor_drivers, pick_rate, role_assignments, role_coverage
from duo_priority import DuoPlanner
from fearless_strategy import evaluate_fearless, future_games
from history import analytics_history
from pick_priority import PickPriority
from ranking_policy import (LEGACY, SHORTLIST_SCALE, SHORTLIST_SIZE, rank_components, rank_key,
                            scout_breakdown, shortlist_priority)
from recommend_evidence import CATEGORIES, Scouting, evidence_points, reason, record_text, win_rate
from match_model import grid_matchup, sigmoid


def coverage(picks, catalog):
    return role_coverage(role_assignments(picks, catalog))


def team_picks(state, side):
    return [move["id"] for move in state["actions"]
            if move["kind"] == "pick" and move["side"] == side]


def ranked(kind, choices, ours, theirs, home, enemy, comfort, catalog, limit=3, scouting=None, trace=False,
           include_all=False, policy=None, pick_priority=None, duo_planner=None):
    ally_roles = role_assignments(ours, catalog)
    filled = role_coverage(ally_roles)
    roles_that_add_coverage = set().union(*(set(ROLES) - assignment for assignment in ally_roles
                                            if len(assignment) == len(filled)))
    enemy_roles = coverage(theirs, catalog) if kind == "ban" else set()
    needs_engage = not set(theirs) & ENGAGE
    composition_gaps = [(group, bonus, detail) for group, bonus, detail in (
        (ENGAGE, 11, "Adds engage."), (FRONTLINE, 6, "Adds frontline."),
        (MAGIC, 6, "Adds magic damage."), (CARRY, 6, "Adds sustained or physical damage."),
    ) if not set(ours) & group]
    candidates = []
    available = [row["id"] for row in choices]
    for row in choices:
        cid, roles = row["id"], row["roles"]
        op_count, home_count = enemy["picks"][cid], home["picks"][cid]
        op_bans = enemy["bans"][cid]
        enemy_rate = pick_rate(cid, enemy)
        our_rate = pick_rate(cid, home)
        reasons = []
        shortlist = []
        pairing = next((PAIRINGS[frozenset((cid, ally))] for ally in ours if frozenset((cid, ally)) in PAIRINGS), None)
        if kind == "ban":
            score = 70 * enemy_rate - 45 * our_rate - (24 if cid in comfort else 0)
            if trace:
                shortlist.extend((reason("Opponent pick priority", f"{op_count}/{enemy['games']} sampled games.", 70 * enemy_rate),
                                  reason("Our pick priority", f"{home_count}/{home['games']} sampled games.", -45 * our_rate)))
            if trace and cid in comfort:
                shortlist.append(reason("Our comfort", "Banning it removes a configured comfort pick.", -24))
            if op_count:
                reasons.append(f"Opponent picked this champion in {op_count}/{enemy['games']} sampled games.")
            pairing = next((PAIRINGS[frozenset((cid, rival))] for rival in theirs if frozenset((cid, rival)) in PAIRINGS), None)
            if pairing:
                score += 27
                reasons.append(f"Deny a known pairing. {pairing}")
                if trace:
                    shortlist.append(reason("Known pairing", pairing, 27))
            if cid in ENGAGE and needs_engage:
                score += 7
                reasons.append("Takes a reliable engage option away from an opponent with no known engage yet.")
                if trace:
                    shortlist.append(reason("Engage denial", reasons[-1], 7))
            if len(roles) == 1 and roles[0] in enemy_roles and not pairing:
                score -= 10
                if trace:
                    shortlist.append(reason("Role already covered", "Opponent has a pick covering this role.", -10))
        else:
            score = 50 * our_rate + 17 * enemy_rate
            if trace:
                shortlist.extend((reason("Our pick priority", f"{home_count}/{home['games']} sampled games.", 50 * our_rate),
                                  reason("Opponent pick priority", f"{op_count}/{enemy['games']} sampled games.", 17 * enemy_rate)))
            if cid in comfort:
                score += 24
                reasons.append("On your configured comfort list.")
                if trace:
                    shortlist.append(reason("Our comfort", reasons[-1], 24))
            if home_count:
                reasons.append(f"Your team picked this champion in {home_count}/{home['games']} sampled games.")
            available_roles = [role for role in roles if role not in filled]
            if roles_that_add_coverage.intersection(roles):
                score += 19
                reasons.append("Fits an open role" + (f" ({' / '.join(available_roles)})." if available_roles else " through a flex assignment."))
                if trace:
                    shortlist.append(reason("Open role", reasons[-1], 19))
            elif roles:
                score -= 25
                if trace:
                    shortlist.append(reason("Role overlap", "No additional role coverage.", -25))
            for group, bonus, detail in composition_gaps:
                if cid in group:
                    score += bonus
                    reasons.append(detail)
                    if trace:
                        shortlist.append(reason("Composition fit", detail, bonus))
            if pairing:
                score += 18
                reasons.append(pairing)
                if trace:
                    shortlist.append(reason("Known pairing", pairing, 18))
        evidence = scouting.evaluate(cid, kind, ours, theirs, available) if scouting else []
        if scouting and policy is not None:
            evidence, weighted = scout_breakdown(evidence, policy["scouting"])
        else:
            weighted = evidence_points(evidence)
        stage_reasons = pick_priority.evaluate(cid) if pick_priority else []
        stage_points = evidence_points(stage_reasons) if stage_reasons else 0.0
        duo_reasons = duo_planner.evaluate(cid) if duo_planner else []
        duo_points = evidence_points(duo_reasons) if duo_reasons else 0.0
        if include_all or reasons or weighted or stage_points > 0 or duo_points > 0:
            candidates.append({"id": cid, "kind": kind, "score": score, "reasons": reasons,
                               "stageReasons": stage_reasons, "stagePoints": stage_points,
                               "duoReasons": duo_reasons, "duoPoints": duo_points,
                               "shortlistReasons": [row for row in shortlist if row["points"]],
                               "scoutingReasons": evidence, "scoutingPoints": weighted,
                               "opponentPicks": op_count, "opponentBans": op_bans, "opponentGames": enemy["games"],
                               "banGames": enemy["ban_games"]})
    return sorted(candidates, key=lambda item: (-recommendation_priority(item),
                                                catalog.name(item["id"])))[:limit]


def recommendation_priority(row):
    return shortlist_priority(row["score"], row["scoutingPoints"] + row["stagePoints"] + row["duoPoints"])


def legal_choices(state, catalog):
    unavailable = blocked(state)
    return [row for row in catalog.rows if row["id"] not in unavailable]


def complete_draft(state, catalog, home, enemy, *, until=None, forced=None, alternate_slot=None):
    config = state["config"]
    our_side = config["side"]
    order = schedule(config["first"])
    actions = list(state["actions"])
    starting_slot = len(actions)
    banned = set(blocked(state))
    picks = {side: team_picks(state, side) for side in (our_side, other(our_side))}
    for index in range(starting_slot, len(order) if until is None else until):
        turn = order[index]
        side = turn["side"]
        kind = turn["kind"]
        choices = [row for row in catalog.rows if row["id"] not in banned]
        picks_left = sum(step["kind"] == "pick" for step in order[index:])
        if forced is not None and index == starting_slot:
            champion = forced
        elif kind == "ban" and len(choices) <= picks_left:
            champion = None
        elif not choices:
            break
        else:
            history, rival_history = (home, enemy) if side == our_side else (enemy, home)
            comfort = config["comfort"] if side == our_side else ()
            alternate = alternate_slot is not None and index % 4 == alternate_slot
            options = ranked(kind, choices, picks[side], picks[other(side)], history, rival_history,
                             comfort, catalog, limit=2 if alternate else 1)
            if options:
                champion = options[1 if alternate and len(options) > 1 else 0]["id"]
            else:
                champion = choices[0]["id"]
        actions.append({**turn, "id": champion})
        if champion:
            banned.add(champion)
            if kind == "pick":
                picks[side].append(champion)
    return {**state, "actions": actions}


def scoring_factors(state, catalog, home, enemy, matchup):
    config = state["config"]
    our_side = config["side"]
    picks = {side: [] for side in (our_side, other(our_side))}
    bans = {side: [] for side in picks}
    for move in state["actions"]:
        if move["id"]:
            (picks if move["kind"] == "pick" else bans)[move["side"]].append(move["id"])
    ours, theirs = picks[our_side], picks[other(our_side)]
    factors = draft_factors(ours, theirs, bans[our_side], bans[other(our_side)], home, enemy,
                            () if matchup else config["comfort"], catalog)
    return matchup.draft_contributions(factors, ours, theirs) if matchup else factors


def share(total, matchup):
    return 100 * sigmoid(total) if matchup else min(95.0, max(5.0, 50 + total))


def score_balance(factors, matchup):
    if not matchup:
        return balance(factors)
    ours = round(share(sum(factors.values()), matchup), 1)
    return {"ours": ours, "opponent": round(100 - ours, 1)}


def swing_drivers(before, after, matchup):
    start, end = sum(before.values()), sum(after.values())
    shift = end - start
    if abs(shift) > 1e-8:
        scale = (share(end, matchup) - share(start, matchup)) / shift
    else:
        scale = (share(start + 1e-5, matchup) - share(start - 1e-5, matchup)) / 2e-5
    return factor_drivers({key: scale * (after[key] - base) for key, base in before.items()}, len(before))


def score_drivers(factors, matchup, count=2):
    if matchup:
        total = sum(factors.values())
        factors = {label: 100 * (sigmoid(total) - sigmoid(total - value))
                   for label, value in factors.items()}
    return factor_drivers(factors, count)


def projected_factors(state, catalog, home, enemy, matchup):
    order_length = len(schedule(state["config"]["first"]))
    if len(state["actions"]) == order_length:
        return scoring_factors(state, catalog, home, enemy, matchup), True, dict.fromkeys(
            (move["id"] for move in state["actions"] if move["kind"] == "pick"), 1.0)
    average = {}
    locks = {}
    full = True
    # Weight the greedy line most heavily and vary a few absolute draft slots to
    # represent uncertainty when two candidates are close.
    for alternate_slot, weight in ((None, .6), (1, .2), (3, .2)):
        completed = complete_draft(state, catalog, home, enemy, alternate_slot=alternate_slot)
        full &= len(completed["actions"]) == order_length
        for move in completed["actions"]:
            if move["kind"] == "pick":
                cid = move["id"]
                locks[cid] = locks.get(cid, 0.0) + weight
        for label, points in scoring_factors(completed, catalog, home, enemy, matchup).items():
            average[label] = average.get(label, 0.0) + weight * points
    return average, full, locks


def weighted_fearless(rows, weight):
    running = 0.0
    weighted = []
    for row in rows:
        next_total = round(running + row["points"], 3)
        points = round(round(next_total * weight, 3) - round(running * weight, 3), 3)
        weighted.append({**row, "points": points, "weight": weight, "rawPoints": row["points"]})
        running = next_total
    return weighted


def recommendation_reasons(row, scouting, home, enemy, config):
    """Show distinct sources of value rather than routine role eligibility."""
    entries = []

    def add(label, text, context=False):
        if not any(item["text"] == text for item in entries):
            entries.append({"label": label, "text": text, "context": context})

    cid = row["id"]
    pick = row["kind"] == "pick"
    late = row["pickStage"] == "Late pick"
    actor = config["team"] if pick else config["opponent"]
    sample = home if pick else enemy
    source = "recent GRID games" if config["source"] == "grid" else "demo games"
    count, games = sample["picks"].get(cid, 0), sample["games"]
    stages = row["stageReasons"]
    signals = row["scoutingReasons"] + row["fearlessReasons"]
    for entry in row["duoReasons"]:
        add(entry["label"], entry["summary"], not entry["points"])
    if late:
        for entry in sorted(stages, key=lambda item: -item["points"]):
            if entry["points"] > 0 and entry.get("summary"):
                add("Lane matchup" if "lane gold" in entry["label"] else "Revealed matchup", entry["summary"])
                if len(entries) >= 2:
                    break

    comfort = next((entry for entry in row["shortlistReasons"] if entry["label"] == "Our comfort"), None)
    if pick and comfort:
        add("Comfort pick", comfort["detail"])
    if count:
        add("Team familiarity" if pick else "Opponent priority",
            f"{actor} picked it in {count}/{games} {source} ({count / games:.0%}).")

    record = ""
    context = False
    if scouting:
        team_record = scouting.record(actor.casefold(), cid)
        archive_record = scouting.record("*", cid)
        parts = []
        if team_record[1]:
            baseline = scouting.total(actor.casefold())
            comparison = f" vs. {win_rate(baseline):.0%} overall" if baseline[1] else ""
            small = " · small team sample" if team_record[1] < 8 else ""
            parts.append(f"{actor} {record_text(team_record)}{comparison}{small}.")
        if archive_record[1]:
            parts.append(f"GRID-wide {record_text(archive_record)}.")
        record = " ".join(parts)
        context = not any(entry["points"] for entry in stages if "win record" in entry["label"]) and not any(
            entry["points"] for entry in signals if entry.get("category") == CATEGORIES[0])
    if record and (row["pickStage"] == "Early pick" or not pick):
        add("Win record", record, context)

    contest = next((entry for entry in stages if entry["label"] == "Early pick · contest"), None)
    if contest:
        add("Contested pick", contest["summary"])

    for entry in sorted(signals, key=lambda item: -item["points"]):
        if len(entries) >= 3:
            break
        if entry["points"] > 0 and entry.get("summary") and entry.get("category") != CATEGORIES[0]:
            # The late phase already supplied role-filtered matchup evidence.
            if not late or entry.get("category") not in CATEGORIES[2:]:
                add(entry["label"], entry["summary"])
    for entry in row["shortlistReasons"]:
        if len(entries) >= 3:
            break
        if entry["points"] > 0 and entry["label"] in ("Known pairing", "Engage denial"):
            add(entry["label"], "Removes a reliable engage option." if entry["label"] == "Engage denial" else entry["detail"])

    if record and len(entries) < 3:
        add("Win record", record, context)
    traits = [entry["detail"].removeprefix("Adds ").removesuffix(".") for entry in row["shortlistReasons"]
              if entry["label"] == "Composition fit" and entry["points"] > 0]
    if traits and len(entries) < 3:
        add("Composition", "Adds " + " and ".join(traits) + ".")
    if not entries and not late:
        add("Scouting", "The available draft evidence gives this option limited support.", True)

    result = entries[:3]
    loss = next((entry for entry in stages if entry["label"] == "Late pick · lane gold" and entry["points"] < 0), None)
    swing = row["draftDelta"]
    if loss:
        result.append({"label": "Lane risk", "text": loss["summary"], "context": False})
    elif late and not any(entry["label"] in ("Lane matchup", "Revealed matchup") for entry in result):
        result.append({"label": "Counter evidence",
                       "text": "Limited evidence for a favorable matchup against the revealed picks.", "context": True})
    elif swing is not None and swing <= -.3:
        result.append({"label": "Trade-off", "text": f"Costs {-swing:.1f} points in this game's draft projection.", "context": False})
    return result


def score_options(state, catalog, home, enemy, current, matchup, scouting, policies):
    config = state["config"]
    order = schedule(config["first"])
    start = len(state["actions"])
    next_index = next((i for i in range(start, len(order)) if order[i]["side"] == config["side"]),
                      None) if current else None
    next_us = order[next_index] if next_index is not None else None
    if current:
        factors, full, locks = projected_factors(state, catalog, home, enemy, matchup)
    else:
        factors = scoring_factors(state, catalog, home, enemy, matchup)
        full = len(state["actions"]) == len(order)
    score = {**score_balance(factors, matchup), "drivers": score_drivers(factors, matchup),
             "projected": bool(current), "fullProjection": full,
             "outlook": matchup.outlook(factors) if matchup else None}
    if not next_us:
        return next_us, [], score

    prefix = complete_draft(state, catalog, home, enemy, until=next_index)
    if len(prefix["actions"]) != next_index:
        return next_us, [], score
    side = config["side"]
    future = future_games(state)
    tuned = policies.get(next_us["kind"]) if policies and scouting and matchup else None
    policy = tuned or LEGACY
    allies = team_picks(prefix, side)
    revealed = team_picks(state, other(side))
    priority = PickPriority(next_us, scouting, catalog, allies, revealed, enemy)
    choices = legal_choices(prefix, catalog)
    planner = DuoPlanner(catalog, scouting, config, order, next_index, allies, revealed,
                         {row["id"] for row in choices})
    options = ranked(next_us["kind"], choices, allies, team_picks(prefix, other(side)), home, enemy,
                     config["comfort"], catalog, limit=SHORTLIST_SIZE, scouting=scouting, trace=True,
                     policy=policy, pick_priority=priority, duo_planner=planner)
    for row in options:
        alternative = complete_draft(prefix, catalog, home, enemy, until=next_index + 1, forced=row["id"])
        alternate_factors, alternate_full, alternate_locks = projected_factors(alternative, catalog, home, enemy, matchup)
        complete = full and alternate_full
        preview = score_balance(alternate_factors, matchup) if complete else None
        swing = round(preview["ours"] - score["ours"], 1) if complete else None
        drivers = swing_drivers(factors, alternate_factors, matchup) if complete else []
        fearless = evaluate_fearless(row["id"], row["kind"], catalog, config["comfort"], home, enemy,
                                     locks, alternate_locks, future) if complete else []
        draft_points, fit_points, future_points, total = rank_components(
            swing, row["score"], row["scoutingPoints"], evidence_points(fearless), policy)
        row.update(draftDelta=swing, projectedScore=preview, swingDrivers=drivers,
                   fearlessReasons=weighted_fearless(fearless, policy["fearless"]), fearlessPoints=future_points,
                   draftRankPoints=draft_points, fitRankPoints=fit_points, rankScore=round(total + row["stagePoints"] + row["duoPoints"], 3),
                   pickStage=priority.stage,
                   rankWeights=policy, rankTuned=bool(tuned), shortlistScale=SHORTLIST_SCALE)
    options.sort(key=lambda row: rank_key(row["draftDelta"], row["rankScore"],
                                          recommendation_priority(row), catalog.name(row["id"])))
    for row in options[:3]:
        row["cardReasons"] = recommendation_reasons(row, scouting, home, enemy, config)
        row["summary"] = " ".join(entry["text"] for entry in row["cardReasons"])
    return next_us, options[:3], score


def opponent_view(state):
    config = state["config"]
    return {
        **state,
        "config": {**config, "team": config["opponent"], "opponent": config["team"],
                   "side": other(config["side"]), "comfort": []},
        "games": [{**game, "side": other(game["side"]),
                   "winner": "them" if game["winner"] == "us" else "us"} for game in state["games"]],
    }


def analyze(state, catalog, db_path, model=None, scouting_data=None, policies=None):
    config = state["config"]
    side = config["side"]
    current = next_move(state)
    if not current and not state["actions"] and state["games"]:
        final = state["games"][-1]
        state = {**state, "actions": final["actions"],
                 "config": {**config, "side": final["side"], "first": final["first"]}}
        side = final["side"]
    choices = legal_choices(state, catalog)
    home, enemy = analytics_history(state, catalog, db_path)
    ours = team_picks(state, side)
    matchup = grid_matchup(model, state["config"])
    scouting = Scouting(scouting_data, config, catalog) if scouting_data and config["source"] == "grid" else None
    next_us, options, score = score_options(state, catalog, home, enemy, current, matchup, scouting, policies)
    lineup = set(ours)
    composition = [{"label": label, "covered": bool(lineup & pool)}
                   for label, pool in COMPOSITION_TRAITS.items()]
    forecast = []
    if current and current["side"] != side:
        counts = enemy["picks" if current["kind"] == "pick" else "bans"]
        total = enemy["games" if current["kind"] == "pick" else "ban_games"]
        forecast = [{"id": row["id"], "count": counts[row["id"]], "games": total}
                    for row in sorted(choices, key=lambda c: (-counts[c["id"]], c["name"]))
                    if counts[row["id"]] > 0][:3]
    next_opponent, opponent_options = None, []
    if current and any(turn["side"] != side for turn in schedule(config["first"])[len(state["actions"]):]):
        opponent = opponent_view(state)
        opponent_config = opponent["config"]
        opponent_matchup = grid_matchup(model, opponent_config)
        opponent_scouting = Scouting(scouting_data, opponent_config, catalog) if scouting else None
        next_opponent, opponent_options, _ = score_options(
            opponent, catalog, enemy, home, current, opponent_matchup, opponent_scouting, policies)
    return {"nextUs": next_us, "recommendations": options, "forecast": forecast,
            "nextOpponent": next_opponent, "opponentRecommendations": opponent_options, "draftScore": score,
            "composition": composition, "gaps": [row["label"] for row in composition if not row["covered"]],
            "openRoles": [role for role in ROLES if role not in coverage(ours, catalog)],
            "sample": {"ourGames": home["games"], "opponentGames": enemy["games"],
                       "opponentBanGames": enemy["ban_games"], "opponentSide": enemy["side"],
                       "source": config["source"], "outcomeGames": scouting_data["games"] if scouting else 0,
                       "laneGames": scouting_data["lane_games"] if scouting else 0}}


def report(state, analysis, catalog):
    next_us = analysis["nextUs"]
    recs = analysis["recommendations"]
    if not next_us:
        return "Draft complete. Review the lineups and record the winner to advance the series."
    if not recs:
        return f"No grounded {next_us['kind']} suggestions for this position. Review the available pool."
    best = recs[0]
    prefix = f"Next for us · {next_us['kind'].title()} **{catalog.name(best['id'])}**."
    alternatives = ", ".join(catalog.name(row["id"]) for row in recs[1:])
    lines = [prefix, best["summary"]]
    lines.append("Open Why? on any option for its full score and evidence.")
    if alternatives:
        lines.append(f"Alternatives: {alternatives}.")
    if analysis["forecast"]:
        rival = analysis["forecast"][0]
        lines.append(f"Opponent watch: {catalog.name(rival['id'])} appeared in {rival['count']}/{rival['games']} sampled drafts for their current action.")
    sample = analysis["sample"]
    if sample["source"] == "demo":
        lines.append("Historical counts are from the synthetic demo dataset.")
    elif not sample["opponentGames"]:
        lines.append("No imported scouting games for this opponent. GRID-wide records may still apply.")
    elif sample["opponentGames"] < 8:
        lines.append("Small opponent sample. Treat its frequencies as weak evidence.")
    return " ".join(lines)


def is_explanation_question(text):
    words = text.casefold().split()
    return any(word.strip("?!.,") in ("why", "reason", "reasons", "reasoning", "evidence") for word in words)


def local_answer(text, state, analysis, catalog):
    lower = text.casefold()
    if is_explanation_question(text) and analysis["recommendations"]:
        options = analysis["recommendations"]
        row = next((row for row in options if catalog.name(row["id"]).casefold() in lower), options[0])
        reasons = [f"{entry['label']}. {entry['detail']}"
                   for entry in row["scoutingReasons"] + row["fearlessReasons"] if entry["points"]]
        rule = [entry["detail"] for entry in row["fearlessReasons"] if entry["label"] == "Fearless rule"]
        draft = (f"Draft Edge {row['draftDelta']:+.1f}." if row["draftDelta"] is not None
                 else "Draft projection unavailable.")
        return " ".join([f"**{catalog.name(row['id'])}**. {draft} Ranking {row['rankScore']:+.2f}.",
                         *row["reasons"], *reasons[:3], *rule,
                         "Open Why? on the option to see the full breakdown."])
    if "score" in lower or "draft edge" in lower:
        score = analysis["draftScore"]
        phase = "Projected draft edge" if score["projected"] else "Final draft edge"
        drivers = ", ".join(f"{row['label']} {row['points']:+.1f} for us" for row in score["drivers"])
        reason = f" Main factors: {drivers}." if drivers else ""
        outlook = score["outlook"]
        if outlook:
            reason += f" Your win outlook is {outlook['strength']:.1f}% before draft"
            if score["fullProjection"]:
                reason += f" and {outlook['adjusted']:.1f}% with the draft."
                if not outlook["draftValidated"]:
                    reason += " The backtest did not establish a reliable gain from draft."
            else:
                reason += "."
        return (f"{phase}: {score['ours']:.1f} for us, {score['opponent']:.1f} for them."
                f"{reason} {report(state, analysis, catalog)}")
    if "fearless" in lower or "locked" in lower or "unavailable" in lower:
        active = blocked(state)
        fearless = [catalog.name(cid) for cid, reason in active.items() if reason.startswith("Fearless")]
        summary = ", ".join(fearless) if fearless else "None yet"
        return f"Fearless carryover: {summary}. Picks by either team in completed games carry forward. Ordinary bans expire after each game. {report(state, analysis, catalog)}"
    if "comp" in lower or "role" in lower or "engage" in lower:
        gaps = ", ".join(analysis["gaps"]) or "none identified by the heuristics"
        roles = ", ".join(analysis["openRoles"]) or "none"
        return f"Open roles: {roles}. Composition needs: {gaps}. {report(state, analysis, catalog)}"
    return report(state, analysis, catalog)
