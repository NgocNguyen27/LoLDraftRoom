"""Deterministic tournament draft transitions shared by click and chat input."""

import re

from draft_room.domain.tournament_patches import LCS_PATCHES, patch_restrictions

SIDES = ("blue", "red")
CHOICES = {"side": SIDES, "order": ("first", "second")}
# A is the team with first selection order, independently of map side.
PHASES = (("ban", "ABABAB"), ("pick", "ABBAAB"), ("ban", "BABA"), ("pick", "BAAB"))
ACTIONS = [(phase + 1, kind, order) for phase, (kind, sides) in enumerate(PHASES) for order in sides]


def default_state():
    return {"config": {"team": "Cloud9 Kia", "opponent": "FlyQuest", "side": "blue",
                       "first": "blue", "format": 3, "fearless": True, "source": "demo",
                       "comfort": [], "disabled": [], "rules": "manual", "patch": "", "plannedPick": ""},
            "actions": [], "games": [], "choice": None}


def other(side):
    return "red" if side == "blue" else "blue"


def schedule(first):
    return [{"phase": phase, "kind": kind, "side": first if order == "A" else other(first)}
            for phase, kind, order in ACTIONS]


def blocked(state, catalog=None):
    config = state["config"]
    result = patch_restrictions(config.get("patch"), catalog.by_id.keys() if catalog is not None else None)
    result.update({cid: "Event restriction" for cid in config["disabled"]})
    if state["config"]["fearless"]:
        for number, game in enumerate(state["games"], 1):
            for move in game["actions"]:
                if move["kind"] == "pick":
                    result.setdefault(move["id"], f"Fearless · Game {number}")
    for move in state["actions"]:
        if move["id"]:
            result[move["id"]] = "Picked this game" if move["kind"] == "pick" else "Banned this game"
    return result


def wins(state):
    return {side: sum(game["winner"] == side for game in state["games"]) for side in ("us", "them")}


def finished(state):
    return max(wins(state).values()) >= state["config"]["format"] // 2 + 1


def _other_team(team):
    return "them" if team == "us" else "us"


def _uses_right_of_choice(state):
    return state["config"].get("rules") == "lcs" and bool(state["games"]) and not finished(state)


def choice_turn(state):
    if not _uses_right_of_choice(state):
        return None
    winner = state["games"][-1]["winner"]
    choice = state.get("choice")
    if choice is None:
        return {"team": _other_team(winner), "axis": None, "previous": None}
    if choice["remaining"] is None:
        axis = "order" if choice["axis"] == "side" else "side"
        return {"team": winner, "axis": axis, "previous": choice}
    return None


def _choice_settings(state, choice):
    winner = state["games"][-1]["winner"]
    loser = _other_team(winner)
    side_chosen_first = choice["axis"] == "side"
    side_team = loser if side_chosen_first else winner
    side = choice["value"] if side_chosen_first else choice["remaining"]
    order_team = winner if side_chosen_first else loser
    order = choice["remaining"] if side_chosen_first else choice["value"]
    first_team = order_team if order == "first" else _other_team(order_team)
    our_side = side if side_team == "us" else other(side)
    return {"side": our_side, "first": our_side if first_team == "us" else other(our_side)}


def next_move(state):
    if finished(state) or len(state["actions"]) == len(ACTIONS) or choice_turn(state):
        return None
    return schedule(state["config"]["first"])[len(state["actions"])]


def _append(state, cid, catalog, kind=None, side=None):
    if choice_turn(state):
        raise ValueError("Complete Right of Choice before recording bans or picks.")
    turn = next_move(state)
    if turn is None:
        raise ValueError("This draft is complete.")
    if (kind and turn["kind"] != kind) or (side and turn["side"] != side):
        who = "our team" if turn["side"] == state["config"]["side"] else "the opponent"
        raise ValueError(f"The next action is a {turn['kind']} by {who}.")
    if cid is None and turn["kind"] != "ban":
        raise ValueError("A pick needs a champion.")
    if cid is not None and cid not in catalog.by_id:
        raise ValueError("That champion is outside the active catalog.")
    reason = blocked(state, catalog).get(cid)
    if reason:
        raise ValueError(f"{catalog.name(cid)} is unavailable. {reason}.")
    state["actions"].append({**turn, "id": cid})


