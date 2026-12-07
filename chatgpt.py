"""Local ChatGPT sign-in and OpenAI API-key connections."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass, field
from hashlib import sha256
import json
import re
import secrets
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ISSUER = "https://auth.openai.com"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
RESOURCE = "https://api.openai.com/v1"
DYNAMIC_CLIENT = "dynamic_agent_client"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPE = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
APP_NAME = "Draft Room"
DEFAULT_API_MODEL = "gpt-5-mini"


class AccountError(ValueError):
    pass


def b64(data):
    return urlsafe_b64encode(data).decode().rstrip("=")


def unb64(data):
    return urlsafe_b64decode(data + "=" * (-len(data) % 4))


def read_json(url, form=None, token=None):
    headers = {"Accept": "application/json"}
    body = None
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form).encode()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, data=body, headers=headers), timeout=12) as response:
        return json.load(response)


def claims_from_token(token, client, nonce):
    head, payload, sig = token.split(".")
    header = json.loads(unb64(head))
    claims = json.loads(unb64(payload))
    if header.get("alg") != "RS256":
        raise AccountError("Unsupported sign-in token signature.")
    keys = read_json(f"{ISSUER}/.well-known/jwks.json")["keys"]
    jwk = next((key for key in keys if key.get("kid") == header.get("kid") and key.get("kty") == "RSA"), None)
    if jwk is None:
        raise AccountError("The provider’s signing key could not be found.")
    pub = rsa.RSAPublicNumbers(int.from_bytes(unb64(jwk["e"]), "big"), int.from_bytes(unb64(jwk["n"]), "big")).public_key()
    pub.verify(unb64(sig), f"{head}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    audience = claims.get("aud", [])
    if isinstance(audience, str):
        audience = [audience]
    if (claims.get("iss") != ISSUER or client not in audience
            or claims.get("azp", client) != client or (len(audience) > 1 and claims.get("azp") != client)
            or claims.get("nonce") != nonce or not claims.get("sub")
            or not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= time.time()):
        raise AccountError("The sign-in response could not be validated.")
    return claims


@dataclass
class Session:
    client: str
    email: str
    scopes: set
    access: str
    refresh: str
    expires: float
    model: str = ""
    lock: Lock = field(default_factory=Lock)

    def token(self, force=False):
        if not force and self.expires > time.time() + 30:
            return self.access
        if not self.refresh:
            raise AccountError("Your ChatGPT session expired. Sign out and reconnect.")
        try:
            result = read_json(TOKEN_URL, {
                "grant_type": "refresh_token", "refresh_token": self.refresh,
                "client_id": self.client, "resource": RESOURCE,
            })
        except HTTPError as error:
            if error.code in (400, 401, 403):
                raise AccountError("Your ChatGPT session expired. Sign out and reconnect.") from None
            raise
        self.access = result["access_token"]
        self.refresh = result.get("refresh_token", self.refresh)
        self.expires = time.time() + int(result.get("expires_in", 300))
        if "scope" in result:
            self.scopes = set(result["scope"].split())
        return self.access


@dataclass(frozen=True)
class ApiKeySession:
    secret: str = field(repr=False)
    model: str


class Accounts:
    def __init__(self, path, origin):
        self.path = path
        self.origin = origin
        self.lock = Lock()
        self.pending = {}
        self.sessions = {}
        self.api_keys = {}
        try:
            self.config = json.loads(path.read_text(encoding="utf-8"))
            if not self.config.get("host"):
                raise ValueError("Missing host")
        except (OSError, ValueError):
            self.config = {"host": uuid4().urn}
            self._save()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.config), encoding="utf-8")
        temporary.replace(self.path)

    def start(self, browser):
        identifier = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        with self.lock:
            client = self.config.get("client", DYNAMIC_CLIENT)
            now = time.monotonic()
            self.pending = {key: value for key, value in self.pending.items()
                            if value["deadline"] > now and value["browser"] != browser}
            self.pending[identifier] = {"browser": browser, "client": client, "nonce": nonce,
                                        "verifier": verifier, "deadline": now + 600,
                                        "subject": self.config.get("subject")}
        params = {"client_id": client, "ext_agent_host_id": self.config["host"], "response_type": "code",
                  "redirect_uri": self.origin + "/auth/callback", "scope": SCOPE, "resource": RESOURCE,
                  "state": identifier, "nonce": nonce, "code_challenge_method": "S256",
                  "code_challenge": b64(sha256(verifier.encode()).digest())}
        if client == DYNAMIC_CLIENT:
            params["agent_name_hint"] = APP_NAME
        return f"{ISSUER}/api/accounts/authorize?{urlencode(params)}"

    def complete(self, browser, params):
        with self.lock:
            attempt = self.pending.get(params.get("state"))
            if not attempt or attempt["deadline"] < time.monotonic() or attempt["browser"] != browser:
                raise AccountError("Sign-in expired. Open ChatGPT sign-in again.")
            self.pending.pop(params["state"])
        if "error" in params:
            raise AccountError("ChatGPT sign-in was declined or unavailable.")
        client = params.get("client_id") or attempt["client"]
        if (not re.fullmatch(r"oaiapp_[A-Za-z0-9_-]+", client)
                or (attempt["client"] != DYNAMIC_CLIENT and client != attempt["client"]) or not params.get("code")):
            raise AccountError("ChatGPT did not return a valid app registration.")
        try:
            result = read_json(TOKEN_URL, {
                "grant_type": "authorization_code", "code": params["code"], "client_id": client,
                "redirect_uri": self.origin + "/auth/callback", "code_verifier": attempt["verifier"],
                "resource": RESOURCE,
            })
            claims = claims_from_token(result["id_token"], client, attempt["nonce"])
            if attempt["subject"] and claims["sub"] != attempt["subject"]:
                raise AccountError("Sign in with the previously linked ChatGPT account or forget it first.")
            session = Session(client, str(claims.get("email") or claims.get("name") or "ChatGPT"),
                              set(result.get("scope", "").split()), result.get("access_token", ""),
                              result.get("refresh_token", ""), time.time() + int(result.get("expires_in", 300)))
        except (InvalidSignature, ValueError, KeyError, TypeError, OSError) as error:
            if isinstance(error, AccountError):
                raise
            raise AccountError("ChatGPT sign-in could not be completed. Try again.") from None
        new_browser = secrets.token_urlsafe(32)
        with self.lock:
            self.config.update(client=client, subject=claims["sub"])
            self._save()
            self.sessions.pop(browser, None)
            self.api_keys.pop(browser, None)
            self.sessions[new_browser] = session
        return new_browser

    def set_api_key(self, browser, key, model=""):
        if not isinstance(key, str) or not re.fullmatch(r"sk-[!-~]{12,512}", key.strip()):
            raise AccountError("Enter an OpenAI API key from the API Platform.")
        if not isinstance(model, str):
            raise AccountError("Enter a valid OpenAI model ID.")
        model = model.strip() or DEFAULT_API_MODEL
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", model):
            raise AccountError("Enter a valid OpenAI model ID.")
        with self.lock:
            self.sessions.pop(browser, None)
            self.pending = {state: attempt for state, attempt in self.pending.items()
                            if attempt["browser"] != browser}
            self.api_keys[browser] = ApiKeySession(key.strip(), model)

    def status(self, browser):
        with self.lock:
            session = self.sessions.get(browser)
            api_key = self.api_keys.get(browser)
            registered = bool(self.config.get("client"))
        plan = bool(session and PLAN_SCOPE in session.scopes)
        return {"signedIn": bool(session), "plan": plan, "ready": bool(api_key or plan),
                "provider": "openai-api" if api_key else "chatgpt" if session else "local",
                "model": api_key.model if api_key else "", "registered": registered,
                "label": "OpenAI API key" if api_key else "ChatGPT connected" if session else ""}

    def sign_out(self, browser, forget=False):
        with self.lock:
            self.sessions.pop(browser, None)
            self.api_keys.pop(browser, None)
            self.pending = {state: attempt for state, attempt in self.pending.items()
                            if attempt["browser"] != browser}
            if forget:
                self.config = {"host": self.config["host"]}
                self._save()

    def answer(self, browser, instruction, prompt):
        with self.lock:
            api_key = self.api_keys.get(browser)
            session = self.sessions.get(browser)
        if api_key:
            try:
                return response_text(api_key.secret, api_key.model, instruction, prompt, max_output_tokens=1200)
            except HTTPError as error:
                messages = {
                    401: "OpenAI rejected the API key. Check it in AI settings.",
                    403: "The API project needs permission to create Responses API requests.",
                    404: "The selected OpenAI model is unavailable to this API project. Check the model ID.",
                    429: "OpenAI API quota or rate limit reached. Check your API project’s billing and limits.",
                }
                raise AccountError(messages.get(error.code, f"OpenAI API request failed (HTTP {error.code}).")) from None
        if not session or PLAN_SCOPE not in session.scopes:
            raise AccountError("Choose an AI connection in AI settings.")
        with session.lock:
            for attempt in range(2):
                token = session.token(force=attempt == 1)
                if PLAN_SCOPE not in session.scopes:
                    raise AccountError("ChatGPT plan permission was removed. Reconnect to continue.")
                try:
                    if not session.model:
                        result = read_json(f"{RESOURCE}/models", token=token)
                        entries = result.get("models", [])
                        session.model = next((item["slug"] for item in entries if item.get("visibility") == "list"
                                              and item.get("slug")), "")
                    if not session.model:
                        raise AccountError("The account does not list a usable ChatGPT model.")
                    return response_text(token, session.model, instruction, prompt)
                except HTTPError as error:
                    if error.code == 401 and not attempt:
                        continue
                    if error.code == 429:
                        raise AccountError("ChatGPT usage limit reached. Local analysis is still available.") from None
                    raise AccountError(f"ChatGPT could not answer (HTTP {error.code}). Local analysis is still available.") from None
        raise AccountError("Reconnect your ChatGPT account.")


def response_text(token, model, instruction, prompt, *, max_output_tokens=None):
    body = {"model": model, "store": False, "stream": True,
            "input": [{"role": "developer", "content": instruction}, {"role": "user", "content": prompt}]}
    if max_output_tokens is not None:
        body["max_output_tokens"] = max_output_tokens
    request = Request(f"{RESOURCE}/responses", data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Accept": "text/event-stream", "Authorization": f"Bearer {token}",
    })
    chunks = []
    with urlopen(request, timeout=25) as response:
        for line in response:
            if not line.startswith(b"data:") or line.strip() == b"data: [DONE]":
                continue
            event = json.loads(line[5:].strip())
            kind = event.get("type")
            if kind == "response.output_text.delta":
                chunks.append(event.get("delta", ""))
            elif kind == "response.completed":
                break
            elif kind in ("error", "response.failed", "response.incomplete"):
                raise AccountError("The model returned an incomplete answer. Local analysis is still available.")
        else:
            raise AccountError("The model response ended early.")
    answer = "".join(chunks).strip()
    if not answer:
        raise AccountError("The model returned an empty answer.")
    return answer[:6000]
