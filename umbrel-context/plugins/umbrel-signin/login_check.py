"""Whether umbrelOS's login is in front of this app right now.

The "Require Umbrel login" switch changes umbrelOS's app gateway only: it restarts nothing and tells
the app nothing. So this asks the gateway every few seconds the way a stranger would, with no cookies:
with the login on it answers with a redirect to umbrelOS's login page, and with it off it hands the
question on to this same Webapp. The Webapp couldn't answer that while it waits for the answer, so
only a thread of its own ever asks.
"""
from __future__ import annotations

import http.client
import logging
import threading
import time
import weakref
from typing import Callable, Optional
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger(__name__)

#: umbrelOS's login page has its own port, on every version (1.x: ``:2000/?…``, 2.x: ``:2000/app-auth?…``).
_LOGIN_PORT = 2000
#: What it asks for: an address the package keeps behind the login, and next to nothing for the Webapp.
_ASKED = "/favicon.ico"
#: How long the switch can go unnoticed, and how soon to ask again until the first answer.
_EVERY, _UNTIL_KNOWN = 2.0, 0.5
_TIMEOUT = 5.0
#: How long a sign-in waits for its answer, which with the login on comes in milliseconds. Less if the
#: login was off: if it still is, this Webapp has to give the answer, and can't while the sign-in waits.
_SIGN_IN_WAIT, _SIGN_IN_WAIT_OFF = 1.0, 0.25
#: How long to go without any answer before the login counts as off.
_GIVE_UP = 30.0


def is_login_redirect(status: int, location: str) -> bool:
    """Whether a response is the gateway's redirect to umbrelOS's login page."""
    if status not in (301, 302, 303, 307, 308):
        return False
    try:
        target = urlsplit(location)
        port = target.port
    except ValueError:
        return False
    query = parse_qs(target.query)
    return port == _LOGIN_PORT and "app" in query and "path" in query


class LoginWatch:
    """Keeps asking the app gateway at *url* (this app's own address on the Umbrel). *heard* gets its
    first answer and each one that differs from the last, before anything here acts on it; one that
    fails is told again. *turned_on* runs each time the login is found on when it counted as off, for
    want of an answer too."""

    def __init__(self, url: str, turned_on: Callable[[], None] = lambda: None,
                 heard: Callable[[bool], None] = lambda on: None) -> None:
        parts = urlsplit(url)
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError(f"not an http:// address: {url!r}")
        self._host, self._port = parts.hostname, parts.port or 80
        self._turned_on, self._heard = turned_on, heard
        self._told: Optional[bool] = None
        self._on: Optional[bool] = None
        self._asked_at = float("-inf")
        self._answered = threading.Condition()
        self._ask = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def on(self) -> Optional[bool]:
        """The gateway's last answer; no answer changes nothing. None: it hasn't given one yet."""
        if self._on is None:
            self.ask_now()
        return self._on

    def ask_now(self) -> None:
        with self._answered:
            if self._thread is None:
                self._give_up_at = time.monotonic() + _GIVE_UP
                self._thread = threading.Thread(
                    target=_keep_asking, args=(weakref.ref(self), self._ask), name="umbrel-login", daemon=True)
                self._thread.start()
        self._ask.set()

    def on_since(self, moment: float) -> bool:
        """Whether a question asked after *moment* found the login on. Waits for the answer, and until
        whatever it ends has ended. No answer in time means off, until there is one."""
        with self._answered:
            wait = _SIGN_IN_WAIT_OFF if self._on is False else _SIGN_IN_WAIT
            if not self._answered.wait_for(lambda: self._asked_at >= moment, wait):
                self._on = False
            return self._on is True and self._asked_at >= moment

    def _ask_once(self) -> None:
        asked_at = time.monotonic()
        connection = http.client.HTTPConnection(self._host, self._port, timeout=_TIMEOUT)
        try:
            connection.request("GET", _ASKED, headers={"Connection": "close"})
            response = connection.getresponse()
            if response.status >= 500:  # the gateway's own trouble, which says nothing about the login
                raise http.client.HTTPException(f"HTTP {response.status}")
            on = is_login_redirect(response.status, response.getheader("Location") or "")
        except (OSError, http.client.HTTPException) as exc:
            if self._on is None and time.monotonic() > self._give_up_at:
                self._on = False
                log.warning("umbrel-signin: no answer from umbrelOS's app gateway at %s:%s (%s). Until there is "
                            "one, turning its login on ends no sign-in", self._host, self._port, exc)
            return
        finally:
            connection.close()
        with self._answered:  # all in one, so a sign-in in between isn't taken for one from before
            if on is not self._told:
                try:
                    self._heard(on)
                    self._told = on
                except Exception:
                    log.exception("umbrel-signin: could not note that umbrelOS's login is %s", "on" if on else "off")
            before, self._on, self._asked_at = self._on, on, asked_at
            self._answered.notify_all()
        if on is not before:
            log.info("umbrel-signin: umbrelOS's login is %s for this app", "on" if on else "off")
            if on and before is False:
                self._turned_on()


def _keep_asking(watch: weakref.ref, ask: threading.Event) -> None:
    """Until nobody holds the watch: Hermes makes a new one when it loads its plugins again."""
    while (current := watch()) is not None:
        ask.clear()
        try:
            current._ask_once()
        except Exception:
            log.exception("umbrel-signin: could not ask umbrelOS's app gateway")
        wait = _UNTIL_KNOWN if current._on is None else _EVERY
        del current
        ask.wait(wait)
