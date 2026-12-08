import csv
from io import BytesIO
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from zstandard import ZstdCompressor

from draft_room.web.server import App
from draft_room.backtests.recommendations import BASELINE, FULL, ordered_ranks, prepare
from draft_room.web.chatgpt import Accounts, AccountError, ISSUER, PLAN_SCOPE, TOKEN_URL, b64
from draft_room.analysis.coach import recommendation_reasons
from draft_room.domain.state import ACTIONS, blocked, choice_turn, default_state, next_move, schedule, transition, validate
from draft_room.analysis.draft_strategy import DraftStrategy, RolePlans, composition_profile
from draft_room.analysis.duo_priority import DuoPlanner
from draft_room.grid.evaluate import Game, observations
from draft_room.analysis.fearless_strategy import evaluate_fearless, future_games
from draft_room.grid.scouting import fixed_roles, gold_snapshots, ordered_pair
from draft_room.grid.history import analytics_history, import_grid, status
from draft_room.grid.lane_scouting import sample_series
from draft_room.analysis.pick_priority import PickPriority
from draft_room.analysis.ranking_policy import LEGACY, rank_components, scout_breakdown, scout_score, scout_totals
from draft_room.analysis.recommend_evidence import CATEGORIES, Scouting, evidence_points, reason
from draft_room.analysis.match_model import BASE_KEYS, DRAFT_KEYS, GridMatchup


class DraftTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.app = App("http://127.0.0.1:8765", True, self.path, self.path / "grid.sqlite3")
        self.catalog = self.app.catalog

    def fill_draft(self, state):
        available = iter(cid for cid in self.catalog.by_id if cid not in blocked(state))
        for _ in ACTIONS:
            transition(state, {"type": "apply", "id": next(available)}, self.catalog)

    def test_first_selection_and_snake_order(self):
        state = default_state()
        state["config"]["first"] = "red"
        self.assertEqual(next_move(state)["side"], "red")
        self.assertEqual("".join(turn["side"][0] for turn in schedule("blue")),
                         "brbrbrbrrbbrrbrbrbbr")

    def test_click_and_chat_share_turns_and_legality(self):
        state = default_state()
        first = self.app.draft({"state": state, "operation": {"type": "apply", "id": "Ahri"}}, "")
        result = self.app.draft({"state": first["state"], "operation": {"type": "chat", "text": "opponent bann Sejuani"}}, "")
        self.assertEqual([a["id"] for a in result["state"]["actions"]], ["Ahri", "Sejuani"])
        self.assertEqual(result["next"]["side"], "blue")
        self.assertTrue(all(rec["id"] not in result["blocked"] for rec in result["analysis"]["recommendations"]))
        with self.assertRaisesRegex(ValueError, "next action"):
            self.app.draft({"state": state, "operation": {"type": "chat", "text": "opponent ban Ahri"}}, "")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.app.draft({"state": first["state"], "operation": {"type": "apply", "id": "Ahri"}}, "")
        self.assertEqual(len(first["state"]["actions"]), 1)

    def test_fearless_locks_both_teams_and_releases_bans(self):
        state = default_state()
        self.fill_draft(state)
        picks = [move["id"] for move in state["actions"] if move["kind"] == "pick"]
        bans = [move["id"] for move in state["actions"] if move["kind"] == "ban"]
        transition(state, {"type": "finish", "winner": "us"}, self.catalog)
        state = validate(state, self.catalog)
        self.assertEqual(len(picks), 10)
        self.assertTrue(set(picks) <= set(blocked(state)))
        self.assertFalse(set(bans) & set(blocked(state)))
        self.fill_draft(state)
        transition(state, {"type": "finish", "winner": "us"}, self.catalog)
        self.assertIsNone(next_move(validate(state, self.catalog)))

    def test_lcs_choices_gate_draft_and_follow_previous_loser(self):
        state = default_state()
        state["config"].update(rules="lcs")
        self.fill_draft(state)
        past_picks = {move["id"] for move in state["actions"] if move["kind"] == "pick"}
        transition(state, {"type": "finish", "winner": "us"}, self.catalog)
        initial = self.app.full_state(state)
        self.assertIsNone(initial["next"])
        self.assertEqual(initial["choiceTurn"]["team"], "them")
        self.assertEqual(initial["analysis"]["recommendations"], [])
        with self.assertRaisesRegex(ValueError, "Complete Right of Choice"):
            transition(state, {"type": "apply", "id": "Ahri"}, self.catalog)
        with self.assertRaisesRegex(ValueError, "not that team's turn"):
            transition(state, {"type": "choose", "team": "us", "axis": "side", "value": "red"}, self.catalog)
        transition(state, {"type": "choose", "team": "them", "axis": "side", "value": "blue"}, self.catalog)
        state = validate(json.loads(json.dumps(state)), self.catalog)
        self.assertEqual((choice_turn(state)["team"], choice_turn(state)["axis"]), ("us", "order"))
        with self.assertRaisesRegex(ValueError, "remaining option"):
            transition(state, {"type": "choose", "team": "us", "axis": "side", "value": "red"}, self.catalog)
        result = self.app.draft({"state": state, "operation": {
            "type": "choose", "team": "us", "axis": "order", "value": "first"
        }}, "")
        state = validate(result["state"], self.catalog)
        self.assertEqual((state["config"]["side"], state["config"]["first"]), ("red", "red"))
        self.assertEqual(result["next"]["side"], "red")
        self.assertTrue(past_picks <= set(result["blocked"]))
        self.assertTrue(result["analysis"]["recommendations"])
        self.fill_draft(state)
        transition(state, {"type": "finish", "winner": "them"}, self.catalog)
        self.assertEqual(choice_turn(state)["team"], "us")
        transition(state, {"type": "choose", "team": "us", "axis": "order", "value": "second"}, self.catalog)
        transition(state, {"type": "choose", "team": "them", "axis": "side", "value": "red"}, self.catalog)
        state = validate(state, self.catalog)
        self.assertEqual((state["config"]["side"], state["config"]["first"]), ("blue", "red"))
        self.fill_draft(state)
        transition(state, {"type": "finish", "winner": "us"}, self.catalog)
        self.assertIsNone(choice_turn(validate(state, self.catalog)))

    def test_tournament_patch_presets_enforce_release_and_rework_restrictions(self):
        self.catalog.install([*self.catalog.rows,
                              {"id": "Locke", "name": "Locke", "key": "", "roles": [], "image": ""},
                              {"id": "Jade_Ahri", "name": "Jade Ahri", "key": "", "roles": [], "image": ""}],
                             None)
        state = transition(default_state(), {"type": "settings", "config": {
            "patch": "26.6", "disabled": ["Ahri"],
        }}, self.catalog)
        result = self.app.full_state(state)
        self.assertIn("rework", result["blocked"]["Shyvana"])
        self.assertIn("roster", result["blocked"]["Locke"])
        self.assertIn("roster", result["blocked"]["Jade_Ahri"])
        self.assertEqual(result["blocked"]["Ahri"], "Event restriction")
        for key in ("recommendations", "opponentRecommendations"):
            self.assertTrue(result["analysis"][key])
            self.assertFalse({row["id"] for row in result["analysis"][key]} & result["blocked"].keys())
        with self.assertRaisesRegex(ValueError, "Major rework restriction"):
            transition(state, {"type": "apply", "id": "Shyvana"}, self.catalog)
        state = transition(state, {"type": "settings", "config": {"patch": "26.13"}}, self.catalog)
        with self.assertRaisesRegex(ValueError, "New champion restriction"):
            transition(state, {"type": "apply", "id": "Locke"}, self.catalog)
        state = transition(state, {"type": "settings", "config": {"patch": "26.14"}}, self.catalog)
        transition(state, {"type": "apply", "id": "Locke"}, self.catalog)
        validate(state, self.catalog)
        with self.assertRaisesRegex(ValueError, "Start a new series"):
            transition(state, {"type": "settings", "config": {"patch": "26.13"}}, self.catalog)

    def test_grid_flex_lanes_update_from_picks_and_undo(self):
        roles = {"archive": {"Cassiopeia": {"Mid": 72, "Bot": 2, "Top": 2}, "Xayah": {"Bot": 177}},
                 "teams": {"cloud9 kia": {"Cassiopeia": {"Mid": 7, "Bot": 2}}}}
        self.app.role_scouting = roles
        state = default_state()
        state["config"]["source"] = "grid"
        for _ in range(6):
            transition(state, {"type": "apply", "id": None}, self.catalog)
        for cid in ("Cassiopeia", "Leblanc", "Qiyana"):
            transition(state, {"type": "apply", "id": cid}, self.catalog)
        lane = self.app.full_state(state)["analysis"]["lanes"]["blue"]["Cassiopeia"]
        self.assertEqual((lane["role"], lane["flex"], lane["locked"]), ("Mid", ["Bot"], False))
        transition(state, {"type": "apply", "id": "Xayah"}, self.catalog)
        lane = self.app.full_state(state)["analysis"]["lanes"]["blue"]["Cassiopeia"]
        self.assertEqual((lane["role"], lane["flex"], lane["locked"]), ("Mid", [], True))
        transition(state, {"type": "undo"}, self.catalog)
        lane = self.app.full_state(state)["analysis"]["lanes"]["blue"]["Cassiopeia"]
        self.assertEqual(lane["flex"], ["Bot"])

    def test_high_edge_flex_stays_in_the_optional_slot(self):
        self.app.role_scouting = {"archive": {"Cassiopeia": {"Mid": 72, "Bot": 8}, "Orianna": {"Mid": 30},
                                             "Xayah": {"Bot": 80}},
                                  "lowSupport": {"Bot|Xayah": (0, 8, 8)}}
        state = default_state()
        state["config"]["source"] = "grid"
        for _ in range(6):
            transition(state, {"type": "apply", "id": None}, self.catalog)
        for cid in ("Orianna", "Leblanc", "Qiyana"):
            transition(state, {"type": "apply", "id": cid}, self.catalog)
        with patch("draft_room.analysis.coach.projected_factors", return_value=({"Composition": 0.0}, True, {})):
            baseline = self.app.full_state(state)["analysis"]["recommendations"]
        self.assertEqual(len(baseline), 4)
        self.assertTrue(all(row["primaryLane"] != "Mid" for row in baseline[:3]))

        def projection(prefix, *_):
            moves = prefix["actions"]
            score = 5.0 if len(moves) == len(state["actions"]) + 1 and moves[-1]["id"] == "Cassiopeia" else 0.0
            return {"Composition": score}, True, {}

        with patch("draft_room.analysis.coach.projected_factors", side_effect=projection):
            cards = self.app.full_state(state)["analysis"]["recommendations"]
        self.assertEqual([row["id"] for row in cards[:3]], [row["id"] for row in baseline[:3]])
        self.assertEqual(cards[3]["id"], "Cassiopeia")
        self.assertIn("Cassiopeia Bot", cards[3]["optionalFlex"])
        self.assertEqual(cards[3]["draftDelta"], 5.0)
        self.assertEqual(len({row["id"] for row in cards}), len(cards))

    def test_flex_note_appears_on_a_ranked_pick_without_affecting_score(self):
        state = default_state()
        state["config"].update(source="grid", comfort=["Cassiopeia"])
        for _ in range(6):
            transition(state, {"type": "apply", "id": None}, self.catalog)
        self.app.role_scouting = {"archive": {"Cassiopeia": {"Mid": 72}}}
        with patch("draft_room.analysis.coach.projected_factors", return_value=({"Composition": 0.0}, True, {})):
            baseline = self.app.full_state(state)["analysis"]["recommendations"][:3]
            self.app.role_scouting["archive"]["Cassiopeia"]["Bot"] = 8
            ranked = self.app.full_state(state)["analysis"]["recommendations"][:3]
        self.assertEqual([(row["id"], row["rankScore"]) for row in baseline],
                         [(row["id"], row["rankScore"]) for row in ranked])
        cassiopeia = next(row for row in ranked if row["id"] == "Cassiopeia")
        self.assertEqual(cassiopeia["primaryLane"], "Mid")
        self.assertEqual(cassiopeia["strategyPoints"], 0)
        note = cassiopeia["cardReasons"][-1]
        self.assertEqual(note["label"], "Flex option")
        self.assertIn("Cassiopeia Bot", note["text"])
        self.assertTrue(note["context"])

    def test_strategy_explains_flex_protection_pool_pressure_and_low_support(self):
        config = default_state()["config"]
        config["plannedPick"] = "Cassiopeia"
        evidence = {
            "archive": {"Cassiopeia": {"Mid": 72, "Bot": 2}, "Leblanc": {"Mid": 29}, "Vex": {"Mid": 8}},
            "teams": {"flyquest": {"Leblanc": {"Mid": 6}, "Orianna": {"Mid": 4}}},
            "lane": {"Mid|Cassiopeia|Leblanc": (-3000, 6), "Mid|Leblanc|Vex": (-300, 6)},
            "lowSupport": {"Mid|Vex": (-120, 8, 7)},
        }
        strategy = DraftStrategy(self.catalog, evidence, config, ["Cassiopeia"], ["Leblanc"], {"Vex"})
        rows = {row["label"]: row for row in strategy.pick("Vex")}
        self.assertIn("move Cassiopeia Bot", rows["Flex away from counter"]["detail"])
        self.assertIn("7/8", rows["Can hold with less jungle attention"]["detail"])
        strategy = DraftStrategy(self.catalog, evidence, config, [], ["Ornn"], {"Cassiopeia", "Leblanc", "Orianna"})
        self.assertEqual({row["label"] for row in strategy.ban("Leblanc")},
                         {"Protect the pick", "Squeeze the role pool"})
        self.assertIn("Hypercarry + four protectors", composition_profile(["Jinx", "Lulu", "Ivern", "Shen", "Karma"]))
        plans = RolePlans(self.catalog, evidence, config["team"], "")
        self.assertEqual(plans.tags(["Cassiopeia"])["Cassiopeia"]["flex"], ["Bot"])

    def test_api_key_uses_openai_only_for_enabled_strategy_questions(self):
        key = "sk-synthetic-draft-fixture"
        browser = "first-browser"
        self.app.accounts.set_api_key(browser, key)
        auth = self.app.accounts.status(browser)
        self.assertTrue(auth["ready"])
        self.assertEqual(auth["provider"], "openai-api")
        self.assertNotIn(key, json.dumps(auth))
        self.assertNotIn(key, self.app.accounts.path.read_text(encoding="utf-8"))
        self.assertFalse(self.app.accounts.status("other-browser")["ready"])
        state = default_state()
        state["config"]["source"] = "grid"
        events = [
            {"type": "response.output_text.delta", "delta": "Consider the exposed mid lane."},
            {"type": "response.completed"},
        ]
        stream = BytesIO(
            b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
        )
        strategy = {"type": "chat", "text": "Should I target mid lane?", "useModel": True}
        with patch("draft_room.web.chatgpt.urlopen", return_value=stream) as network:
            result = self.app.draft({"state": state, "operation": strategy}, browser)
            self.assertEqual(result["assistantMode"], "OpenAI API")
            self.assertEqual(result["assistant"], "Consider the exposed mid lane.")
            request = network.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.openai.com/v1/responses")
            self.assertEqual(request.headers["Authorization"], f"Bearer {key}")
            payload = json.loads(request.data)
            self.assertEqual(payload["model"], "gpt-5-mini")
            self.assertEqual(payload["max_output_tokens"], 1200)
            self.assertFalse(payload["store"])
            self.assertNotIn("opponentGames", payload["input"][1]["content"])
            move = {"type": "chat", "text": "we ban Ahri", "useModel": True}
            local = self.app.draft({"state": state, "operation": move}, browser)
            self.assertEqual(local["assistantMode"], "Local analysis")
            self.assertEqual(local["state"]["actions"][0]["id"], "Ahri")
            self.assertEqual(network.call_count, 1)
        self.app.accounts.sign_out(browser)
        self.assertFalse(self.app.accounts.status(browser)["ready"])

    def test_api_key_failure_keeps_local_analysis(self):
        key = "sk-synthetic-draft-fixture"
        browser = "first-browser"
        self.app.accounts.set_api_key(browser, key, "gpt-4.1-mini")
        with self.assertRaises(AccountError):
            self.app.accounts.set_api_key(browser, "invalid")
        self.assertEqual(self.app.accounts.status(browser)["model"], "gpt-4.1-mini")
        failure = HTTPError("https://api.openai.com/v1/responses", 401, key, None, None)
        with patch("draft_room.web.chatgpt.urlopen", side_effect=failure):
            result = self.app.draft({"state": default_state(), "operation": {
                "type": "chat", "text": "Which champion should we ban?", "useModel": True,
            }}, browser)
        self.assertEqual(result["assistantMode"], "Local analysis")
        self.assertIn("rejected the API key", result["notice"])
        self.assertNotIn(key, json.dumps(result))

    def test_new_matchup_clears_draft_and_fearless_history_after_confirmation(self):
        state = default_state()
        self.fill_draft(state)
        transition(state, {"type": "finish", "winner": "us"}, self.catalog)
        champion = next(cid for cid in self.catalog.by_id if cid not in blocked(state))
        transition(state, {"type": "apply", "id": champion}, self.catalog)
        config = {**state["config"], "team": "T1", "opponent": "G2 Esports", "source": "grid"}
        with self.assertRaisesRegex(ValueError, "Start a new series"):
            transition(state, {"type": "settings", "config": config}, self.catalog)
        self.assertEqual(len(state["actions"]), 1)
        self.assertEqual(len(state["games"]), 1)
        updated = transition(state, {"type": "settings", "config": config, "resetMatchup": True}, self.catalog)
        self.assertEqual(updated["config"], config)
        self.assertEqual(updated["actions"], [])
        self.assertEqual(updated["games"], [])
        self.assertEqual(blocked(updated), {})

    def test_draft_option_swing_matches_the_live_score_after_the_move(self):
        state = default_state()
        current = self.app.full_state(state)
        score = current["analysis"]["draftScore"]
        self.assertTrue(score["projected"])
        self.assertTrue(score["fullProjection"])
        self.assertAlmostEqual(score["ours"] + score["opponent"], 100.0)
        options = current["analysis"]["recommendations"]
        self.assertEqual(len(options), 3)
        for suggestion in options:
            updated = self.app.draft({"state": state, "operation": {
                "type": "apply", "id": suggestion["id"],
            }}, "")["analysis"]["draftScore"]
            self.assertEqual(updated["ours"], suggestion["projectedScore"]["ours"])
            self.assertEqual(round(updated["ours"] - score["ours"], 1), suggestion["draftDelta"])
            self.assertEqual(round(updated["opponent"] - score["opponent"], 1), -suggestion["draftDelta"])
        self.assertEqual(state["actions"], [])

    def test_grid_score_separates_roster_strength_and_tracks_move_previews(self):
        state = default_state()
        state["config"]["source"] = "grid"
        players = {str(i): (1660.0, 40) for i in range(5)}
        model = {
            "teams": {"cloud9 kia": 1500.0, "flyquest": 1500.0},
            "players": players,
            "lineups": {"cloud9 kia": list(players), "flyquest": [str(i) for i in range(5, 10)]},
            "profiles": {}, "champion_form": {}, "patch_form": {},
            "strength": {key: (1.0 if key == "Roster strength" else 0.0) for key in BASE_KEYS},
            "combined": {key: 1.0 for key in BASE_KEYS + DRAFT_KEYS},
            "data_through": "2026-01-01", "validation": {"draft_supported": False},
        }
        self.app.draft_model = model
        reverse = GridMatchup(model, "flyquest", "cloud9 kia", "red")
        analysis = self.app.full_state(state)["analysis"]
        score = analysis["draftScore"]
        self.assertEqual(score["ours"] + score["opponent"], 100.0)
        self.assertGreater(score["outlook"]["strength"], 50.0)
        self.assertEqual(round(score["outlook"]["strength"] + reverse.outlook({})["strength"], 1), 100.0)
        self.assertTrue(score["outlook"]["rostersKnown"])
        self.assertFalse(score["outlook"]["draftValidated"])
        for option in analysis["recommendations"]:
            result = self.app.draft({"state": state, "operation": {"type": "apply", "id": option["id"]}}, "")
            after = result["analysis"]["draftScore"]
            self.assertEqual(after["ours"], option["projectedScore"]["ours"])
            self.assertEqual(round(after["ours"] - score["ours"], 1), option["draftDelta"])
            self.assertEqual(after["outlook"]["strength"], score["outlook"]["strength"])

    def test_backtest_history_waits_until_earlier_series_are_complete(self):
        champions = list(self.catalog.by_id)[:20]
        def game(day):
            return Game(day, "26.1", "cloud9", "flyquest", "blue", "red",
                        tuple((str(i), cid) for i, cid in enumerate(champions[:5])),
                        tuple((str(i + 5), cid) for i, cid in enumerate(champions[5:10])),
                        tuple(champions[:5]), tuple(champions[5:10]),
                        tuple(champions[10:15]), tuple(champions[15:20]), 1)

        rows, _ = observations([[game("2026-01-01"), game("2026-01-02")],
                                [game("2026-01-02")], [game("2026-01-03")]], self.catalog)
        for _, series in rows[:2]:
            for features, _ in series:
                self.assertEqual(features["Team strength"], 0.0)
                self.assertEqual(features["Roster strength"], 0.0)
                self.assertEqual(features["Player comfort"], 0.0)
        features, _ = rows[-1][1][0]
        self.assertGreater(features["Team strength"], 0.0)
        self.assertGreater(features["Roster strength"], 0.0)
        self.assertGreater(features["Champion form"], 0.0)

    def test_replay_duo_tables_only_include_series_from_earlier_days(self):
        a = ("Ornn", "Vi", "Azir", "Xayah", "Rakan")
        b = ("Gnar", "Sejuani", "Ahri", "Jinx", "Lulu")
        picks = {"blue": iter(a), "red": iter(b)}
        bans = [cid for cid in self.catalog.by_id if cid not in a + b][:10]
        remaining_bans = iter(bans)
        actions = [(turn["kind"], turn["side"],
                    next(picks[turn["side"]]) if turn["kind"] == "pick" else next(remaining_bans))
                   for turn in schedule("blue")]

        def game(day, key, winner):
            return Game(day, "16.1", "cloud9", "flyquest", "blue", "red",
                        tuple((str(i), cid) for i, cid in enumerate(a)),
                        tuple((str(i + 5), cid) for i, cid in enumerate(b)),
                        a, b, tuple(bans[:5]), tuple(bans[5:]), winner, key)

        games = [game("2026-01-23", "1:1:g1", 1), game("2026-01-23", "2:1:g1", 0),
                 game("2026-01-24", "3:1:g1", 1)]
        archive = {"drafts": {row.key: (1, actions) for row in games}, "lane": {}}

        def snapshot(_i, _state, _actual, _kind, _home, _enemy, scouting, _model, _catalog):
            stats = scouting.data["duos"]["Bot–Support"]
            records = stats["pairs"].get("*", {})
            return tuple(records.get("Xayah|Rakan", (0, 0)))

        _, records, coverage = prepare([[row] for row in games], archive, self.catalog, {}, 0,
                                       build_job=snapshot, include_outcomes=False, include_duos=True)
        self.assertEqual(coverage["replayed"], 3)
        self.assertEqual(records, [(0, 0)] * 8 + [(1, 2)] * 4)

    def test_scouting_pairs_and_role_gold_have_separate_evidence(self):
        state = default_state()
        pair = ordered_pair("Azir", "Rell")
        match = ordered_pair("Azir", "Taliyah")
        data = {
            "totals": {"*": (100, 200), "cloud9 kia": (20, 40), "flyquest": (20, 40)},
            "picks": {"*": {"Azir": (26, 40), "Rell": (24, 40)},
                      "cloud9 kia": {"Azir": (1, 10), "Rell": (6, 12)},
                      "flyquest": {"Azir": (6, 10), "Rell": (5, 10)}},
            "pairs": {"*": {pair: (11, 15)}, "flyquest": {pair: (4, 5)}},
            "versus": {match: (7, 10)}, "lane": {f"Mid|{match}": (-4000, 8)},
        }
        scouting = Scouting(data, state["config"], self.catalog)
        reasons = {row["label"]: row for row in scouting.evaluate("Azir", "pick", ["Rell"], ["Taliyah"], [])}
        self.assertGreater(reasons["Champion across GRID"]["points"], 0)
        self.assertLess(reasons["Cloud9 Kia on champion"]["points"], 0)
        self.assertGreater(reasons["Head-to-head game results"]["points"], 0)
        self.assertLess(reasons["Inferred lane gold"]["points"], 0)
        ban = scouting.evaluate("Azir", "ban", [], [], ["Azir", "Rell"])
        detail = next(row["detail"] for row in ban if row["label"] == "Disrupt an open pairing")
        self.assertIn("5/10", detail)
        self.assertIn("5/30", detail)

    def test_replay_ablation_can_separate_fearless_from_scouting(self):
        candidates = [("Azir", .1, 1, "Azir"), ("Taliyah", .25, 1, "Taliyah")]
        masks = {name: candidates for name in (BASELINE, FULL, "Without Fearless")}
        ranks = ordered_ranks("Azir", masks, {"Azir": (.2, .3), "Taliyah": (.1, 0)})
        self.assertEqual(ranks, {BASELINE: 2, FULL: 1, "Without Fearless": 2})
        self.assertEqual(ordered_ranks("Jinx", masks, {"Azir": (.2, .3), "Taliyah": (.1, 0)})[FULL], 0)

    def test_opponent_predictions_use_mirrored_rank_and_follow_turns(self):
        original = default_state()
        data = self.app.full_state(original)
        analysis = data["analysis"]
        self.assertEqual(analysis["nextUs"]["side"], "blue")
        self.assertEqual(analysis["nextOpponent"]["side"], "red")
        self.assertTrue(analysis["opponentRecommendations"])
        # Match the same ranking from the other team's perspective, including
        # the user's next projected move when it precedes the opponent's turn.
        mirror = default_state()
        mirror["config"].update(team=original["config"]["opponent"], opponent=original["config"]["team"], side="red")
        reverse = self.app.full_state(mirror)["analysis"]
        self.assertEqual([row["id"] for row in analysis["opponentRecommendations"]],
                         [row["id"] for row in reverse["recommendations"]])
        transition(original, {"type": "apply", "id": analysis["recommendations"][0]["id"]}, self.catalog)
        after = self.app.full_state(original)
        self.assertEqual(after["next"], after["analysis"]["nextOpponent"])
        opponent_ban = after["analysis"]["opponentRecommendations"][0]["id"]
        self.assertTrue(all(row["id"] not in after["blocked"] for row in after["analysis"]["opponentRecommendations"]))
        with self.assertRaisesRegex(ValueError, "next action"):
            transition(original, {"type": "apply", "id": opponent_ban, "side": "blue", "kind": "ban"}, self.catalog)
        with self.assertRaisesRegex(ValueError, "next action"):
            transition(original, {"type": "apply", "id": opponent_ban, "side": "red", "kind": "pick"}, self.catalog)
        transition(original, {"type": "apply", "id": opponent_ban, "side": "red", "kind": "ban"}, self.catalog)
        self.assertEqual(original["actions"][-1]["id"], opponent_ban)

    def test_composition_checklist_fills_with_a_pick(self):
        state = default_state()
        for _ in range(6):
            transition(state, {"type": "apply", "id": None}, self.catalog)
        transition(state, {"type": "apply", "id": "Sejuani"}, self.catalog)
        rows = self.app.full_state(state)["analysis"]["composition"]
        status = {row["label"]: row["covered"] for row in rows}
        self.assertTrue(status["Engage"])
        self.assertTrue(status["Frontline"])
        self.assertFalse(status["Sustained damage"])
        self.assertEqual(set(self.catalog.by_id["Sejuani"]["composition"]),
                         {label for label, covered in status.items() if covered})

    def test_early_and_late_pick_priorities_use_different_grid_evidence(self):
        state = default_state()
        versus = ordered_pair("Azir", "Taliyah")
        data = {
            "totals": {"*": (100, 200), "cloud9 kia": (20, 40), "flyquest": (20, 40)},
            "picks": {"*": {"Azir": (30, 40)}, "cloud9 kia": {"Azir": (8, 10)}, "flyquest": {"Azir": (8, 12)}},
            "pairs": {}, "versus": {versus: (8, 12)}, "lane": {f"Mid|{versus}": (3600, 8)},
        }
        scouting = Scouting(data, state["config"], self.catalog)
        enemy = {"games": 36, "picks": {"Azir": 9}}
        early = PickPriority({"kind": "pick", "phase": 2}, scouting, self.catalog, [], ["Taliyah"], enemy)
        late = PickPriority({"kind": "pick", "phase": 4}, scouting, self.catalog, ["Jinx"], ["Taliyah"], enemy)
        hidden = PickPriority({"kind": "pick", "phase": 4}, scouting, self.catalog, ["Jinx"], [], enemy)
        filled = PickPriority({"kind": "pick", "phase": 4}, scouting, self.catalog, ["Orianna"], ["Taliyah"], enemy)
        early_entries = early.evaluate("Azir")
        self.assertIn("Early pick · contest", {entry["label"] for entry in early_entries})
        self.assertGreater(evidence_points(early_entries), 0)
        late_entries = late.evaluate("Azir")
        self.assertIn("Late pick · lane gold", {entry["label"] for entry in late_entries})
        self.assertGreater(evidence_points(late_entries), 0)
        self.assertEqual(hidden.evaluate("Azir"), [])
        self.assertEqual(filled.evaluate("Azir"), [])

    def test_bot_duo_timing_and_phase_two_denial(self):
        config = default_state()["config"]
        keys = {"Xayah|Rakan": (48, 60), "Xayah|Lulu": (4, 16)}
        members = {"Bot|Xayah": (62, 95), "Support|Rakan": (65, 110), "Support|Lulu": (28, 55)}
        data = {"totals": {"*": (100, 200)}, "duos": {"Bot–Support": {
            "lineups": {"*": 200}, "pairs": {"*": keys}, "members": {"*": members}}}}
        scouting = Scouting(data, config, self.catalog)
        order = schedule("blue")
        available = {"Xayah", "Rakan", "Lulu", "Azir"}

        def advice(slot, allies=(), enemies=(), choices=available):
            return DuoPlanner(self.catalog, scouting, config, order, slot, allies, enemies, choices)

        planned = advice(6).evaluate("Xayah")[0]
        self.assertGreater(planned["points"], 0)
        self.assertIn("picks 1 and 2", planned["detail"])
        self.assertIn("60/200 drafts (30.0%), 48/60 wins (80%)", planned["detail"])
        self.assertIn("opponent can pick the partner", planned["detail"])
        exposed = advice(10, ("Ornn", "Vi")).evaluate("Xayah")[0]
        self.assertLess(exposed["points"], 0)
        self.assertIn("can be denied in second bans", exposed["detail"])
        safe = advice(10, ("Rakan", "Ornn")).evaluate("Xayah")[0]
        self.assertGreater(safe["points"], planned["points"])
        bad = advice(17, ("Xayah", "Ornn", "Vi")).evaluate("Lulu")[0]
        self.assertLess(bad["points"], 0)
        deny = advice(13, enemies=("Xayah", "Ornn", "Vi")).evaluate("Rakan")[0]
        self.assertIn("Ban Bot–Support partner", deny["label"])
        self.assertIn("60/95 role-resolved drafts", deny["detail"])
        self.assertGreater(deny["points"], 0)
        self.assertEqual(advice(0, enemies=("Xayah",)).evaluate("Rakan"), [])
        self.assertEqual(advice(13, enemies=("Xayah", "Lulu", "Vi")).evaluate("Rakan"), [])

    def test_pick_card_reasons_omit_routine_role_fit(self):
        state = default_state()
        for _ in range(6):
            transition(state, {"type": "apply", "id": None}, self.catalog)
        choices = self.app.full_state(state)["analysis"]["recommendations"]
        self.assertEqual(len(choices), 3)
        self.assertTrue(all(row["pickStage"] == "Early pick" and row["cardReasons"] for row in choices))
        self.assertTrue(all("Fits an open role" not in row["summary"] for row in choices))
        self.assertTrue(any(any(item["label"] == "Open role" for item in row["shortlistReasons"]) for row in choices))

    def test_win_rates_are_always_shown_and_flex_comes_last(self):
        config = {**default_state()["config"], "source": "grid"}
        scouting = Scouting({
            "totals": {"cloud9 kia": (20, 40), "flyquest": (20, 40)},
            "picks": {"*": {"Azir": (30, 40)}, "cloud9 kia": {"Azir": (4, 5)}, "flyquest": {"Azir": (2, 4)}},
        }, config, self.catalog)
        sample = {"games": 10, "picks": {"Azir": 5}}
        row = {
            "id": "Azir", "kind": "pick", "pickStage": "Early pick", "draftDelta": -.4,
            "scoutingReasons": [], "fearlessReasons": [], "stageReasons": [],
            "shortlistReasons": [reason("Our comfort", "Comfort pick.", 1)],
            "duoReasons": [reason("Duo", "Duo detail.", 1, "Duo summary.")],
            "strategyReasons": [reason("Flex lanes", "Flex detail.", .1, "Can flex Mid or Bot."),
                                reason("Peel", "Peel detail.", .1, "Adds peel.")],
        }
        early = recommendation_reasons(row, scouting, sample, sample, config)
        self.assertEqual(early[0]["label"], "Win rate")
        self.assertIn("Cloud9 Kia · 4/5 wins (80%)", early[0]["text"])
        self.assertIn("small team sample", early[0]["text"])
        self.assertIn("GRID-wide · 30/40 wins (75%)", early[0]["text"])
        self.assertEqual(early[-1]["label"], "Flex lanes")

        late = recommendation_reasons({**row, "pickStage": "Late pick"}, scouting, sample, sample, config)
        self.assertEqual(late[0]["label"], "Duo")
        self.assertEqual(sum(entry["label"] == "Win rate" for entry in late), 1)
        self.assertEqual(late[-1]["label"], "Flex lanes")

        ban = recommendation_reasons({**row, "kind": "ban", "pickStage": None}, scouting, sample, sample, config)
        self.assertIn("FlyQuest · 2/4 wins (50%)", next(entry["text"] for entry in ban if entry["label"] == "Win rate"))
        self.assertIn("unavailable", recommendation_reasons(row, None, sample, sample, config)[0]["text"])
        ranked = recommendation_reasons({**row, "primaryLane": "Mid", "flexPlan": (0, "Can flex Bot.")},
                                        scouting, sample, sample, config)
        self.assertEqual(ranked[0]["label"], "Win rate")
        self.assertEqual(ranked[-1]["label"], "Flex option")

    def test_weighted_scouting_explanation_reconciles_with_rank(self):
        kinds = dict.fromkeys(CATEGORIES, 0.0)
        kinds["Champion records"] = .5
        rows = [
            dict(reason("Global", "Historical games", .317), category="Champion records"),
            dict(reason("Our team", "Team games", -.077), category="Champion records"),
            dict(reason("Lane", "Gold comparison", .32), category="Lane gold"),
        ]
        trace, scout = scout_breakdown(rows, kinds)
        self.assertEqual(scout, .12)
        self.assertEqual(evidence_points(trace), scout_score(scout_totals(rows), kinds))
        self.assertEqual(trace[2]["points"], 0.0)
        self.assertEqual(trace[2]["rawPoints"], .32)
        fit_policy = {**LEGACY, "draft": 0, "shortlist": 1, "fearless": .5, "scouting": kinds}
        self.assertEqual(rank_components(-.6, 36, scout, .4, fit_policy), (0.0, 1.5, .2, 1.82))

    def test_lane_telemetry_prefers_complete_closest_gold_snapshot(self):
        feed = self.path / "telemetry.zst"

        def frame(time, gold):
            return {"events": [{"type": "state", "seriesState": {"games": [{
                "id": "g", "clock": {"currentSeconds": time},
                "teams": [{"players": [{"id": pid, "totalMoneyEarned": value} for pid, value in gold.items()]}],
            }]}}]}
        lines = [frame(899, {"a": 5000}), frame(890, {"a": 4800, "b": 4100}),
                 frame(903, {"a": 5000, "b": 4300}), frame(925, {"a": 5500, "b": 4700})]
        feed.write_bytes(ZstdCompressor().compress("\n".join(map(json.dumps, lines)).encode()))
        self.assertEqual(gold_snapshots(feed, {("1", "g"): {"a", "b"}}),
                         {("1", "g"): (3, {"a": 5000, "b": 4300})})
        self.assertEqual(fixed_roles(("Ornn", "Vi", "Azir", "Jinx", "Nautilus"), self.catalog),
                         {"Top": "Ornn", "Mid": "Azir", "Bot": "Jinx"})

    def test_early_lane_telemetry_keeps_complete_snapshots(self):
        roles = ("Top", "Jungle", "Mid", "Bot")
        lineups = tuple({role: (side + role, side + role) for role in roles} for side in ("a", "b"))
        players = [{"id": pid, "alive": True,
                    "position": {"x": 12000, "y": 12000} if role == "Jungle" else {"x": 5000, "y": 5000},
                    "totalMoneyEarned": 4000 if pid.startswith("a") else 4200}
                   for lineup in lineups for role, (pid, _) in lineup.items()]

        def frame(second, roster):
            return {"events": [{"type": "state", "seriesState": {"games": [{
                "id": "g", "clock": {"currentSeconds": second}, "teams": [{"players": roster}],
            }]}}]}

        lines = [event for second in range(420, 540, 15)
                 for event in (frame(second, players), frame(second + 1, players[:1]))]
        feed = self.path / "early-lanes.zst"
        feed.write_bytes(ZstdCompressor().compress("\n".join(map(json.dumps, lines)).encode()))
        observations = sample_series(feed, {("1", "g"): lineups})
        self.assertEqual(len(observations), 6)
        self.assertIn(("Top", "aTop", "bTop", -200), observations)

    def test_fearless_values_denial_and_our_comfort_in_later_games(self):
        state = default_state()
        self.assertEqual(future_games(state), (2, 1.5))
        home = {"games": 12, "picks": {"Azir": 1, "Jinx": 7}}
        enemy = {"games": 12, "picks": {"Azir": 7, "Jinx": 1}}
        arguments = (self.catalog, [], home, enemy, {}, {"Azir": 1.0})
        denial = evaluate_fearless("Azir", "pick", *arguments, future_games(state))
        self.assertGreater(evidence_points(denial), 0.0)
        self.assertIn("locks it for both teams", denial[0]["detail"])
        reserve = evaluate_fearless("Jinx", "pick", self.catalog, ["Jinx"], home, enemy,
                                     {}, {"Jinx": 1.0}, future_games(state))
        self.assertLess(evidence_points(reserve), 0.0)
        state["config"]["format"] = 1
        self.assertEqual(evaluate_fearless("Azir", "pick", *arguments, future_games(state)), [])

    def test_completed_draft_and_series_keep_the_actual_score(self):
        state = default_state()
        state["config"]["format"] = 1
        self.fill_draft(state)
        original = self.app.full_state(state)["analysis"]["draftScore"]
        self.assertFalse(original["projected"])
        self.assertTrue(original["fullProjection"])
        transition(state, {"type": "finish", "winner": "them"}, self.catalog)
        completed = self.app.full_state(state)
        self.assertEqual(completed["analysis"]["draftScore"], original)
        self.assertEqual(completed["analysis"]["recommendations"], [])

    def test_fearless_locks_survive_preview_and_are_not_recommended(self):
        state = default_state()
        self.fill_draft(state)
        previous_picks = {row["id"] for row in state["actions"] if row["kind"] == "pick"}
        transition(state, {"type": "finish", "winner": "us"}, self.catalog)
        analysis = self.app.full_state(state)["analysis"]
        self.assertTrue(analysis["draftScore"]["fullProjection"])
        self.assertTrue(all(row["id"] not in previous_picks for row in analysis["recommendations"]))
        self.assertEqual(state["actions"], [])

    def test_missing_grid_does_not_supply_synthetic_counts(self):
        state = default_state()
        state["config"]["source"] = "grid"
        result = self.app.full_state(state)
        self.assertEqual(result["analysis"]["sample"]["opponentGames"], 0)
        self.assertNotIn("synthetic", result["report"].lower())

    def test_grid_import_on_synthetic_fixture(self):
        root = self.path / "fixture"
        for name in ("meta", "lol"):
            (root / name).mkdir(parents=True)

        def write_csv(name, header, rows):
            with (root / name).open("w", encoding="utf-8", newline="") as target:
                writer = csv.writer(target)
                writer.writerow(header.split(","))
                writer.writerows(rows)

        write_csv("lol/series.csv", "series_id,scheduled_start,teams,file",
                  [("1", "2026-01-01", "Cloud9 Kia vs FlyQuest", "lol/events_1_grid.jsonl.zst")])
        write_csv("meta/teams.csv", "title,team_id,name,other_names",
                  [("lol", "blue", "Cloud9 Kia", ""), ("lol", "red", "FlyQuest", "")])
        write_csv("meta/games.csv", "title,series_id,session,game_id,session_valid,finished,started_at,game_number,patch,team1_id,team1_name,team1_side,team2_id,team2_name,team2_side",
                  [("lol", "1", "1", "g1", "true", "true", "2026-01-01", "1", "1.0", "blue", "Cloud9 Kia", "blue", "red", "FlyQuest", "red")])
        write_csv("meta/rosters.csv", "title,series_id,session,game_id,team_id,character_name",
                  [("lol", "1", "1", "g1", "blue", "Jinx"), ("lol", "1", "1", "g1", "red", "Azir")])
        champs = ["Aatrox", "Ahri", "Ashe", "Bard", "Braum", "Caitlyn", "Corki", "Darius", "Diana", "Ekko"]
        write_csv("meta/characters.csv", "title,character_id,name", [("lol", name, name) for name in champs])
        events = [{"type": "grid-started-feed"}, {"type": "series-started-game", "target": {"id": "g1"}}]
        events.extend({"type": "team-banned-character", "actor": {"id": "blue" if i < 5 else "red"},
                       "target": {"id": name}} for i, name in enumerate(champs))
        events.extend([{"type": "series-ended-game"}, {"type": "grid-started-feed"}])
        (root / "lol/events_1_grid.jsonl.zst").write_bytes(ZstdCompressor().compress(
            (json.dumps({"events": events}) + "\n").encode()))
        path = self.path / "history.sqlite"
        self.assertEqual(import_grid(root, path, ["Cloud9 Kia"], 10), (1, 1))
        self.assertEqual(import_grid(root, path, ["Cloud9 Kia"], 10), (1, 1))
        self.assertEqual(status(path)["games"], 1)
        state = default_state()
        state["config"]["source"] = "grid"
        _, opponent = analytics_history(state, self.catalog, path)
        self.assertEqual(opponent["picks"]["Azir"], 1)
        self.assertEqual(opponent["bans"]["Ekko"], 1)


