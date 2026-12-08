"""Explain plausible lanes, opponent answers, and composition plans."""

from itertools import product
from math import log

from draft_room.analysis.recommend_evidence import reason
from draft_room.domain.champions import ROLES
from draft_room.grid.scouting import ordered_pair

LANES = ("Top", "Mid", "Bot")
POKE = set("Caitlyn Corki Ezreal Jayce Nidalee Varus Velkoz Xerath Ziggs Zoe".split())
DIVE = set("Akali Camille Diana Galio JarvanIV Kaisa Kennen Malphite Nocturne Rakan Rell Vi Wukong Zac".split())
PEEL = set("Alistar Braum Gragas Ivern Janna Karma Kindred Lulu Milio Nami Poppy Renata Shen TahmKench Taric Thresh Zilean".split())
HYPERCARRY = set("Aphelios Jinx Kayle KogMaw Twitch Vayne Yunara Zeri".split())
SIDE_PRESSURE = set("Camille Fiora Gwen Jax Tryndamere Yorick".split())
WAVE_CLEAR = set("Anivia Azir Hwei Orianna Sivir Taliyah Viktor Xerath Ziggs".split())


class RolePlans:
    def __init__(self, catalog, data, team, patch):
        self.catalog = catalog
        self.archive = data.get("archive", {})
        self.team = data.get("teams", {}).get(team.casefold(), {})
        self.patch = data.get("patches", {}).get(patch.replace("26.", "16.", 1), {})
        self.weights = {}
        self.cache = {}

    def roles(self, cid):
        if cid in self.weights:
            return self.weights[cid]
        archive = self.archive.get(cid, {})
        team = self.team.get(cid, {})
        patch = self.patch.get(cid, {})
        total = sum(archive.values())
        if total >= 4:
            primary = max(archive, key=archive.get)
            eligible = {role for role, n in archive.items() if n >= 2 and n / total >= .02}
            if sum(team.values()) >= 5:
                eligible = {role for role in eligible if team.get(role) or archive[role] / total >= .08}
            eligible.update(role for role, n in team.items() if n >= 2 or (n and archive.get(role, 0) >= 2))
            eligible.add(primary)
            weights = {role: (archive.get(role, 0) / total
                              + 1.5 * team.get(role, 0) / (sum(team.values()) + 4)
                              + patch.get(role, 0) / (sum(patch.values()) + 8)) for role in eligible}
        else:
            fallback = self.catalog.by_id.get(cid, {}).get("roles", ())
            weights = {role: .5 + archive.get(role, 0) + team.get(role, 0)
                       for role in set(fallback) | archive.keys()}
        self.weights[cid] = weights
        return weights

    def primary(self, cid):
        weights = self.roles(cid)
        return max((role for role in ROLES if role in weights), key=weights.get, default=None)

    def plans(self, picks):
        picks = tuple(picks)
        if picks not in self.cache:
            options = [self.roles(cid) for cid in picks]
            plans = [(sum(log(options[i][role]) for i, role in enumerate(roles)), roles)
                     for roles in product(*options) if len(set(roles)) == len(roles)]
            self.cache[picks] = [dict(zip(picks, roles)) for _, roles in sorted(plans, reverse=True)]
        return self.cache[picks]

    def tags(self, picks):
        plans = self.plans(picks)
        result = {}
        for cid in picks:
            if not plans:
                result[cid] = {"role": None, "flex": [], "locked": False, "detail": "Lane unresolved."}
                continue
            role = plans[0][cid]
            eligible = {plan[cid] for plan in plans}
            flex = [r for r in ROLES if r in eligible and r != role]
            counts = self.archive.get(cid, {})
            sample = ", ".join(f"{r} {counts[r]}" for r in [role, *flex] if counts.get(r))
            detail = "Inferred GRID lanes · " + sample if sample else "Estimated from champion roles."
            result[cid] = {"role": role, "flex": flex, "locked": not flex, "detail": detail}
        return result


def composition_profile(picks):
    picks = set(picks)
    profiles = []
    if len(picks & POKE) >= 2:
        profiles.append("Poke / siege")
    if len(picks & DIVE) >= 2:
        profiles.append("Dive")
    protection = len(picks & PEEL)
    if picks & HYPERCARRY and protection >= 2:
        profiles.append("Protect the hypercarry" if protection < 4 else "Hypercarry + four protectors")
    if protection >= 2:
        profiles.append("Peel / disengage")
    if picks & SIDE_PRESSURE and len(picks & WAVE_CLEAR) >= 1:
        profiles.append("Side-lane pressure")
    return profiles


