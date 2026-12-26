#!/usr/bin/env python3
"""Sign a browser in again by itself when its sign-in has ended, as Hermes does when it has none.

Opened with no sign-in, the Webapp goes straight through the only sign-in method there is, so behind
umbrelOS's login nobody sees a sign-in screen. With one that has ended, Hermes showed its own sign-in
screen instead, with one button to press: for one that's past its 30 days or whose key is gone, and for
one that Hermes's own sign-out ended (``hermes webapp --sign-out``), which umbrel-signin uses when
umbrelOS's login is turned off and on again. Both now take the same way through; Hermes's guard against
going round in circles applies.

Carried until upstream does this; then drop this file and its COPY and RUN lines in the Dockerfile.
On a Hermes bump, a failed apply here is the signal to check whether upstream changed it.
"""

from pathlib import Path
import os

PATH = Path(os.environ.get("HERMES_DASHBOARD_MIDDLEWARE_PATH", "/opt/hermes/hermes_cli/dashboard_auth/middleware.py"))

CHANGES = (
    ('''    response = _unauth_response(request, reason="invalid_or_expired_session")
    clear_session_cookies(''',
     '''    # umbrel: patch-umbrel-expired-signin
    response = _auto_sso_response(request) or _unauth_response(request, reason="invalid_or_expired_session")
    clear_session_cookies('''),
    ('''        return _unauth_response(request, reason="signed_out")
''',
     '''        # umbrel: patch-umbrel-expired-signin
        return _auto_sso_response(request) or _unauth_response(request, reason="signed_out")
'''),
)


def main() -> None:
    source = PATH.read_text(encoding="utf-8")
    for old, new in CHANGES:
        if source.count(old) != 1:
            raise RuntimeError(f"Expected this answer to an ended sign-in exactly once in {PATH}:\n{old}")
        source = source.replace(old, new)
    PATH.write_text(source, encoding="utf-8")


if __name__ == "__main__":
    main()
