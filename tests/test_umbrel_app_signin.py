"""An app's sign-in in the person's browser ends on a page that goes on to the app by itself.

Runs on the patched image's Python: Hermes's real sign-in routes, with umbrel-signin behind them. A
developer environment without Hermes skips these checks.
"""

import base64
import hashlib
import html
import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).parent.parent / "umbrel-context" / "plugins" / "umbrel-signin"

if importlib.util.find_spec("hermes_cli") is not None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli.dashboard_auth import routes
    from hermes_cli.dashboard_auth.registry import ProviderEntry
else:
    routes = None

VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
APP = "http://127.0.0.1:45215/callback"


@unittest.skipIf(routes is None, "Requires the Hermes image")
class AppSignIn(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        spec = importlib.util.spec_from_file_location(
            "umbrel_signin_of_an_app", PLUGIN / "__init__.py", submodule_search_locations=[str(PLUGIN)])
        plugin = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = plugin
        spec.loader.exec_module(plugin)
        provider = plugin.UmbrelSignIn(plugin._Secret(Path(home.name)))
        for name, answer in (("get_provider", provider),
                             ("list_interactive_entries", [ProviderEntry("umbrel", provider)])):
            patcher = mock.patch.object(routes, name, return_value=answer)
            patcher.start()
            self.addCleanup(patcher.stop)
        app = FastAPI()
        app.include_router(routes.router)
        app.state.ui_surface, app.state.auth_required, app.state.webapp_home = "webapp", True, home.name
        self.browser = TestClient(app, base_url="http://umbrel.local:18790", follow_redirects=False)

    def sign_in(self, redirect_uri=APP):
        """What the browser gets at the end of an app's sign-in, and where that sends it."""
        start = self.browser.get("/auth/native/authorize", params={
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", "redirect_uri": redirect_uri, "state": "s&1"})
        self.assertEqual(start.status_code, 302)
        end = self.browser.get(start.headers["location"])
        seconds, _, address = end.headers["refresh"].partition("; url=")
        self.assertEqual(seconds, "0")
        return end, address

    def test_a_page_and_no_redirect_goes_on_to_the_app(self):
        end, address = self.sign_in()
        self.assertEqual(end.status_code, 200)
        self.assertNotIn("location", end.headers)
        self.assertRegex(address, "^" + re.escape(APP) + r"\?code=[\w-]+&state=s%261$")

    def test_the_app_gets_in_with_what_it_brings(self):
        _, address = self.sign_in()
        code = re.search(r"code=([\w-]+)", address)[1]
        given = self.browser.post("/auth/native/token", json={"code": code, "code_verifier": VERIFIER})
        self.assertEqual(given.status_code, 200)
        self.assertTrue(given.json()["access_token"])

    def test_the_link_on_it_goes_to_the_same_place(self):
        # Hermes takes any path at 127.0.0.1 from an app, so also one that would end the link.
        for redirect_uri in (APP, APP + """?a='"><script>alert(1)</script>&b=<i>"""):
            with self.subTest(redirect_uri):
                end, address = self.sign_in(redirect_uri)
                self.assertEqual(html.unescape(re.search(r'<a href="([^"]*)">', end.text)[1]), address)
                self.assertNotIn("<script", end.text)
                self.assertNotIn("<i>", end.text)

    def test_it_is_not_kept_signs_no_browser_in_and_is_not_named_to_the_app(self):
        end, _ = self.sign_in()
        self.assertIn("no-store", end.headers["cache-control"])
        self.assertEqual(end.headers["referrer-policy"], "no-referrer")
        for cookie in end.headers.get_list("set-cookie"):  # it only drops the sign-in's own
            self.assertIn("Max-Age=0", cookie)

    def test_a_browsers_own_sign_in_still_ends_with_a_redirect(self):
        start = self.browser.get("/auth/login", params={"provider": "umbrel", "next": "/chats"})
        end = self.browser.get(start.headers["location"])
        self.assertEqual((end.status_code, end.headers["location"]), (302, "/chats"))
        self.assertNotIn("refresh", end.headers)
        self.assertTrue(any("hermes_session_at" in cookie for cookie in end.headers.get_list("set-cookie")))


if __name__ == "__main__":
    unittest.main()
