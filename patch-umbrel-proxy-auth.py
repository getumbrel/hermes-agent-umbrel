#!/usr/bin/env python3
"""Keep the dashboard open on the app's container network, for Murmur 0.19 and older.

The Hermes Agent app's face is the gateway's Webapp, behind umbrelOS's login, which signs a browser
in by itself (the umbrel-signin plugin). Murmur 0.19 and older reach the app at its dashboard
instead, over the container network, by the key in the dashboard's page, so the dashboard keeps
running there with no sign-in of its own, as it always has. No browser reaches it: umbrelOS's app
proxy opens the Webapp.

Only `hermes dashboard` skips sign-in, so the gateway and its Webapp keep theirs, also when the
dashboard starts one (a restart). The dashboard's s6 run script starts it without the Webapp's
deployment key (HERMES_DASHBOARD_SESSION_TOKEN), so the dashboard's page carries a key of its own.

Drop it with HERMES_DASHBOARD once no Murmur in use needs the dashboard (see the README).
"""

from pathlib import Path
import os


WEB_SERVER_PATH = Path(
    os.environ.get(
        "HERMES_WEB_SERVER_PATH", "/opt/hermes/hermes_cli/web_server_boundary.py"
    )
)
DASHBOARD_RUN_PATH = Path(
    os.environ.get("HERMES_DASHBOARD_RUN_PATH", "/etc/s6-overlay/s6-rc.d/dashboard/run")
)

FUNCTION_START = "def should_require_auth(host: str, allow_public: bool = False) -> bool:"
RETURN_LINE = "    return host not in _LOOPBACK_HOST_VALUES\n"
BYPASS = '''    # Umbrel: the Hermes Agent app's dashboard, kept for Murmur 0.19 and older on the app's
    # container network, where no browser reaches it (umbrelOS's login opens the Webapp). Only
    # `hermes dashboard` skips sign-in: the gateway, and the Webapp it serves, keep theirs.
    if os.environ.get("HERMES_UMBREL_APP_PROXY_AUTH", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    } and __import__("sys").argv[1:2] == ["dashboard"]:
        return False
'''

RUN_ANCHOR = "cd /opt/data\n"
RUN_ADDITION = '''
# Umbrel: the dashboard makes its own page key. The Webapp's deployment key, and its umbrelOS
# sign-in, are the gateway's alone.
unset HERMES_DASHBOARD_SESSION_TOKEN HERMES_UMBREL_SIGNIN
'''


def main() -> None:
    text = WEB_SERVER_PATH.read_text(encoding="utf-8")
    start = text.find(FUNCTION_START)
    if start == -1:
        raise RuntimeError("Expected upstream should_require_auth() not found")
    insert_at = text.find(RETURN_LINE, start)
    if insert_at == -1:
        raise RuntimeError("Expected should_require_auth() return line not found")
    if BYPASS in text[start:insert_at]:
        raise RuntimeError("Umbrel dashboard bypass already applied")
    WEB_SERVER_PATH.write_text(text[:insert_at] + BYPASS + text[insert_at:], encoding="utf-8")

    run = DASHBOARD_RUN_PATH.read_text(encoding="utf-8")
    if run.count(RUN_ANCHOR) != 1:
        raise RuntimeError(f"Expected exactly one {RUN_ANCHOR!r} in {DASHBOARD_RUN_PATH}")
    if RUN_ADDITION in run:
        raise RuntimeError(f"{DASHBOARD_RUN_PATH} is already patched")
    at = run.index(RUN_ANCHOR) + len(RUN_ANCHOR)
    DASHBOARD_RUN_PATH.write_text(run[:at] + RUN_ADDITION + run[at:], encoding="utf-8")


if __name__ == "__main__":
    main()
