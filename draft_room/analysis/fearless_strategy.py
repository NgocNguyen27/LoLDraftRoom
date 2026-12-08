"""Estimate how preserving or spending champions changes later options."""

from functools import cache

from draft_room.analysis.recommend_evidence import evidence_points, reason
from draft_room.domain.state import wins


def future_games(state):
    if not state["config"]["fearless"]:
        return 0, 0.0
    played = len(state["games"])
    remaining = state["config"]["format"] - played - 1
    if remaining <= 0:
        return 0, 0.0
    target = state["config"]["format"] // 2 + 1

    @cache
    def games_left(ours, theirs):
        if max(ours, theirs) >= target:
            return 0.0
        return 1 + (games_left(ours + 1, theirs) + games_left(ours, theirs + 1)) / 2

    result = wins(state)
    return remaining, games_left(result["us"], result["them"]) - 1


def pool_priority(champion, home, enemy, comfort=()):
    return (enemy["picks"][champion] / (enemy["games"] + 12)
            - home["picks"][champion] / (home["games"] + 12) - .09 * (champion in comfort))


def evaluate_fearless(champion, kind, catalog, comfort, home, enemy, before, after, future):
    possible, expected = future
    if not possible:
        return []
    name = catalog.name(champion)
    unit = "game" if possible == 1 else "games"
    rule = (f"Picking {name} locks it for both teams in up to {possible} later {unit} this series."
            if kind == "pick" else f"A standard ban on {name} expires after this game.")
    rows = [reason("Fearless rule", rule)]
    for cid in sorted(before.keys() | after.keys()):
        diff = after.get(cid, 0.0) - before.get(cid, 0.0)
        if abs(diff) < .01:
            continue
        ours, theirs = home["picks"][cid], enemy["picks"][cid]
        own_total, opponent_total = home["games"], enemy["games"]
        comfort_cost = .09 if cid in comfort else 0.0
        advantage = pool_priority(cid, home, enemy, comfort)
        points = expected * 2.5 * diff * advantage
        if abs(points) < .0005:
            continue
        direction = "more" if diff > 0 else "less"
        extra = " It is on our comfort list." if comfort_cost else ""
        rows.append(reason("Later pool", f"{catalog.name(cid)} is {direction} likely to be locked "
                           f"({before.get(cid, 0.0):.0%} → {after.get(cid, 0.0):.0%} of weighted projections). "
                           f"Our picks {ours}/{own_total}, opponent picks {theirs}/{opponent_total}.{extra}",
                           points, (f"Could deny {catalog.name(cid)} in later games." if diff > 0
                                    else f"Could preserve {catalog.name(cid)} for later games.")))
    raw = evidence_points(rows)
    capped = min(1.0, max(-1.0, raw))
    if raw != capped:
        rows.append(reason("Fearless adjustment limit", "Caps the projected future-pool adjustment.", capped - raw))
    return [rows[0], *sorted(rows[1:], key=lambda row: -abs(row["points"]))]

