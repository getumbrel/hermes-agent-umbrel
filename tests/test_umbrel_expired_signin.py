"""A browser whose sign-in has ended goes through the auto sign-in, not to the sign-in screen, whether
it expired or Hermes's own sign-out ended it.

Runs on the patched image's Python: the real middleware answer from Hermes. A developer environment
without Hermes skips these checks.
"""

import asyncio
import importlib.util
import unittest
from types import SimpleNamespace
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from starlette.requests import Request
    from hermes_cli.dashboard_auth import middleware
else:
    middleware = None


def request(path, cookie=""):
    return Request({
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http", "path": path,
        "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": [(b"host", b"umbrel.local:18790"), (b"cookie", cookie.encode())],
        "client": ("10.21.0.1", 50000), "server": ("umbrel.local", 18790),
        "app": SimpleNamespace(state=SimpleNamespace(ui_surface="webapp", auth_required=True)), "state": {},
    })


@unittest.skipIf(middleware is None, "Requires the Hermes image")
class EndedSignIn(unittest.TestCase):
    def answers(self, path, *, tried_already=False, providers=1):
        """To a sign-in that expired, and to one that Hermes's own sign-out ended."""
        entry = SimpleNamespace(name="umbrel", provider=SimpleNamespace(supports_password=False))
        with (mock.patch.object(middleware, "list_interactive_entries", return_value=[entry] * providers),
              mock.patch.object(middleware, "read_sso_attempt_cookie", return_value=tried_already),
              mock.patch.object(middleware, "read_session_cookies", return_value=("ended", "ended")),
              mock.patch.object(middleware.webapp_sign_in, "check", return_value=False),
              mock.patch("hermes_cli.dashboard_auth.plugin_activation.has_plugin_activation_token", return_value=False),
              mock.patch.object(middleware, "audit_log")):
            yield "expired", middleware._session_expired_response(request(path))
            yield "signed out", asyncio.run(
                middleware.gated_auth_middleware(request(path), mock.AsyncMock(side_effect=AssertionError("let in"))))

    def test_a_page_goes_straight_to_the_sign_in(self):
        for ended, response in self.answers("/chats"):
            with self.subTest(ended):
                self.assertEqual(response.headers["location"], "/auth/login?provider=umbrel&next=%2Fchats")
                cookies = response.headers.getlist("set-cookie")
                self.assertTrue(any("sso" in cookie and "Max-Age=0" not in cookie for cookie in cookies))
                if ended == "expired":  # and drops it; the new one replaces the other
                    self.assertTrue(any("Max-Age=0" in cookie for cookie in cookies))

    def test_a_second_try_in_a_row_stops_at_the_sign_in_screen(self):
        for ended, response in self.answers("/", tried_already=True):
            with self.subTest(ended):
                self.assertTrue(response.headers["location"].startswith("/login"))

    def test_a_choice_of_sign_ins_is_still_shown(self):
        for ended, response in self.answers("/", providers=2):
            with self.subTest(ended):
                self.assertTrue(response.headers["location"].startswith("/login"))

    def test_an_api_call_is_still_told_its_sign_in_ended(self):
        for ended, response in self.answers("/api/config"):
            with self.subTest(ended):
                self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
