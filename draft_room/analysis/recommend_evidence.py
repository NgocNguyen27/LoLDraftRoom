"""Explain the local evidence that changes the order of legal draft options."""

from draft_room.grid.scouting import LANING_ROLES, ordered_pair

CATEGORIES = ('Champion records', 'Pairings', 'Head-to-head', 'Lane gold')


def reason(label, detail, points=0.0, summary=""):
    return {"label": label, "detail": detail, "points": round(points, 3), "summary": summary}


def record_text(record):
    wins, games = record
    return f"{wins}/{games} wins ({wins / games:.0%})" if games else "no games in this sample"


def rate_points(record, prior, shrink, weight, minimum):
    wins, games = record
    return weight * (wins - games * prior) / (games + shrink) if games >= minimum else 0.0


def win_rate(record):
    return record[0] / record[1] if record[1] else .5


class Scouting:
    """Bounded advisory weights on descriptive archives, separate from win forecasts."""

    def __init__(self, data, config, catalog):
        self.data = data
        self.catalog = catalog
        self.teams = {team.casefold(): team for team in (config["team"], config["opponent"])}

    def record(self, scope, cid):
        return self.data["picks"].get(scope, {}).get(cid, (0, 0))

    def total(self, scope):
        return self.data["totals"].get(scope, (0, 0))

    def champion_records(self, cid, team):
        global_record, team_record = self.record("*", cid), self.record(team, cid)
        team_rate = win_rate(self.total(team))
        return [
            reason("Champion across GRID", record_text(global_record),
                   rate_points(global_record, .5, 40, 2, 12),
                   f"Won {global_record[0]} of {global_record[1]} games across GRID."),
            reason(f"{self.teams[team]} on champion",
                   f"{record_text(team_record)}. Team baseline {record_text(self.total(team))}.",
                   rate_points(team_record, team_rate, 15, 4, 4),
                   f"{self.teams[team]} won {team_record[0]} of {team_record[1]} games with this champion."),
        ]

    def pair_records(self, cid, partners, team, kind):
        for partner in partners:
            key = ordered_pair(cid, partner)
            name = self.catalog.name(partner)
            for scope in ("*", team):
                record = self.data["pairs"].get(scope, {}).get(key, (0, 0))
                if not record[1]:
                    continue
                general = scope == "*"
                prior = sum((win_rate(self.record(scope, champ)) for champ in (cid, partner))) / 2
                label = "Deny locked pairing" if kind == "ban" else "Allied pairing"
                context = "Across GRID" if general else self.teams[team]
                yield reason(label, f"With {name}, {context}: {record_text(record)}. "
                             f"The champions averaged {prior:.0%} separately.",
                             rate_points(record, prior, 25 if general else 10, 1 if general else 2,
                                         6 if general else 3),
                             (f"Breaks the {name} pairing" if kind == "ban" else f"Pairs well with {name}")
                             + f" ({record[0]}/{record[1]} wins).")

    def partner_dependency(self, cid, candidates, team):
        """Choose the strongest observed association with a still-available partner."""
        _, total = self.total(team)
        _, with_champ = self.record(team, cid)
        without_champ = total - with_champ
        if with_champ < 4 or without_champ < 4:
            return None
        best = None
        for partner in candidates:
            if partner == cid:
                continue
            pair = self.data["pairs"].get(team, {}).get(ordered_pair(cid, partner), (0, 0))
            together = pair[1]
            if together < 3:
                continue
            without = self.record(team, partner)[1] - together
            difference = together / with_champ - without / without_champ
            if difference <= 0:
                continue
            pair_form = rate_points(pair, win_rate(self.total(team)), 12, 1.0, 3)
            points = difference * together / (together + 12) * (.8 + 1.6 * pair_form)
            detail = (f"{self.teams[team]} picked {self.catalog.name(partner)} in "
                      f"{together}/{with_champ} drafts with this champion and {without}/{without_champ} "
                      f"without it. Together they had {record_text(pair)}. Historical association.")
            match = reason("Disrupt an open pairing", detail, points,
                           f"Disrupts a pairing with {self.catalog.name(partner)} ({pair[0]}/{pair[1]} wins).")
            if best is None or match["points"] > best["points"]:
                best = match
        return best

    def versus_records(self, cid, rivals, lane_roles=None):
        outcomes, lanes = [], []
        catalog = self.catalog
        for rival in rivals:
            key = ordered_pair(cid, rival)
            wins, n = self.data["versus"].get(key, (0, 0))
            if n:
                record = (wins if cid < rival else n - wins, n)
                outcomes.append(reason("Head-to-head game results", f"Against {catalog.name(rival)}: "
                                       f"{record_text(record)} across all roles.",
                                       rate_points(record, .5, 25, 2, 8),
                                       f"Won {record[0]} of {record[1]} games against {catalog.name(rival)}."))
            roles = set(catalog.by_id.get(cid, {}).get("roles", ())) & set(
                catalog.by_id.get(rival, {}).get("roles", ())) & LANING_ROLES
            if lane_roles is not None:
                roles &= lane_roles.get(rival, set())
            for role in sorted(roles):
                gold, games = self.data["lane"].get(f"{role}|{key}", (0, 0))
                if games:
                    average = (gold if cid < rival else -gold) / games
                    shrunk = average * games / (games + 12)
                    points = min(.6, max(-.6, shrunk / 700)) if games >= 5 else 0.0
                    lanes.append(reason("Inferred lane gold", f"{role} against {catalog.name(rival)}: "
                                        f"{average:+,.0f} gold around 15 min ({games} games). "
                                        "Roles inferred from the recorded compositions.",
                                        points, f"Averaged {average:+,.0f} gold near 15 min against "
                                        f"{catalog.name(rival)} in {games} inferred {role} matchups."))
        # Each category contributes its strongest supported result. Show sparse
        # results for context when no comparison reaches the minimum sample.
        for group in (outcomes, lanes):
            if group:
                yield max(group, key=lambda row: abs(row["points"]))

    def evaluate(self, cid, kind, ours, theirs, available):
        us, them = self.teams
        team, partners, rivals = (us, ours, theirs) if kind == "pick" else (them, theirs, ours)
        signals = [dict(row, category=CATEGORIES[0]) for row in self.champion_records(cid, team)]
        signals.extend(dict(row, category=CATEGORIES[1]) for row in self.pair_records(cid, partners, team, kind))
        signals.extend(dict(row, category=CATEGORIES[2] if row["label"] == "Head-to-head game results" else CATEGORIES[3])
                       for row in self.versus_records(cid, rivals))
        if kind == "ban":
            disrupt = self.partner_dependency(cid, available, team)
            if disrupt:
                signals.append(dict(disrupt, category=CATEGORIES[1]))
        raw = evidence_points(signals)
        capped = scouting_points(signals, CATEGORIES)
        if raw != capped:
            signals.append(reason("Scouting adjustment limit", "Limits the influence of historical evidence.", capped - raw))
        return signals


def scouting_points(rows, categories):
    return min(2.0, max(-2.0, evidence_points(row for row in rows if row.get("category") in categories)))


def evidence_points(rows):
    return round(sum(row["points"] for row in rows), 3)

