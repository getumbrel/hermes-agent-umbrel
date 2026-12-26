"""umbrelOS sign-in for the gateway's Webapp.

umbrelOS puts its own login in front of every app, so a browser that reaches the Webapp through it
has already proved it is the owner. Hermes keeps an unauthenticated Webapp to loopback, so this
registers one sign-in method that approves at once. As the only interactive method, the Webapp's
auto sign-in follows it on a page load: /auth/login -> /auth/callback -> the page, with no screen.
Hermes's desktop app signs in the same way, in the person's browser (/auth/native/authorize), and
then uses its own tokens.

The package lets the paths Hermes guards itself (/api/ and the desktop app's token routes) past
umbrelOS's login, and never the ones that lead here. There, a sign-in goes on working when umbrelOS
would no longer let its person in, and umbrelOS doesn't say so: its login was off when they came, they
signed out of it, or the app is no longer shared with them. So this ends sign-ins by itself:

- Turning umbrelOS's login off for the app and on again ends all of them. Hermes opens while it's off
  too, to anyone on the network. login_check.py asks the app gateway, at HERMES_UMBREL_LOGIN_URL,
  which it is.
- One lasts 30 days from when its person passed the login, however often it renews.
- One that can't be told to have come through the login works only until the login is on.

A browser behind the login is then signed in again as it loads a page (a tab left open shows Hermes's
one-button sign-in); an app signs in once more.

Tokens are HMAC-signed and stateless, keyed by a secret kept in the Hermes home, so a sign-in
outlives a restart, and all of them end when that file is deleted. It changed name when the login
check first came in, so every sign-in from before it was made again.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode, urlsplit

from hermes_cli.dashboard_auth import (
    DashboardAuthProvider, InvalidCodeError, LoginStart, ProviderError, RefreshExpiredError, Session)
from hermes_constants import get_hermes_home

from .login_check import LoginWatch

log = logging.getLogger(__name__)

_ACCESS_TTL = int(os.environ.get("HERMES_UMBREL_SIGNIN_TTL", "3600"))
_REFRESH_TTL = 30 * 24 * 3600
#: How long a sign-in works after its person passed umbrelOS's login.
_LASTS = 30 * 24 * 3600
_CODE_TTL = 60
_SIG_LEN = 32


class _Secret:
    """What the tokens are signed with. It's read each time: Hermes can load this plugin again while it
    runs, and whichever copy hears of the switch ends the sign-ins of all."""

    def __init__(self, home: Path) -> None:
        self._home = home
        self._path = home / "webapp" / "umbrel-signin-2.key"
        #: There from the moment the login is found off until it's found on, over a restart too.
        self._login_was_off = home / "webapp" / "umbrel-login-off"
        self._lock = threading.Lock()

    def read(self) -> bytes:
        with self._lock:
            try:
                key = bytes.fromhex(self._path.read_text())
                if len(key) == 32:
                    return key
            except (FileNotFoundError, ValueError):
                pass  # gone, or cut short
            key = secrets.token_bytes(32)
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, draft = tempfile.mkstemp(dir=self._path.parent)  # only this user can read it
            with os.fdopen(fd, "w") as f:
                f.write(key.hex())
                f.flush()
                os.fsync(f.fileno())
            os.replace(draft, self._path)
            return key

    def may_be_over(self) -> bool:
        """Whether the login was last found off, so that every sign-in ends if it's on now."""
        return self._login_was_off.exists()

    def login_is(self, on: bool) -> None:
        if not on:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._login_was_off.touch()
        elif self.may_be_over():
            self._path.unlink(missing_ok=True)
            self._login_was_off.unlink()
            log.info("umbrel-signin: umbrelOS's login was turned on: everyone signs in again")
            _sign_everyone_out(self._home)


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

    def __init__(self, secret: _Secret, login: Optional[LoginWatch] = None) -> None:
        self._secret = secret
        self._login = login  # None: a sign-in lasts for as long as it's used
        self._codes: dict[str, tuple[str, str, float]] = {}
        self._lock = threading.Lock()

    def start_login(self, *, redirect_uri: str) -> LoginStart:
        code, state, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        now = time.monotonic()
        with self._lock:
            self._codes = {c: v for c, v in self._codes.items() if v[2] > now - _CODE_TTL}
            self._codes[code] = (state, verifier, now)
        if self._login is not None:
            self._login.ask_now()
        # Back to this listener's own callback, by path: the Host a proxy forwards needn't be the
        # name the browser used.
        target = urlsplit(redirect_uri).path or "/auth/callback"
        return LoginStart(
            redirect_url=f"{target}?{urlencode({'code': code, 'state': state})}",
            cookie_payload={"hermes_session_pkce": f"state={state};verifier={verifier}"})

    def complete_login(self, *, code: str, state: str, code_verifier: str, redirect_uri: str) -> Session:
        with self._lock:
            entry = self._codes.pop(code, None)
        if (entry is None or entry[2] <= time.monotonic() - _CODE_TTL
                or not hmac.compare_digest(entry[0], state) or not hmac.compare_digest(entry[1], code_verifier)):
            raise InvalidCodeError("unknown, used or expired sign-in code")
        # Turning the login on cuts every connection through the gateway, so whoever gets this answer
        # came by way of the login if it was on at any moment since they started.
        passed = self._login is not None and self._login.on_since(entry[2])
        return self._mint(self._secret.read(), passed=int(time.time()) if passed else 0)

    def verify_session(self, *, access_token: str) -> Optional[Session]:
        payload = self._accepted(access_token, "access", self._secret.read())
        return None if payload is None else self._session(int(payload["exp"]), access_token, "")

    def refresh_session(self, *, refresh_token: str) -> Session:
        key = self._secret.read()  # one for both, so that what ends meanwhile isn't renewed
        payload = self._accepted(refresh_token or "", "refresh", key)
        if payload is None:
            raise RefreshExpiredError("refresh token expired, invalid, or ended by umbrelOS's login")
        return self._mint(key, passed=int(payload.get("passed", 0)), sid=str(payload.get("sid", "")))

    def revoke_session(self, *, refresh_token: str) -> None:
        return None

    def _accepted(self, token: str, kind: str, key: bytes) -> Optional[dict]:
        payload = _unsign(token, key, kind)
        if payload is None or self._login is None:
            return payload
        on, lasts = self._login.on, time.time() < payload.get("passed", 0) + _LASTS
        if on is None and (not lasts or self._secret.may_be_over()):  # Hermes answers 503, and the apps try again
            raise ProviderError("umbrelOS hasn't said yet whether its login is on")
        return payload if lasts or on is False else None

    def _mint(self, key: bytes, *, passed: int, sid: str = "") -> Session:
        """*passed* is when its person passed umbrelOS's login, and 0 if they may not have."""
        now = int(time.time())
        claims = {"sub": "owner", "jti": secrets.token_urlsafe(16), "sid": sid or secrets.token_urlsafe(16),
                  "passed": passed}
        exp = now + _ACCESS_TTL
        return self._session(
            exp, _sign({**claims, "kind": "access", "exp": exp}, key),
            _sign({**claims, "kind": "refresh", "exp": now + _REFRESH_TTL}, key))

    def _session(self, exp: int, access_token: str, refresh_token: str) -> Session:
        return Session(user_id="owner", email="", display_name="Owner", org_id="", provider=self.name,
                       expires_at=exp, access_token=access_token, refresh_token=refresh_token)