class OAuthTest(unittest.TestCase):
    def test_signature_validation_with_mocked_provider(self):
        with tempfile.TemporaryDirectory() as temp:
            accounts = Accounts(Path(temp) / "registration.json", "http://127.0.0.1:8765")
            params = dict(parse_qsl(urlsplit(accounts.start("browser")).query))
            self.assertEqual(params["client_id"], "dynamic_agent_client")
            self.assertEqual(params["code_challenge_method"], "S256")
            private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            numbers = private.public_key().public_numbers()

            def integer64(number):
                return b64(number.to_bytes((number.bit_length() + 7) // 8, "big"))

            claims = {"aud": "oaiapp_test", "iss": ISSUER, "exp": time.time() + 60,
                      "sub": "test-account", "nonce": params["nonce"]}
            encoded = b64(json.dumps({"alg": "RS256", "kid": "test-key"}).encode()) + "." + b64(json.dumps(claims).encode())
            signature = b64(private.sign(encoded.encode(), padding.PKCS1v15(), hashes.SHA256()))
            token = {"id_token": f"{encoded}.{signature}", "access_token": "synthetic", "scope": PLAN_SCOPE}
            keys = {"keys": [{"kid": "test-key", "kty": "RSA", "n": integer64(numbers.n), "e": integer64(numbers.e)}]}

            def provider(url, form=None):
                if url == TOKEN_URL:
                    self.assertEqual(form["client_id"], "oaiapp_test")
                    self.assertEqual(form["redirect_uri"], "http://127.0.0.1:8765/auth/callback")
                    return token
                return keys

            callback = {"state": params["state"], "client_id": "oaiapp_test", "code": "test-code"}
            with patch("draft_room.web.chatgpt.read_json", side_effect=provider):
                with self.assertRaises(AccountError):
                    accounts.complete("other-browser", callback)
                browser = accounts.complete("browser", callback)
                self.assertTrue(accounts.status(browser)["plan"])
                with self.assertRaises(AccountError):
                    accounts.complete("browser", callback)
            self.assertNotIn("synthetic", accounts.path.read_text(encoding="utf-8"))

