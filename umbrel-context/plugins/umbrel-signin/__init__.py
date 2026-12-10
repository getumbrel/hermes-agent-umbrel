"""umbrelOS sign-in for the gateway's Webapp.

umbrelOS puts its own login in front of every app, so a browser that reaches the Webapp through it
has already proved it is the owner. Hermes keeps an unauthenticated Webapp to loopback, so this
registers one sign-in method that approves at once. As the only interactive method, the Webapp's
auto sign-in follows it on a page load: /auth/login -> /auth/callback -> the page, with no screen.
It sees no request, so it can't tell umbrelOS's login from anything else that reaches the port: it
admits whoever reaches it, as the dashboard's page key did, which is why only the Hermes Agent
package turns it on (HERMES_UMBREL_SIGNIN=1), with the Webapp behind umbrelOS's app proxy.

Tokens are HMAC-signed and stateless, keyed by a secret kept in the Hermes home, so a sign-in
outlives a restart.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from typing import Optional
from urllib.parse import urlencode, urlsplit

from hermes_cli.dashboard_auth import (
    DashboardAuthProvider, InvalidCodeError, LoginStart, RefreshExpiredError, Session)
from hermes_constants import get_hermes_home

log = logging.getLogger(__name__)

_ACCESS_TTL = int(os.environ.get("HERMES_UMBREL_SIGNIN_TTL", "3600"))
_REFRESH_TTL = 30 * 24 * 3600
_CODE_TTL = 60
_SIG_LEN = 32


def _secret() -> bytes:
    path = get_hermes_home() / "webapp" / "umbrel-signin.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return bytes.fromhex(path.read_text().strip())
    key = secrets.token_bytes(32)
    with os.fdopen(fd, "w") as f:
        f.write(key.hex())
    return key


def _sign(payload: dict, key: bytes) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw + hmac.new(key, raw, hashlib.sha256).digest()).decode()


def _unsign(token: str, key: bytes, kind: str) -> Optional[dict]:
    try:
        blob = base64.urlsafe_b64decode(token.encode())
        raw, sig = blob[:-_SIG_LEN], blob[-_SIG_LEN:]
        if len(blob) <= _SIG_LEN or not hmac.compare_digest(sig, hmac.new(key, raw, hashlib.sha256).digest()):
            return None
        payload = json.loads(raw)
    except Exception:
        return None
    if payload.get("kind") != kind or payload.get("exp", 0) <= int(time.time()):
        return None
    return payload


class UmbrelSignIn(DashboardAuthProvider):
    name = "umbrel"
    display_name = "umbrelOS"
    single_account = True  # umbrelOS has one owner, and only its login leads here
    refresh_reuse_detection = False  # stateless: a used refresh token stays valid until it expires

    def __init__(self) -> None:
        self._key = _secret()
        self._codes: dict[str, tuple[str, str, float]] = {}
        self._lock = threading.Lock()

    def start_login(self, *, redirect_uri: str) -> LoginStart:
        code, state, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        now = time.monotonic()
        with self._lock:
            self._codes = {c: v for c, v in self._codes.items() if v[2] > now}
            self._codes[code] = (state, verifier, now + _CODE_TTL)
        # Back to this listener's own callback, by path: the Host a proxy forwards needn't be the
        # name the browser used.
        target = urlsplit(redirect_uri).path or "/auth/callback"
        return LoginStart(
            redirect_url=f"{target}?{urlencode({'code': code, 'state': state})}",
            cookie_payload={"hermes_session_pkce": f"state={state};verifier={verifier}"})

    def complete_login(self, *, code: str, state: str, code_verifier: str, redirect_uri: str) -> Session:
        with self._lock:
            entry = self._codes.pop(code, None)
        if (entry is None or entry[2] <= time.monotonic()
                or not hmac.compare_digest(entry[0], state) or not hmac.compare_digest(entry[1], code_verifier)):
            raise InvalidCodeError("unknown, used or expired sign-in code")
        return self._mint()

    def verify_session(self, *, access_token: str) -> Optional[Session]:
        payload = _unsign(access_token, self._key, "access")
        return None if payload is None else self._session(int(payload["exp"]), access_token, "")

    def refresh_session(self, *, refresh_token: str) -> Session:
        payload = _unsign(refresh_token or "", self._key, "refresh")
        if payload is None:
            raise RefreshExpiredError("refresh token expired or invalid")
        return self._mint(str(payload.get("sid", "")))

    def revoke_session(self, *, refresh_token: str) -> None:
        return None

    def _mint(self, sid: str = "") -> Session:
        now = int(time.time())
        claims = {"sub": "owner", "jti": secrets.token_urlsafe(16), "sid": sid or secrets.token_urlsafe(16)}
        exp = now + _ACCESS_TTL
        return self._session(
            exp, _sign({**claims, "kind": "access", "exp": exp}, self._key),
            _sign({**claims, "kind": "refresh", "exp": now + _REFRESH_TTL}, self._key))

    def _session(self, exp: int, access_token: str, refresh_token: str) -> Session:
        return Session(user_id="owner", email="", display_name="Owner", org_id="", provider=self.name,
                       expires_at=exp, access_token=access_token, refresh_token=refresh_token)


def register(ctx) -> None:
    if os.environ.get("HERMES_UMBREL_SIGNIN") != "1":
        return
    ctx.register_dashboard_auth_provider(UmbrelSignIn())
    log.info("umbrel-signin: registered the umbrelOS sign-in for the Webapp")
