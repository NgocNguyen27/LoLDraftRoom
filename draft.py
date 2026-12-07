"""Deterministic tournament draft transitions shared by click and chat input."""

import re

SIDES = ("blue", "red")
# A is the team with first selection order, independently of map side.
PHASES = (("ban", "ABABAB"), ("pick", "ABBAAB"), ("ban", "BABA"), ("pick", "BAAB"))
ACTIONS = [(phase + 1, kind, order) for phase, (kind, sides) in enumerate(PHASES) for order in sides]


def default_state():
    return {"config": {"team": "Cloud9 Kia", "opponent": "FlyQuest", "side": "blue",
                       "first": "blue", "format": 3, "fearless": True, "source": "demo",
                       "comfort": [], "disabled": []},
            "actions": [], "games": []}


def other(side):
    return "red" if side == "blue" else "blue"


def schedule(first):
    return [{"phase": phase, "kind": kind, "side": first if order == "A" else other(first)}
            for phase, kind, order in ACTIONS]


def blocked(state):
    result = {cid: "Event restriction" for cid in state["config"]["disabled"]}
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


def next_move(state):
    if finished(state) or len(state["actions"]) == len(ACTIONS):
        return None
    return schedule(state["config"]["first"])[len(state["actions"])]


def _append(state, cid, catalog, kind=None, side=None):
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
    reason = blocked(state).get(cid)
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
    config = _clean_config(raw.get("config", {}), catalog)
    state["config"] = config.copy()
    games = raw.get("games", [])
    if not isinstance(games, list) or len(games) > config["format"]:
        raise ValueError("Invalid series history.")
    for game in games:
        side, first = game["side"], game["first"]
        if side not in SIDES or first not in SIDES or game["winner"] not in ("us", "them"):
            raise ValueError("Invalid game settings.")
        if finished(state):
            raise ValueError("The series already has a winner.")
        state["config"].update(side=side, first=first, disabled=[])
        _replay(state, game["actions"], catalog)
        if len(state["actions"]) != len(ACTIONS):
            raise ValueError("Archived games need a complete draft.")
        state["games"].append({"side": side, "first": first, "winner": game["winner"], "actions": state["actions"]})
        state["actions"] = []
    state["config"] = config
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
        config = _clean_config(operation["config"], catalog)
        current = state["config"]
        matchup_changed = any(current[k].casefold() != config[k].casefold() for k in ("team", "opponent"))
        if matchup_changed and (state["actions"] or state["games"]):
            if operation.get("resetMatchup") is not True:
                raise ValueError("Start a new series to change the teams in an active draft.")
            return validate({"config": config}, catalog)
        if state["actions"] and any(current[k] != config[k] for k in ("side", "first")):
            raise ValueError("Change map side or first pick between drafts, or clear the current draft.")
        if state["games"] and any(current[k] != config[k] for k in ("format", "fearless")):
            raise ValueError("Start a new series to change the series rules.")
        state = validate({**state, "config": config}, catalog)
    elif kind == "finish":
        winner = operation.get("winner")
        if len(state["actions"]) != len(ACTIONS) or winner not in ("us", "them"):
            raise ValueError("Complete the draft and select the winner.")
        current = state["config"]
        state["games"].append({"actions": state["actions"], "side": current["side"], "first": current["first"], "winner": winner})
        state["actions"] = []
    elif kind == "new-game":
        state["actions"] = []
    elif kind == "new-series":
        state.update(actions=[], games=[])
    elif kind != "inspect":
        raise ValueError("Unknown draft operation.")
    return state


def view(state):
    return {"state": state, "order": schedule(state["config"]["first"]), "next": next_move(state),
            "blocked": blocked(state), "wins": wins(state), "finished": finished(state)}
