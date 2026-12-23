"""Whether umbrelOS's login is in front of this app right now.

The "Require Umbrel login" switch changes umbrelOS's app gateway only: it restarts nothing and tells
the app nothing. So this asks the gateway the way a stranger would, with no cookies: with the login on
it answers with a redirect to umbrelOS's login page, and with it off it hands the request to the app.
Anything but that redirect counts as off, so a sign-in is only given away behind the login.
"""
from __future__ import annotations

import http.client
import logging
import threading
import time
from typing import Optional
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger(__name__)

#: umbrelOS's login page has its own port, on every version (1.x: ``:2000/?…``, 2.x: ``:2000/app-auth?…``).
_LOGIN_PORT = 2000
#: The gateway's own redirect takes milliseconds. With the login off it passes the question on to this
#: Webapp, which can't answer while it waits here, so that case takes the whole wait. For a while after
#: it was last off the wait is short, and for a few seconds "off" is remembered, so repeated tries
#: can't hold the Webapp up. "On" is never remembered.
_WAIT = 3.0
_WAIT_AFTER_OFF = 0.5
_AFTER_OFF = 60.0
_OFF_REMEMBERED = 3.0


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


class LoginCheck:
    """Asks the app gateway at *url* (this app's own address on the Umbrel)."""

    def __init__(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError(f"not an http:// address: {url!r}")
        self._host, self._port = parts.hostname, parts.port or 80
        self._off_at: Optional[float] = None
        self._lock = threading.Lock()

    def required(self) -> bool:
        with self._lock:
            since_off = float("inf") if self._off_at is None else time.monotonic() - self._off_at
            if since_off < _OFF_REMEMBERED:
                return False
            on = self._ask(_WAIT_AFTER_OFF if since_off < _AFTER_OFF else _WAIT)
            self._off_at = None if on else time.monotonic()
            return on

    def _ask(self, wait: float) -> bool:
        connection = http.client.HTTPConnection(self._host, self._port, timeout=wait)
        try:
            connection.request("GET", "/", headers={"Connection": "close"})
            response = connection.getresponse()
            return is_login_redirect(response.status, response.getheader("Location") or "")
        except (OSError, http.client.HTTPException) as exc:
            log.info("umbrel-signin: no login page from umbrelOS's app gateway (%s)", exc)
            return False
        finally:
            connection.close()