def _clean_config(raw, catalog):
    config = default_state()["config"]
    for field in ("team", "opponent"):
        name = raw.get(field, config[field])
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Enter the name of each team.")
        config[field] = name.strip()[:60]
    if config["team"].casefold() == config["opponent"].casefold():
        raise ValueError("Choose two different teams.")
    for field in ("side", "first"):
        value = raw.get(field, config[field])
        if value not in SIDES:
            raise ValueError("Choose blue or red for each side setting.")
        config[field] = value
    value = raw.get("format", 3)
    if value not in (1, 3, 5):
        raise ValueError("Choose best of 1, 3, or 5.")
    config.update(format=value, fearless=raw.get("fearless", True) is True,
                  source="grid" if raw.get("source") == "grid" else "demo")
    # Saved drafts from before LCS mode used manual side and draft order.
    rules, patch = raw.get("rules", "manual"), raw.get("patch", "")
    if rules not in ("manual", "lcs"):
        raise ValueError("Choose a supported draft ruleset.")
    if patch not in ("", *LCS_PATCHES):
        raise ValueError("Choose a supported tournament patch.")
    config.update(rules=rules, patch=patch)
    planned = raw.get("plannedPick", "")
    if not isinstance(planned, str) or (planned and planned not in catalog.by_id):
        raise ValueError("Choose a valid planned pick.")
    config["plannedPick"] = planned
    for field in ("comfort", "disabled"):
        values = raw.get(field, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or v not in catalog.by_id for v in values):
            raise ValueError(f"Invalid champions in {field}.")
        config[field] = list(dict.fromkeys(values))
    return config


def _replay(state, actions, catalog):
    if not isinstance(actions, list) or len(actions) > len(ACTIONS):
        raise ValueError("Invalid draft sequence.")
    for action in actions:
        _append(state, action["id"], catalog, action["kind"], action["side"])


def validate(raw, catalog):
    if not isinstance(raw, dict):
        raise ValueError("Invalid draft state.")
    state = default_state()
    raw_config = raw.get("config", {})
    config = _clean_config(raw_config, catalog)
    state["config"] = config.copy()
    games = raw.get("games", [])
    if not isinstance(games, list) or len(games) > config["format"]:
        raise ValueError("Invalid series history.")
    if not games and "rules" not in raw_config:
        config["rules"] = "lcs"
    for game in games:
        side, first = game["side"], game["first"]
        if side not in SIDES or first not in SIDES or game["winner"] not in ("us", "them"):
            raise ValueError("Invalid game settings.")
        if finished(state):
            raise ValueError("The series already has a winner.")
        state["config"].update(side=side, first=first, disabled=[], rules="manual")
        _replay(state, game["actions"], catalog)
        if len(state["actions"]) != len(ACTIONS):
            raise ValueError("Archived games need a complete draft.")
        state["games"].append({"side": side, "first": first, "winner": game["winner"], "actions": state["actions"]})
        state["actions"] = []
    state["config"] = config
    choice = raw.get("choice")
    if choice is not None:
        if not _uses_right_of_choice(state) or not isinstance(choice, dict):
            raise ValueError("Right of Choice is unavailable for this game.")
        axis, value, remaining = choice.get("axis"), choice.get("value"), choice.get("remaining")
        if axis not in ("side", "order") or value not in CHOICES[axis]:
            raise ValueError("Choose a valid map side or draft position.")
        remaining_axis = "order" if axis == "side" else "side"
        if remaining is not None and remaining not in CHOICES[remaining_axis]:
            raise ValueError("Choose a valid remaining option.")
        state["choice"] = {"axis": axis, "value": value, "remaining": remaining}
        if remaining is not None and any(config[key] != chosen
                                         for key, chosen in _choice_settings(state, state["choice"]).items()):
            raise ValueError("Map side and draft position must match Right of Choice.")
    _replay(state, raw.get("actions", []), catalog)
    return state


COMMAND = re.compile(
    r"^\s*(?:(our team|our|ours|we|us|enemy|opponent|they|them|blue|red)\s+)?"
    r"(?:lock in\s+)?(bann?ed|banns?|banning|ban|picked|picks?|picking)\s+"
    r"(?:(?:champion|champ)\s+)?(.+?)\s*[.!]?\s*$", re.I,
)


