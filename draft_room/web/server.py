"""Run the local Draft Room web app with python app.py."""

import argparse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from secrets import token_urlsafe
import sqlite3
from urllib.parse import parse_qsl, quote, urlsplit

from draft_room.analysis.coach import analyze, is_explanation_question, local_answer, report
from draft_room.analysis.match_model import MODEL_FILE, load_model
from draft_room.analysis.ranking_policy import RANK_FILE, load_ranking
from draft_room.domain.champions import Catalog, ROLES
from draft_room.domain.state import chat_moves, default_state, transition, validate, view
from draft_room.domain.tournament_patches import LCS_PATCHES
from draft_room.grid.history import status
from draft_room.grid.lane_scouting import LANE_FILE, load_roles
from draft_room.grid.scouting import SCOUT_FILE, load_scouting
from draft_room.paths import GRID_DB, ROOT, RUNTIME
from draft_room.web.chatgpt import AccountError, Accounts

STATIC = ROOT / "web"
COOKIE = "draft_room_session"
ASSETS = {"/": ("index.html", "text/html"), "/app.mjs": ("app.mjs", "text/javascript"),
          "/styles.css": ("styles.css", "text/css"),
          **{f"/draft/{name}.mjs": (f"draft/{name}.mjs", "text/javascript")
             for name in ("board", "recommendations", "settings", "shared")},
          **{f"/roles/{role.lower()}.png": (f"roles/{role.lower()}.png", "image/png") for role in ROLES}}


