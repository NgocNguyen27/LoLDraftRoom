"""Role-specific duo evidence and pick/ban timing for the draft ranker."""

from collections import defaultdict
from dataclasses import dataclass

from draft_room.analysis.draft_score import role_assignments
from draft_room.analysis.recommend_evidence import reason, win_rate
from draft_room.domain.champions import PAIRINGS
from draft_room.grid.scouting import DUO_ROLES

IMPORTANCE = {"Bot–Support": 1.0, "Mid–Jungle": .55}
MIN_GAMES = {"*": 8, "team": 4}


@dataclass(frozen=True)
class Duo:
    kind: str
    champions: tuple
    roles: tuple
    archive: tuple
    team: tuple
    archive_total: int
    team_total: int
    points: float
    concentrated: frozenset
    synergy: str

    def partner(self, cid):
        return self.champions[1] if cid == self.champions[0] else self.champions[0]


class DuoPlanner:
    def __init__(self, catalog, scouting, config, order, slot, allies, enemies, available, strategy=None):
        self.catalog = catalog
        self.scouting = scouting
        self.is_pick = order[slot]["kind"] == "pick"
        self.phase = order[slot]["phase"]
        self.locked = allies if self.is_pick else enemies
        self.team = config["team"] if self.is_pick else config["opponent"]
        self.available = available
        self.entries = defaultdict(list)
        self.roles_fit = {}
        self.strategy = strategy if self.is_pick and strategy and strategy.primary_only else None
        own_picks = [(i, move["phase"]) for i, move in enumerate(order)
                     if move["kind"] == "pick" and move["side"] == config["side"]]
        self.pick = next((n for n, (i, _) in enumerate(own_picks, 1) if i == slot), None)
        following = next(((n, i) for n, (i, phase) in enumerate(own_picks, 1)
                          if i > slot and phase == self.phase), None)
        self.same_round = following[0] if following else None
        self.can_be_taken = bool(following and any(move["side"] != config["side"]
                                                  for move in order[slot + 1:following[1]]))
        if self.is_pick or self.phase == 3:
            self.index()

    def index(self):
        data = self.scouting.data.get("duos", {}) if self.scouting else {}
        team = self.team.casefold()
        for kind, roles in DUO_ROLES.items():
            group = data.get(kind, {})
            pair_records = group.get("pairs", {})
            archive = pair_records.get("*", {})
            team_records = pair_records.get(team, {})
            lineups = group.get("lineups", {})
            keys = set(archive) | set(team_records)
            keys.update(f"{a}|{b}" for pair in PAIRINGS for a in sorted(pair) for b in sorted(pair)
                        if a != b and roles[0] in self.champion_roles(a) and roles[1] in self.champion_roles(b))
            for key in sorted(keys):
                pair = tuple(key.split("|"))
                a = tuple(archive.get(key, (0, 0)))
                t = tuple(team_records.get(key, (0, 0)))
                synergy = PAIRINGS.get(frozenset(pair), "")
                points = (self.lift(group, "*", roles, pair, a) * 5.0
                          + self.lift(group, team, roles, pair, t) * 3.5 + (.18 if synergy else 0))
                if not (a[1] or t[1] or synergy):
                    continue
                concentrated = frozenset(cid for i, cid in enumerate(pair)
                                         if self.concentrated(group, "*", roles[i], cid, a[1])
                                         or self.concentrated(group, team, roles[i], cid, t[1]))
                entry = Duo(kind, pair, roles, a, t, lineups.get("*", 0), lineups.get(team, 0),
                            points * IMPORTANCE[kind], concentrated, synergy)
                for cid in pair:
                    self.entries[cid].append(entry)

    def champion_roles(self, cid):
        if self.strategy:
            role = self.strategy.usual_role(cid)
            return (role,) if role else ()
        return self.catalog.by_id.get(cid, {}).get("roles", ())

    def lift(self, group, scope, roles, pair, record):
        wins, games = record
        minimum = MIN_GAMES["*" if scope == "*" else "team"]
        if games < minimum:
            return 0.0
        base_record = self.scouting.total(scope) if self.scouting else (0, 0)
        prior = win_rate(base_record)
        members = group.get("members", {}).get(scope, {})
        elsewhere = []
        for role, cid in zip(roles, pair):
            w, n = members.get(f"{role}|{cid}", (0, 0))
            elsewhere.append((w - wins + 12 * prior) / (n - games + 12))
        expected = sum(elsewhere) / len(elsewhere)
        return (wins - games * expected) / (games + (24 if scope == "*" else 12))

    @staticmethod
    def concentrated(group, scope, role, cid, games):
        _, total = group.get("members", {}).get(scope, {}).get(f"{role}|{cid}", (0, 0))
        minimum, share = (10, .42) if scope == "*" else (4, .5)
        return games >= minimum and total and games / total >= share

    def fits(self, entry):
        rest = tuple(cid for cid in self.locked if cid not in entry.champions)
        if self.strategy:
            assigned = tuple(self.strategy.usual_role(cid) for cid in entry.champions)
            occupied = {self.strategy.usual_role(cid) for cid in rest}
            return assigned == entry.roles and occupied.isdisjoint(assigned)
        key = rest, entry.roles
        if key not in self.roles_fit:
            self.roles_fit[key] = any(len(assignment) == len(rest) and not assignment.intersection(entry.roles)
                                      for assignment in role_assignments(rest, self.catalog))
        return self.roles_fit[key]

    def record_text(self, entry):
        parts = []
        for label, (wins, picks), total in (("GRID", entry.archive, entry.archive_total),
                                            (self.team, entry.team, entry.team_total)):
            if total:
                pick_rate = f"{picks}/{total} drafts ({picks / total:.1%})"
                wins_text = f", {wins}/{picks} wins ({wins / picks:.0%})" if picks else ""
                small = " · small sample" if 0 < picks < MIN_GAMES["*" if label == "GRID" else "team"] else ""
                parts.append(f"{label}: {pick_rate}{wins_text}{small}.")
        return " ".join(parts) or entry.synergy

    def detail(self, entry):
        a, b = (self.catalog.name(cid) for cid in entry.champions)
        return f"{a} + {b}. {self.record_text(entry)}"

    def dependency_text(self, entry, cid):
        if not self.scouting or not entry.archive[1]:
            return ""
        role = entry.roles[entry.champions.index(cid)]
        group = self.scouting.data.get("duos", {}).get(entry.kind, {})
        _, games = group.get("members", {}).get("*", {}).get(f"{role}|{cid}", (0, 0))
        if not games:
            return ""
        partner = self.catalog.name(entry.partner(cid))
        return f" Across GRID, {partner} appeared in {entry.archive[1]}/{games} role-resolved drafts with {self.catalog.name(cid)}."

    def locked_duo(self, cid, entries):
        locked = [entry for entry in entries if entry.partner(cid) in self.locked]
        if not locked:
            return None
        if self.is_pick:
            best = max(locked, key=lambda entry: (entry.points, entry.archive[1]))
            label = f"{best.kind} duo" if best.points >= 0 else f"{best.kind} trade-off"
            detail = self.detail(best)
            if best.points < 0:
                detail += " Joint results lag the champions' results with other partners."
            return reason(label, detail, best.points, detail)
        good = [entry for entry in locked if entry.points >= .12 or entry.partner(cid) in entry.concentrated]
        if good:
            best = max(good, key=lambda entry: (entry.points, entry.archive[1]))
            detail = f"Denies the partner of an already picked champion. {self.detail(best)}"
            points = max(.15, best.points) + (.25 if best.partner(cid) in best.concentrated else 0)
            return reason(f"Ban {best.kind} partner", detail + self.dependency_text(best, best.partner(cid)), points, detail)
        return None

    def plan_duo(self, cid, entries):
        viable = sorted((entry for entry in entries if entry.points >= .13 and entry.partner(cid) not in self.locked),
                        key=lambda entry: (-entry.points, -entry.archive[1], entry.champions))
        if not viable:
            return None
        primary = viable[0]
        partner = self.catalog.name(primary.partner(cid))
        strict = cid in primary.concentrated
        backups = [entry for entry in viable[1:] if entry.partner(cid) in self.available
                   and entry.points >= max(.13, primary.points * .60)]
        selected = primary if primary.partner(cid) in self.available else (backups[0] if backups else None)
        if selected and self.same_round:
            partner = self.catalog.name(selected.partner(cid))
            detail = f"Pair with {partner} on allied picks {self.pick} and {self.same_round}, in the same phase. "
            if self.can_be_taken:
                detail += "The opponent can pick the partner first. "
            detail += self.record_text(selected)
            return reason(f"Plan {selected.kind} duo", detail, .32 * selected.points, detail)
        if strict and self.phase == 2:
            if backups and selected:
                replacement = self.catalog.name(backups[0].partner(cid))
                status = "can be denied in second bans" if selected == primary else "is already unavailable"
                detail = f"{partner} {status}. {replacement} is a supported backup. "
                detail += self.record_text(primary)
                return reason(f"{primary.kind} backup plan", detail, 0, detail)
            if not selected:
                detail = f"{partner} is unavailable and the sample shows few comparable partners. "
            else:
                detail = f"{partner} would have to wait until picks 4–5 and can be denied in second bans. "
                detail += "Consider taking the pair together on 4–5 if both remain. "
            detail += self.record_text(primary)
            return reason(f"{primary.kind} split risk", detail + self.dependency_text(primary, cid),
                          -.65 * IMPORTANCE[primary.kind], detail)
        return None

    def unseen_duo(self, cid):
        data = self.scouting.data.get("duos", {}) if self.scouting else {}
        for kind, roles in DUO_ROLES.items():
            totals = data.get(kind, {}).get("lineups", {})
            if not totals.get("*"):
                continue
            for partner in self.locked:
                for a, b in ((cid, partner), (partner, cid)):
                    if roles[0] not in self.champion_roles(a) or roles[1] not in self.champion_roles(b):
                        continue
                    entry = Duo(kind, (a, b), roles, (0, 0), (0, 0), totals["*"],
                                totals.get(self.team.casefold(), 0), 0.0, frozenset(), "")
                    if self.fits(entry):
                        detail = self.detail(entry)
                        return reason(f"{kind} duo sample", detail, 0, detail)
        return None

    def evaluate(self, cid):
        entries = [entry for entry in self.entries.get(cid, ()) if self.fits(entry)]
        paired = self.locked_duo(cid, entries)
        if self.is_pick and not paired:
            paired = self.plan_duo(cid, entries) or self.unseen_duo(cid)
        if not paired:
            return []
        paired["points"] = min(1.5, max(-1.5, paired["points"]))
        return [paired]

