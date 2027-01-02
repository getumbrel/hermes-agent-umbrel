#!/usr/bin/env python3
"""End an app's sign-in with a page that goes on to the app by itself, instead of a redirect.

Hermes's desktop app, and Murmur's single sign-on, sign in through the person's browser and get the
answer at 127.0.0.1 on that computer. A browser that isn't logged in to the Umbrel yet asks for the
password on umbrelOS's login page first. umbrelOS 2 sends that on as a form, and that page lets a form
go to the Umbrel's own address only (``form-action`` in its Content-Security-Policy). Chrome and
Safari hold every redirect after the form to it as well, and dropped the last one: the login page kept
spinning, and the app never got its answer. A page ends the form, and what comes after a page is no
part of it.

Carried for as long as the app runs on an umbrelOS whose login page does that; then drop this file and
its COPY and RUN lines in the Dockerfile. On a Hermes bump, a failed apply here is the signal to check
how upstream ends this sign-in now.
"""

from pathlib import Path
import os

PATH = Path(os.environ.get("HERMES_DASHBOARD_ROUTES_PATH", "/opt/hermes/hermes_cli/dashboard_auth/routes.py"))

CHANGES = (
    ('''@router.get("/auth/callback", name="auth_callback")
''',
     '''def _on_to_the_app(address: str) -> HTMLResponse:
    """umbrel: patch-umbrel-app-signin. It loads nothing that could hold it up. The link is for a browser
    that doesn't go on by itself."""
    from html import escape

    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Hermes Agent</title>'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        '<p style="margin-top: 40vh; text-align: center; font: 1rem system-ui">'
        f'<a href="{escape(address)}">Continue to the app</a>',
        headers={**_PAGE_HEADERS, "Referrer-Policy": "no-referrer", "Refresh": f"0; url={address}"})


@router.get("/auth/callback", name="auth_callback")
'''),
    ('''    resp = RedirectResponse(url=target, status_code=302)
    if not native:
        _set_session(resp, request, session)
''',
     '''    resp = RedirectResponse(url=target, status_code=302)
    if native:  # umbrel: patch-umbrel-app-signin
        resp = _on_to_the_app(resp.headers["location"])
    else:
        _set_session(resp, request, session)
'''),
)


def main() -> None:
    source = PATH.read_text(encoding="utf-8")
    for old, new in CHANGES:
        if source.count(old) != 1:
            raise RuntimeError(f"Expected this end of a sign-in exactly once in {PATH}:\n{old}")
        source = source.replace(old, new)
    PATH.write_text(source, encoding="utf-8")


if __name__ == "__main__":
    main()
