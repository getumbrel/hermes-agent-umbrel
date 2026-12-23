"""umbrelOS's sign-in for the Webapp: given away only while umbrelOS's login is on.

login_check.py runs anywhere; the plugin's own checks run on the image's Python, where Hermes is.
"""

import importlib.util
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).parent.parent / "umbrel-context" / "plugins" / "umbrel-signin"
HAS_HERMES = importlib.util.find_spec("hermes_cli") is not None


def load(name, file):
    spec = importlib.util.spec_from_file_location(
        name, PLUGIN / file, submodule_search_locations=[str(PLUGIN)] if file == "__init__.py" else None)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


login_check = load("umbrel_login_check", "login_check.py")

LOGIN_1 = "http://10.21.0.1:2000/?origin=host&app=hermes-agent&path=%2F"
LOGIN_2 = "http://10.21.0.1:2000/app-auth?origin=host&app=hermes-agent&path=%2F"


class Gateway:
    """An app gateway that answers as told: (status, Location), or None to never answer."""

    def __init__(self, answer):
        self.answer = answer
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if outer.answer is None:
                    time.sleep(1)
                    return
                status, location = outer.answer
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class LoginCheck(unittest.TestCase):
    def test_the_login_page_of_umbrelos_1_and_2_means_on(self):
        for location in (LOGIN_1, LOGIN_2):
            with self.subTest(location), Gateway((302, location)) as gateway:
                self.assertTrue(login_check.LoginCheck(gateway.url).required())

    def test_anything_else_means_off(self):
        for answer in ((200, None), (302, "/auth/login?provider=umbrel"), (302, "/login?next=%2F"),
                       (302, "http://10.21.0.1:2001/?app=x&path=%2F"), (302, "http://[bad"), (200, LOGIN_2),
                       (401, None), (502, None)):
            with self.subTest(answer), Gateway(answer) as gateway:
                self.assertFalse(login_check.LoginCheck(gateway.url).required())

    def test_no_gateway_means_off(self):
        with Gateway((302, LOGIN_2)) as gateway:
            url = gateway.url
        self.assertFalse(login_check.LoginCheck(url).required())

    def test_a_gateway_waiting_on_this_webapp_means_off_and_later_tries_wait_less(self):
        with Gateway(None) as gateway, mock.patch.object(login_check, "_WAIT", 0.4), \
                mock.patch.object(login_check, "_WAIT_AFTER_OFF", 0.05), \
                mock.patch.object(login_check, "_OFF_REMEMBERED", 0):
            check = login_check.LoginCheck(gateway.url)
            self.assertFalse(check.required())
            started = time.monotonic()
            self.assertFalse(check.required())
            self.assertLess(time.monotonic() - started, 0.3)

    def test_off_is_remembered_for_a_moment(self):
        with Gateway((200, None)) as gateway:
            check = login_check.LoginCheck(gateway.url)
            self.assertFalse(check.required())
            gateway.answer = (302, LOGIN_2)
            self.assertFalse(check.required())
            check._off_at -= login_check._OFF_REMEMBERED
            self.assertTrue(check.required())

    def test_every_sign_in_asks_again(self):
        with Gateway((302, LOGIN_2)) as gateway, mock.patch.object(login_check, "_OFF_REMEMBERED", 0):
            check = login_check.LoginCheck(gateway.url)
            self.assertTrue(check.required())
            gateway.answer = (200, None)
            self.assertFalse(check.required())
            gateway.answer = (302, LOGIN_2)
            self.assertTrue(check.required())


@unittest.skipUnless(HAS_HERMES, "Requires the Hermes image")
class SignIn(unittest.TestCase):
    def setUp(self):
        self.plugin = load("umbrel_signin", "__init__.py")
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patcher = mock.patch.object(self.plugin, "get_hermes_home", lambda: Path(home.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def registered(self, **env):
        context = mock.Mock()
        with mock.patch.dict(self.plugin.os.environ, env, clear=True):
            self.plugin.register(context)
        return [call.args[0] for call in context.register_dashboard_auth_provider.call_args_list]

    def test_a_sign_in_goes_through_while_the_login_is_on(self):
        provider = self.plugin.UmbrelSignIn(lambda: True)
        started = provider.start_login(redirect_uri="http://umbrel.local:18790/auth/callback")
        self.assertTrue(started.redirect_url.startswith("/auth/callback?code="))
        self.assertIn("state=", started.cookie_payload["hermes_session_pkce"])

    def test_nobody_is_signed_in_while_it_is_off(self):
        provider = self.plugin.UmbrelSignIn(lambda: False)
        started = provider.start_login(redirect_uri="http://umbrel.local:18790/auth/callback")
        self.assertEqual(started.redirect_url, self.plugin.LOGIN_OFF_PAGE)
        self.assertEqual(provider._codes, {})

    def test_a_sign_in_from_before_the_check_no_longer_counts(self):
        old = self.plugin.get_hermes_home() / "webapp" / "umbrel-signin.key"
        old.parent.mkdir(parents=True)
        old.write_text("11" * 32)
        token = self.plugin._sign({"kind": "access", "exp": int(time.time()) + 600}, bytes.fromhex("11" * 32))
        self.assertIsNone(self.plugin.UmbrelSignIn(lambda: True).verify_session(access_token=token))

    def test_it_registers_only_when_it_can_check(self):
        self.assertEqual(self.registered(), [])
        self.assertEqual(self.registered(HERMES_UMBREL_SIGNIN="1"), [])
        self.assertEqual(len(self.registered(HERMES_UMBREL_SIGNIN="1", HERMES_UMBREL_LOGIN_URL="http://10.21.0.1:18790/")), 1)
        self.assertEqual(len(self.registered(HERMES_UMBREL_SIGNIN="1", HERMES_UMBREL_LOGIN_URL="none")), 1)


if __name__ == "__main__":
    unittest.main()