class App:
    def __init__(self, origin, offline=False, runtime=RUNTIME, grid_path=GRID_DB):
        self.origin = origin
        self.host = urlsplit(origin).netloc
        self.grid_path = grid_path
        self.draft_model = load_model(runtime / MODEL_FILE, grid_path)
        self.scouting = load_scouting(runtime / SCOUT_FILE, grid_path)
        self.role_scouting = load_roles(runtime / LANE_FILE, grid_path)
        self.rank_policies = load_ranking(runtime / RANK_FILE, grid_path)
        self.catalog = Catalog(runtime / "champions.json")
        self.accounts = Accounts(runtime / "openai-registration.json", origin)
        self.knowledge = (ROOT / "COACHING.md").read_text(encoding="utf-8")
        if not offline:
            try:
                self.catalog.refresh()
            except (OSError, ValueError, KeyError, IndexError) as error:
                print(f"Data Dragon unavailable ({type(error).__name__}). Using the cached or fallback catalog.")

    def full_state(self, state):
        analysis = analyze(state, self.catalog, self.grid_path, self.draft_model, self.scouting,
                           self.rank_policies, self.role_scouting or {})
        return {**view(state, self.catalog), "analysis": analysis, "report": report(state, analysis, self.catalog)}

    def bootstrap(self, browser):
        initial = default_state()
        initial["config"]["rules"] = "lcs"
        source = status(self.grid_path)
        if source["games"]:
            initial["config"]["source"] = "grid"
        return {"champions": self.catalog.rows, "patch": self.catalog.version, "tournamentPatches": LCS_PATCHES,
                "grid": source, "auth": self.accounts.status(browser), **self.full_state(initial)}

    def draft(self, payload, browser):
        state = validate(payload.get("state"), self.catalog)
        op = payload.get("operation") or {}
        text = op.get("text", "")
        if op.get("type") == "chat" and (not isinstance(text, str) or not 0 < len(text.strip()) <= 1500):
            raise ValueError("Enter a message of up to 1,500 characters.")
        action = op.get("type") == "chat" and bool(chat_moves(state, text, self.catalog))
        state = transition(state, op, self.catalog)
        result = self.full_state(state)
        if op.get("type") == "chat":
            result["assistant"] = result["report"] if action else local_answer(text, state, result["analysis"], self.catalog)
            result["assistantMode"] = "Local analysis"
            if not action and op.get("useModel") and not is_explanation_question(text):
                auth = self.accounts.status(browser)
                if auth["ready"]:
                    provider = "OpenAI API" if auth["provider"] == "openai-api" else "ChatGPT"
                    try:
                        result["assistant"] = self.model_answer(browser, text, state, result["analysis"])
                        result["assistantMode"] = provider
                    except (ValueError, KeyError, OSError) as error:
                        result["notice"] = str(error) if isinstance(error, AccountError) else f"{provider} unavailable. Local analysis is shown."
        return result

    def model_answer(self, browser, text, state, analysis):
        catalog = self.catalog
        shortlist = [{"champion": catalog.name(row["id"]),
                      "reasons": [note for note in row["reasons"] if "sampled games" not in note]}
                     for row in analysis["recommendations"]]
        draft = view(state, catalog)
        context = {"ourMapSide": state["config"]["side"], "firstDraftSide": state["config"]["first"],
                   "game": len(state["games"]) + 1, "fearless": state["config"]["fearless"],
                   "nextEvent": draft["next"], "nextAlliedEvent": analysis["nextUs"],
                   "moves": [{**{k: v for k, v in row.items() if k != "id"}, "champion": catalog.name(row["id"])}
                             for row in state["actions"]],
                   "unavailableChampions": [catalog.name(cid) for cid in draft["blocked"]],
                   "legalShortlist": shortlist, "openRoles": analysis["openRoles"], "gaps": analysis["gaps"],
                   "historicalStatistics": "Computed separately on device and not supplied to the model."}
        prompt = json.dumps({"question": text, "draft": context}, ensure_ascii=False)
        return self.accounts.answer(browser, self.knowledge, prompt)


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # The OAuth callback contains a single-use code in its query string.
        pass

    def _browser(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except (ValueError, TypeError):
            pass
        value = cookies[COOKIE].value if COOKIE in cookies else ""
        return value if re.fullmatch(r"[A-Za-z0-9_-]{43}", value) else ""

    def respond(self, status_code, payload, mime, browser="", target=""):
        self.send_response(status_code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' https://ddragon.leagueoflegends.com; "
                         "style-src 'self' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if browser:
            self.send_header("Set-Cookie", f"{COOKIE}={browser}; HttpOnly; SameSite=Lax; Path=/")
        if target:
            self.send_header("Location", target)
        self.end_headers()
        self.wfile.write(payload)

    def json(self, code, payload, browser=""):
        self.respond(code, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8", browser)

    def handle_request(self):
        app = self.server.app
        if self.headers.get("Host") != app.host:
            self.json(403, {"error": "Use the printed loopback URL."})
            return
        target = urlsplit(self.path)
        browser = self._browser()
        try:
            if self.command == "GET":
                if target.path in ASSETS:
                    name, mime = ASSETS[target.path]
                    content_type = mime + "; charset=utf-8" if mime.startswith("text/") else mime
                    self.respond(200, (STATIC / name).read_bytes(), content_type)
                elif target.path == "/favicon.ico":
                    self.respond(204, b"", "image/x-icon")
                elif target.path == "/api/bootstrap":
                    browser = browser or token_urlsafe(32)
                    self.json(200, app.bootstrap(browser), browser)
                elif target.path == "/auth/callback":
                    try:
                        new_browser = app.accounts.complete(browser, dict(parse_qsl(target.query)))
                        self.respond(303, b"", "text/plain", new_browser, "/?auth=connected")
                    except AccountError as error:
                        self.respond(303, b"", "text/plain", target="/?auth=" + quote(str(error)))
                else:
                    self.json(404, {"error": "Page not found."})
                return
            if self.headers.get("Origin") != app.origin:
                self.json(403, {"error": "Open the app from its local address."})
                return
            if self.headers.get_content_type() != "application/json":
                self.json(415, {"error": "Expected a JSON request."})
                return
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 96_000:
                self.json(413, {"error": "Request size is invalid."})
                return
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object.")
            if target.path == "/api/draft":
                self.json(200, app.draft(data, browser))
            elif target.path == "/auth/start":
                browser = browser or token_urlsafe(32)
                self.json(200, {"url": app.accounts.start(browser)}, browser)
            elif target.path == "/auth/api-key":
                browser = browser or token_urlsafe(32)
                app.accounts.set_api_key(browser, data.get("key"), data.get("model", ""))
                self.json(200, {"auth": app.accounts.status(browser)}, browser)
            elif target.path == "/auth/logout":
                app.accounts.sign_out(browser, forget=data.get("forget") is True)
                self.json(200, {"auth": app.accounts.status(browser)})
            else:
                self.json(404, {"error": "Page not found."})
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            message = str(error) if type(error) in (ValueError, AccountError) else "Invalid draft input."
            self.json(400, {"error": message})
        except (OSError, sqlite3.Error):
            self.json(503, {"error": "A local data source is unavailable. Try reopening the app."})

    do_GET = handle_request
    do_POST = handle_request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--offline", action="store_true", help="Use cached champions and skip the Riot CDN metadata request.")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        server.app = App(origin, args.offline)
        print(f"Draft Room listening at {origin}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
