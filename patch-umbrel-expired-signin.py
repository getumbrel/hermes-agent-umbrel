#!/usr/bin/env python3
"""Sign a browser in again by itself when its sign-in has ended, as Hermes does when it has none.

Opened with no sign-in, the Webapp goes straight through the only sign-in method there is, so behind
umbrelOS's login nobody sees a sign-in screen. With one that has ended (unused for 30 days, or from
before umbrel-signin's secret changed), Hermes showed its own sign-in screen instead, with one button
to press. It now takes the same way through; Hermes's guard against going round in circles applies.

Carried until upstream does this; then drop this file and its COPY and RUN lines in the Dockerfile.
On a Hermes bump, a failed apply here is the signal to check whether upstream changed it.
"""

from pathlib import Path
import os

PATH = Path(os.environ.get("HERMES_DASHBOARD_MIDDLEWARE_PATH", "/opt/hermes/hermes_cli/dashboard_auth/middleware.py"))

OLD = '''    response = _unauth_response(request, reason="invalid_or_expired_session")
    clear_session_cookies('''
NEW = '''    # umbrel: patch-umbrel-expired-signin
    response = _auto_sso_response(request) or _unauth_response(request, reason="invalid_or_expired_session")
    clear_session_cookies('''


def main() -> None:
    source = PATH.read_text(encoding="utf-8")
    if source.count(OLD) != 1:
        raise RuntimeError(f"Expected the expired sign-in's answer exactly once in {PATH}")
    PATH.write_text(source.replace(OLD, NEW), encoding="utf-8")


if __name__ == "__main__":
    main()