class DraftStrategy:
    def __init__(self, catalog, data, config, ours, theirs, available, *, primary_only=False):
        self.catalog, self.data = catalog, data
        self.ours, self.theirs = tuple(ours), tuple(theirs)
        self.available = available
        patch = config.get("patch", "")
        self.ally = RolePlans(catalog, data, config["team"], patch)
        self.enemy = RolePlans(catalog, data, config["opponent"], patch)
        self.ally_tags = self.ally.tags(ours)
        self.enemy_tags = self.enemy.tags(theirs)
        self.enemy_plans = self.enemy.plans(theirs)
        ally_plans = self.ally.plans(ours)
        self.ally_plan = ally_plans[0] if ally_plans else {}
        self.enemy_plan = self.enemy_plans[0] if self.enemy_plans else {}
        self.primary_only = primary_only
        self.planned = config.get("plannedPick")
        self.pool_by_role = {role: [cid for cid in available if self.enemy.team.get(cid, {}).get(role, 0) >= 2]
                             for role in ROLES}

    def usual_role(self, cid):
        return self.ally_plan.get(cid) or self.ally.primary(cid)

    def primary_fits(self, cid):
        role = self.usual_role(cid)
        return bool(role and len(self.ally_plan) == len(self.ours) and role not in self.ally_plan.values())

    def lane(self, cid, opposing, role):
        if role not in LANES or cid == opposing:
            return 0.0, 0
        gold, n = self.data.get("lane", {}).get(f"{role}|{ordered_pair(cid, opposing)}", (0, 0))
        if n < 5:
            return 0.0, 0
        return gold / n * (1 if cid < opposing else -1), n

    def revealed_counter(self, cid, role):
        possibilities = [(gold, n, enemy) for enemy, tag in self.enemy_tags.items()
                         if role in [tag["role"], *tag["flex"]]
                         for gold, n in (self.lane(cid, enemy, role),) if n]
        return min(possibilities, default=(0.0, 0, ""))

    def name(self, cid):
        return self.catalog.name(cid)

    def pick(self, cid):
        plans = self.ally.plans((*self.ours, cid))
        if not plans:
            return []
        preferred = plans[0][cid]
        flex = [role for role in ROLES if role != preferred and any(p[cid] == role for p in plans)]
        results = []
        if flex:
            counts = self.ally.archive.get(cid, {})
            detail = f"Projects {self.name(cid)} to {preferred}, with {' / '.join(flex)} available."
            samples = ", ".join(f"{role} {counts[role]}" for role in [preferred, *flex] if counts.get(role))
            if samples:
                detail += f" Inferred GRID role counts · {samples}."
            points = .14 if all(counts.get(role, 0) >= 2 for role in [preferred, *flex]) else 0.0
            results.append(reason("Flex lanes", detail, points, detail))

        pivots = []
        for ally, tag in self.ally_tags.items():
            old = tag["role"]
            if not old:
                continue
            threat, n, counter = self.revealed_counter(ally, old)
            if threat > -220:
                continue
            for plan in plans:
                new = plan[ally]
                if plan[cid] != old or new == old or new not in tag["flex"]:
                    continue
                if self.primary_only and any(plan[c] != self.ally_plan[c] for c in self.ours if c != ally):
                    continue
                own_gold, _, _ = self.revealed_counter(ally, new)
                replacement, replacement_n, _ = self.revealed_counter(cid, old)
                if min(own_gold, replacement) <= threat + 100:
                    continue
                points = .43 if replacement_n else .25
                detail = (f"Put {self.name(cid)} {old} and move {self.name(ally)} {new} to dodge "
                          f"{self.name(counter)}. {self.name(ally)} averaged {threat:+.0f} gold at 15 in "
                          f"{n} inferred {old} matchups.")
                if not replacement_n:
                    detail += " The replacement matchup has limited GRID evidence."
                pivots.append(reason("Flex away from counter", detail, points, detail))
        if pivots:
            results.insert(0, max(pivots, key=lambda row: row["points"]))

        main_role = self.usual_role(cid) if self.primary_only else preferred
        revealed = main_role in self.enemy_plan.values() if self.primary_only else self.theirs_with_role(main_role)
        if main_role in LANES and not revealed:
            threats = [(gold, n, enemy) for enemy in self.pool_by_role[main_role] if enemy != cid
                       for gold, n in (self.lane(cid, enemy, main_role),) if n and gold <= -250]
            if threats:
                gold, n, counter = min(threats)
                detail = (f"{self.name(counter)} is a played {main_role} reply. "
                          f"{self.name(cid)} averaged {gold:+.0f} gold at 15 in {n} inferred meetings.")
                if flex and not self.primary_only:
                    detail += f" Keep {' / '.join(flex)} open as a fallback."
                results.append(reason("Blind-pick risk", detail, -.28 if not flex else -.12, detail))
        support = self.low_support(cid, main_role)
        if support:
            results.append(support)
        results.extend(self.comp_pick(cid))
        return results

    def flex_plan(self, cid, reasons):
        """Offer a distinct, feasible alternative to the usual lineup."""
        usual = self.usual_role(cid)
        if not usual or len(self.ally_plan) != len(self.ours):
            return None
        pivot = next((row for row in reasons if row["label"] == "Flex away from counter"), None)
        if pivot:
            return 2, pivot["summary"]
        for plan in self.ally.plans((*self.ours, cid)):
            moves = [champ for champ in self.ours if plan[champ] != self.ally_plan[champ]]
            if not moves and plan[cid] == usual:
                continue
            # An optional flex can move one champion. Avoid plans that require a
            # chain of speculative role changes.
            if len(moves) > 1 or not all(self.ally.archive.get(champ, {}).get(plan[champ], 0) >= 2
                                        for champ in (*moves, cid) if champ in moves or plan[cid] != usual):
                continue
            detail = f"Play {self.name(cid)} {plan[cid]}."
            if moves:
                ally = moves[0]
                detail += f" Move {self.name(ally)} from {self.ally_plan[ally]} to {plan[ally]}."
            else:
                detail += f" Their usual lane is {usual}."
            return int(not self.primary_fits(cid)), detail
        return None

    def theirs_with_role(self, role):
        return bool(self.enemy_plans) and all(role in plan.values() for plan in self.enemy_plans)

    def low_support(self, cid, role):
        if detail := low_support_detail(self.data, cid, role, self.name(cid)):
            return reason("Can hold with less jungle attention", detail, .18, detail)

    def comp_pick(self, cid):
        allies, rivals = set(self.ours), set(self.theirs)
        entries = []
        for group, condition, label, detail in (
            (PEEL, (rivals & DIVE and allies & HYPERCARRY) or len(rivals & DIVE) >= 2,
             "Peel against dive", "Adds peel when the opposing draft can jump onto your carries."),
            (DIVE, len(rivals & POKE) >= 2 and not allies & DIVE,
             "Reach against poke", "Adds a way to get onto the opposing poke champions."),
            (WAVE_CLEAR, len(rivals & POKE) >= 2 and not allies & WAVE_CLEAR,
             "Hold against siege", "Adds waveclear when the opposing draft can pressure towers from range."),
            (POKE, len(allies & POKE) == 1 and len(rivals & DIVE) < 2,
             "Poke / siege", "Adds a second ranged threat for pressuring towers and objective entrances."),
            (PEEL, bool(allies & HYPERCARRY) and len(allies & PEEL) < 3,
             "Protect the hypercarry", "Adds protection for the carry already drafted."),
            (SIDE_PRESSURE, bool(allies & WAVE_CLEAR) and not allies & SIDE_PRESSURE,
             "Side-lane pressure", "Offers a split-push threat while the team can clear waves."),
        ):
            if cid in group and condition:
                entries.append(reason(label, detail + " Champion-kit heuristic.", .19, detail))
        return entries[:2]

    def ban(self, cid):
        entries = []
        protected = {ally: [tag["role"]] for ally, tag in self.ally_tags.items() if tag["locked"]}
        if self.planned in self.available and self.planned not in protected:
            plans = self.ally.plans((*self.ours, self.planned))
            if plans:
                protected[self.planned] = [plans[0][self.planned]]
        threats = [(gold, n, ally, role) for ally, roles in protected.items() for role in roles
                   if role in self.enemy.roles(cid) for gold, n in (self.lane(ally, cid, role),) if gold <= -240]
        if threats:
            gold, n, ally, role = min(threats)
            detail = (f"Protects {self.name(ally)} {role} from {self.name(cid)}. "
                      f"{self.name(ally)} averaged {gold:+.0f} gold at 15 in {n} inferred matchups.")
            entries.append(reason("Protect the pick", detail, .45, detail))
        for role, pool in self.pool_by_role.items():
            if not self.theirs or cid not in pool or len(pool) > 4 or self.theirs_with_role(role):
                continue
            backups = ", ".join(sorted(self.name(p) for p in pool if p != cid)) or "none with repeated team usage"
            detail = (f"Cuts the opponent’s available {role} pool with repeated team usage "
                      f"from {len(pool)} to {len(pool) - 1}. Remaining · {backups}.")
            entries.append(reason("Squeeze the role pool", detail, .38 if len(pool) <= 3 else .25, detail))
            break
        if cid in PEEL and len(set(self.ours) & DIVE) >= 2 and self.enemy.team.get(cid):
            detail = "Removes a practiced peel option against the dive comp you are building."
            entries.append(reason("Deny an answer to dive", detail + " Champion-kit heuristic.", .2, detail))
        return entries


def low_support_detail(data, cid, role, name):
    gold, n, held = data.get("lowSupport", {}).get(f"{role}|{cid}", (0, 0, 0))
    if n < 6 or held / n < .65 or gold / n < -180:
        return ""
    return (f"{name} was at most 350 gold behind in {held}/{n} inferred {role} samples around "
            f"minutes 8–9 with low allied jungle proximity ({gold / n:+.0f} gold on average).")
