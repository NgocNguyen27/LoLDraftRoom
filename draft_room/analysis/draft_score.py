"""Reusable, symmetric scoring for a draft and its counterfactual completions."""

from draft_room.domain.champions import CARRY, ENGAGE, FRONTLINE, MAGIC, PAIRINGS, ROLES

EDGE_SCALE = 2.0


def role_assignments(picks, catalog):
    assignments = {frozenset()}
    for champion in picks:
        roles = catalog.by_id.get(champion, {}).get("roles", [])
        assignments |= {used | {role} for used in assignments for role in roles if role not in used}
    return assignments


def role_coverage(assignments):
    return max(assignments, key=lambda roles: (len(roles), tuple(role in roles for role in ROLES)))


def pick_rate(champion, history):
    return history["picks"].get(champion, 0) / max(1, history["games"])


def team_factors(picks, bans, home, enemy, comfort, catalog):
    lineup = set(picks)
    damage_types = bool(lineup & MAGIC) + bool(lineup & CARRY)
    return {
        "Role coverage": 2.5 * len(role_coverage(role_assignments(lineup, catalog))),
        "Engage": 2.4 * bool(lineup & ENGAGE),
        "Frontline": 2.0 * bool(lineup & FRONTLINE),
        "Damage mix": (0, 1.4, 3.8)[damage_types],
        "Known pairings": 1.5 * min(2, sum(pair <= lineup for pair in PAIRINGS)),
        "Team familiarity": sum(min(1.6, 4.0 * pick_rate(champion, home)) + 0.8 * (champion in comfort)
                                for champion in lineup),
        "Targeted bans": sum(2.5 * max(0.0, pick_rate(champion, enemy) - 0.4 * pick_rate(champion, home))
                              for champion in set(bans)),
    }


def draft_factors(our_picks, their_picks, our_bans, their_bans, home, enemy, comfort, catalog):
    ours = team_factors(our_picks, our_bans, home, enemy, comfort, catalog)
    theirs = team_factors(their_picks, their_bans, enemy, home, (), catalog)
    return {label: EDGE_SCALE * (ours[label] - theirs[label]) for label in ours}


def balance(factors):
    ours = round(min(95, max(5, 50 + sum(factors.values()))), 1)
    return {"ours": ours, "opponent": round(100 - ours, 1)}


def factor_drivers(factors, count=2):
    ranked = sorted(factors.items(), key=lambda item: -abs(item[1]))
    return [{"label": label, "points": round(points, 1)} for label, points in ranked[:count]
            if abs(points) >= .05]

