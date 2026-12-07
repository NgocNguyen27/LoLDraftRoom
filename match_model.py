"""Local GRID match model and score decomposition."""

from hashlib import file_digest
import json
from math import exp, log

MODEL_VERSION = 1
MODEL_FILE = "grid-draft-model.json"
ELO_LOGIT = log(10.0) / 400.0
BASE_KEYS = ("Team strength", "Roster strength", "Map side")
DRAFT_KEYS = ("Composition", "Known pairings", "Team familiarity", "Targeted bans",
              "Champion form", "Patch form", "Player comfort")


def sigmoid(value):
    return 1.0 / (1.0 + exp(-max(-30.0, min(30.0, value))))


def elo_feature(our_rating, their_rating):
    return ELO_LOGIT * (our_rating - their_rating)


def player_value(player):
    rating, appearances = player
    return 1500.0 + (rating - 1500.0) * appearances / (appearances + 12)


def lineup_value(lineup, ratings):
    if len(lineup) != 5:
        return None
    return sum(player_value(ratings.get(player, (1500.0, 0))) for player in lineup) / 5


def strength_features(team_a, team_b, side, lineup_a, lineup_b, team_ratings, player_ratings):
    ours = lineup_value(lineup_a, player_ratings)
    theirs = lineup_value(lineup_b, player_ratings)
    return {
        "Team strength": elo_feature(team_ratings.get(team_a, 1500.0), team_ratings.get(team_b, 1500.0)),
        "Roster strength": elo_feature(ours, theirs) if ours is not None and theirs is not None else 0.0,
        "Map side": {"blue": 1.0, "red": -1.0}.get(side, 0.0),
    }


def assigned_comfort(picks, lineup, profiles):
    # A player's draft comfort can count for at most one champion in a lineup.
    if not picks or len(lineup) != 5:
        return 0.0
    assignments = {0: 0.0}
    for champion in picks:
        next_assignments = {}
        for slot, player in enumerate(lineup):
            games, counts = profiles.get(player, (0, {}))
            value = counts.get(champion, 0) / (games + 8)
            bit = 1 << slot
            for used, total in assignments.items():
                if not used & bit:
                    key = used | bit
                    next_assignments[key] = max(total + value, next_assignments.get(key, 0.0))
        assignments = next_assignments
    return max(assignments.values(), default=0.0)


def draft_features(factors, our_picks, their_picks, our_lineup, their_lineup,
                   player_profiles, champion_form, patch_form):
    def contrast(source):
        return sum(source.get(champion, 0.0) for champion in our_picks) - sum(
            source.get(champion, 0.0) for champion in their_picks)

    return {
        "Composition": sum(factors[key] for key in ("Role coverage", "Engage", "Frontline", "Damage mix")) / 10.0,
        "Known pairings": factors["Known pairings"] / 4.0,
        "Team familiarity": factors["Team familiarity"] / 8.0,
        "Targeted bans": factors["Targeted bans"] / 4.0,
        "Champion form": 3.0 * contrast(champion_form),
        "Patch form": 3.0 * contrast(patch_form),
        "Player comfort": (assigned_comfort(our_picks, our_lineup, player_profiles)
                           - assigned_comfort(their_picks, their_lineup, player_profiles)),
    }


def weighted_sum(weights, values):
    return sum(weight * values[key] for key, weight in weights.items())


class GridMatchup:
    """Pre-draft estimates and a separate draft contribution for one matchup."""

    def __init__(self, model, team_a, team_b, side):
        self.model = model
        self.ours = model["lineups"].get(team_a, [])
        self.theirs = model["lineups"].get(team_b, [])
        self.strength = strength_features(team_a, team_b, side, self.ours, self.theirs,
                                          model["teams"], model["players"])
        self.has_lineups = len(self.ours) == len(self.theirs) == 5

    def draft_contributions(self, factors, our_picks, their_picks):
        model = self.model
        features = draft_features(factors, our_picks, their_picks, self.ours, self.theirs,
                                  model["profiles"], model["champion_form"], model["patch_form"])
        return {key: model["combined"][key] * value for key, value in features.items()}

    def outlook(self, draft):
        model = self.model
        baseline = sigmoid(weighted_sum(model["strength"], self.strength))
        adjusted = sigmoid(weighted_sum({key: model["combined"][key] for key in BASE_KEYS}, self.strength)
                           + sum(draft.values()))
        return {"strength": round(100 * baseline, 1), "adjusted": round(100 * adjusted, 1),
                "rostersKnown": self.has_lineups, "dataThrough": model["data_through"],
                "draftValidated": model["validation"]["draft_supported"]}


def grid_matchup(model, config):
    if not model or config["source"] != "grid":
        return None
    a, b = config["team"].casefold(), config["opponent"].casefold()
    if a not in model["teams"] or b not in model["teams"]:
        return None
    return GridMatchup(model, a, b, config["side"])


def grid_database_signature(path):
    with path.open("rb") as database:
        return file_digest(database, "sha256").hexdigest()


def load_model(path, grid_path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        # Avoid applying a model's snapshots to a different historical import.
        if data["version"] != MODEL_VERSION or data["database_sha256"] != grid_database_signature(grid_path):
            return None
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None
