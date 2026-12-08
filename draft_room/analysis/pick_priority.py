"""Slot-specific pick evidence, kept separate from the backtested base rank."""

from draft_room.analysis.draft_score import role_assignments
from draft_room.analysis.recommend_evidence import evidence_points, reason
from draft_room.domain.champions import ROLES


def stage_for(slot):
    if slot["kind"] != "pick":
        return None
    return {2: "Early pick", 4: "Late pick"}.get(slot["phase"])


class PickPriority:
    def __init__(self, slot, scouting, catalog, ally_picks, revealed_opponents, enemy_sample, strategy=None):
        self.stage = stage_for(slot)
        self.scouting = scouting
        self.catalog = catalog
        self.enemy_sample = enemy_sample
        self.revealed = revealed_opponents
        self.strategy = strategy
        self.ally_roles = self.available_roles(ally_picks) if self.stage == "Late pick" else set()
        self.enemy_roles = {cid: self.available_roles([pick for pick in self.revealed if pick != cid])
                            for cid in self.revealed} if self.stage == "Late pick" else {}

    def available_roles(self, picks):
        assignments = role_assignments(picks, self.catalog)
        filled = max(map(len, assignments))
        return {role for role in ROLES
                if any(len(assignment) == filled and role not in assignment for assignment in assignments)}

    def early(self, cid):
        team = next(iter(self.scouting.teams))
        archive, team_record = self.scouting.champion_records(cid, team)
        yield {**archive, "label": "Early pick · GRID win record", "points": round(.45 * archive["points"], 3)}
        yield {**team_record, "label": "Early pick · team win record", "points": round(.65 * team_record["points"], 3)}
        rival = list(self.scouting.teams.values())[1]
        games = self.enemy_sample["games"]
        count = self.enemy_sample["picks"][cid]
        if count >= 4 and count / games >= .12:
            yield reason("Early pick · contest", f"{rival} picked it in {count}/{games} sampled games.",
                         .8 * count / (games + 12),
                         f"Taking it early denies {rival} a pick they used in {count}/{games} recent games.")

    def late(self, cid):
        if self.strategy and self.strategy.primary_only:
            role = self.strategy.usual_role(cid)
            same_role = {rival: {role} for rival in self.revealed
                         if role and self.strategy.enemy_plan.get(rival) == role}
        elif self.strategy:
            candidate_roles = {plan[cid] for plan in self.strategy.ally.plans((*self.strategy.ours, cid))}
            same_role = {rival: candidate_roles & {plan[rival] for plan in self.strategy.enemy_plans}
                         for rival in self.revealed}
        else:
            candidate_roles = set(self.catalog.by_id.get(cid, {}).get("roles", ())) & self.ally_roles
            same_role = {rival: candidate_roles & roles & set(self.catalog.by_id.get(rival, {}).get("roles", ()))
                         for rival, roles in self.enemy_roles.items()}
        same_role = {rival: roles for rival, roles in same_role.items() if roles}
        for entry in self.scouting.versus_records(cid, same_role, lane_roles=same_role):
            lane = entry["label"] == "Inferred lane gold"
            weight = .9 if lane else .35
            label = "Late pick · lane gold" if lane else "Late pick · game matchup"
            yield {**entry, "label": label, "points": round(weight * entry["points"], 3)}

    def evaluate(self, cid):
        if not self.scouting or not self.stage:
            return []
        entries = list(self.early(cid) if self.stage == "Early pick" else self.late(cid))
        total = evidence_points(entries)
        capped = min(.75, max(-.75, total))
        if total != capped:
            entries.append(reason("Pick priority limit", "Caps the effect of slot-specific evidence.", capped - total))
        return entries