def chat_moves(state, message, catalog):
    parts = re.split(r"\s*(?:,|;|\n|\bthen\b|\band\s+(?=(?:opponent|enemy|we|our|blue|red|pick|ban)\b))\s*", message, flags=re.I)
    initial_side = None
    moves = []
    for part in filter(None, parts):
        match = COMMAND.fullmatch(part)
        if not match:
            if moves:
                raise ValueError(f"Could not read “{part}” as a pick or ban. No actions were saved.")
            return []
        who, verb, text = match.groups()
        kind = "ban" if verb.lower().startswith("ban") else "pick"
        our_side = state["config"]["side"]
        if who:
            who = who.lower()
            initial_side = who if who in SIDES else (our_side if who in ("we", "us", "our", "ours", "our team") else other(our_side))
        cid = catalog.resolve(text)
        if not cid and not (kind == "ban" and text.casefold() in ("skip", "none", "no ban")):
            raise ValueError(f"Champion “{text}” wasn’t found. No actions were saved.")
        if not cid and kind == "ban":
            cid = None
        moves.append((cid, kind, initial_side))
    return moves


def transition(state, operation, catalog):
    kind = operation.get("type")
    if kind == "apply":
        _append(state, operation.get("id"), catalog, kind=operation.get("kind"), side=operation.get("side"))
    elif kind == "chat":
        moves = chat_moves(state, operation["text"], catalog)
        for champion, action, side in moves:
            _append(state, champion, catalog, action, side)
    elif kind == "undo":
        if state["actions"]:
            state["actions"].pop()
    elif kind == "settings":
        current = state["config"]
        config = _clean_config({**current, **operation["config"]}, catalog)
        matchup_changed = any(current[k].casefold() != config[k].casefold() for k in ("team", "opponent"))
        if matchup_changed and (state["actions"] or state["games"]):
            if operation.get("resetMatchup") is not True:
                raise ValueError("Start a new series to change the teams in an active draft.")
            return validate({"config": config}, catalog)
        if state["actions"] and any(current[k] != config[k] for k in ("side", "first")):
            raise ValueError("Change map side or first pick between drafts, or clear the current draft.")
        if state["games"] and any(current[k] != config[k] for k in ("format", "fearless")):
            raise ValueError("Start a new series to change the series rules.")
        if (state["games"] or state["actions"]) and current.get("patch", "") != config["patch"]:
            raise ValueError("Start a new series to change the tournament patch.")
        if state["actions"] and current.get("rules", "manual") != config["rules"]:
            raise ValueError("Change the ruleset between drafts, or clear the current draft.")
        if state["games"] and config["rules"] == "lcs" and any(current[k] != config[k] for k in ("side", "first")):
            raise ValueError("Use Right of Choice to set side and draft order after Game 1.")
        choice = state.get("choice") if config["rules"] == "lcs" else None
        state = validate({**state, "config": config, "choice": choice}, catalog)
    elif kind == "choose":
        turn = choice_turn(state)
        if not turn or operation.get("team") != turn["team"]:
            raise ValueError("It is not that team's turn to choose.")
        axis, value = operation.get("axis"), operation.get("value")
        if axis not in ("side", "order") or value not in CHOICES[axis]:
            raise ValueError("Choose a valid map side or draft position.")
        if turn["axis"] is None:
            state["choice"] = {"axis": axis, "value": value, "remaining": None}
        else:
            if axis != turn["axis"]:
                raise ValueError("Choose the remaining option.")
            state["choice"]["remaining"] = value
            state["config"].update(_choice_settings(state, state["choice"]))
    elif kind == "finish":
        winner = operation.get("winner")
        if len(state["actions"]) != len(ACTIONS) or winner not in ("us", "them"):
            raise ValueError("Complete the draft and select the winner.")
        current = state["config"]
        state["games"].append({"actions": state["actions"], "side": current["side"], "first": current["first"], "winner": winner})
        state["actions"] = []
        state["choice"] = None
    elif kind == "new-game":
        state["actions"] = []
    elif kind == "new-series":
        state.update(actions=[], games=[], choice=None)
    elif kind != "inspect":
        raise ValueError("Unknown draft operation.")
    return state


def view(state, catalog=None):
    return {"state": state, "order": schedule(state["config"]["first"]), "next": next_move(state),
            "blocked": blocked(state, catalog), "wins": wins(state), "finished": finished(state),
            "choiceTurn": choice_turn(state)}
