"""A browser whose sign-in has ended goes through the auto sign-in, not to the sign-in screen.

Runs on the patched image's Python: the real middleware answer from Hermes. A developer environment
without Hermes skips these checks.
"""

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
        "app": SimpleNamespace(state=SimpleNamespace()), "state": {},
    })


@unittest.skipIf(middleware is None, "Requires the Hermes image")
class ExpiredSignIn(unittest.TestCase):
    def answer(self, path, *, tried_already=False, providers=1):
        entry = SimpleNamespace(name="umbrel", provider=SimpleNamespace(supports_password=False))
        with (mock.patch.object(middleware, "list_interactive_entries", return_value=[entry] * providers),
              mock.patch.object(middleware, "read_sso_attempt_cookie", return_value=tried_already),
              mock.patch.object(middleware, "audit_log")):
            return middleware._session_expired_response(request(path))

    def test_a_page_goes_straight_to_the_sign_in_and_drops_the_old_one(self):
        response = self.answer("/chats")
        self.assertEqual(response.headers["location"], "/auth/login?provider=umbrel&next=%2Fchats")
        cookies = response.headers.getlist("set-cookie")
        self.assertTrue(any("Max-Age=0" in cookie for cookie in cookies))
        self.assertTrue(any("sso" in cookie and "Max-Age=0" not in cookie for cookie in cookies))

    def test_a_second_try_in_a_row_stops_at_the_sign_in_screen(self):
        self.assertTrue(self.answer("/", tried_already=True).headers["location"].startswith("/login"))

    def test_a_choice_of_sign_ins_is_still_shown(self):
        self.assertTrue(self.answer("/", providers=2).headers["location"].startswith("/login"))

    def test_an_api_call_is_still_told_its_sign_in_ended(self):
        self.assertEqual(self.answer("/api/config").status_code, 401)


if __name__ == "__main__":
    unittest.main()