def _sign_everyone_out(home: Path) -> None:
    """Ends the sign-ins in Hermes's own books too, once their key is gone: the browsers' with its own
    sign-out (``hermes webapp --sign-out``), and the apps', which that leaves alone, the same way. Without
    it, a chat whose sign-in was checked just before, and which is only now opening, would stay open."""
    web_server = sys.modules.get("hermes_cli.web_server")  # which takes seconds to load, as Hermes starts
    if getattr(getattr(getattr(web_server, "app", None), "state", None), "ui_surface", None) != "webapp":
        return  # the Webapp isn't open yet, so nobody has come in
    from gateway.webapp_listener import browser_session_token
    from hermes_cli import browser_credential, webapp_sign_in

    browser_credential.rotate(browser_session_token(home, rotate=True))
    with webapp_sign_in._records_lock:
        for signed_in in webapp_sign_in._records.values():
            signed_in.clear()
    _close_connections()


def _close_connections() -> None:
    """Hermes checks a socket's sign-in as it opens, by a ticket that's good for 30 seconds, and never
    again. umbrelOS cuts every connection when its login is turned on, so all this ends is what came
    back before the plugin knew. Whoever may connect does so again."""
    from hermes_cli import web_session_sockets as sockets
    from hermes_cli.dashboard_auth import ws_tickets

    with ws_tickets._lock:
        ws_tickets._tickets.clear()
    with sockets._lock:
        apps = {login for _, _, login in sockets._live.values() if login.startswith("native:")}
    for login in (None, *apps):  # None: every browser's
        sockets.close_all(login)


def register(ctx) -> None:
    if os.environ.get("HERMES_UMBREL_SIGNIN") != "1":
        return
    url = os.environ.get("HERMES_UMBREL_LOGIN_URL", "").strip()
    if not url:
        # The package has to say which it is: a sign-in that outlives the login by accident is worse.
        log.error("umbrel-signin: HERMES_UMBREL_LOGIN_URL is not set: nobody can sign in to the Webapp")
        return
    # "none" is for a computer that isn't an Umbrel, or a package that lets nothing past umbrelOS's login.
    secret = _Secret(get_hermes_home())
    login = None if url == "none" else LoginWatch(url, _close_connections, secret.login_is)
    if login is not None and "gateway" in sys.argv:  # only that process opens the Webapp
        login.ask_now()  # so it's known by then
    ctx.register_dashboard_auth_provider(UmbrelSignIn(secret, login))
    log.info("umbrel-signin: registered the umbrelOS sign-in for the Webapp")
