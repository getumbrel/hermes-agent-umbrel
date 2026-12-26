"""umbrelOS's sign-in for the Webapp: anyone who reaches it gets one. All of them end when umbrelOS's
login is turned off and on again, and each one 30 days after its person passed that login.

login_check.py runs anywhere; the plugin's own checks run on the image's Python, where Hermes is.
"""

import asyncio
import datetime
import gc
import importlib.util
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

LOGIN_1 = "http://10.21.0.1:2000/?origin=host&app=hermes-agent&path=%2Ffavicon.ico"
LOGIN_2 = "http://10.21.0.1:2000/app-auth?origin=host&app=hermes-agent&path=%2Ffavicon.ico"
ON, OFF = (302, LOGIN_2), (404, None)


class Gateway:
    """An app gateway that answers as told: (status, Location), or None to never answer."""

    def __init__(self, answer):
        self.answer = answer
        self.asked = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.asked += 1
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

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class Socket:
    """An open chat, as Hermes closes it."""

    closed = None

    async def close(self, code, reason):
        self.closed = code


def until(check, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def answer(watch, seconds=10):
    """Puts the question again and returns what is known after it. Give it *seconds* if no answer comes."""
    now = time.monotonic()
    watch.ask_now()
    until(lambda: watch._asked_at >= now, seconds)
    return watch.on


class Watching(unittest.TestCase):
    def test_the_login_page_of_umbrelos_1_and_2_means_on(self):
        for location in (LOGIN_1, LOGIN_2):
            with self.subTest(location), Gateway((302, location)) as gateway:
                self.assertIs(answer(login_check.LoginWatch(gateway.url)), True)

    def test_any_other_answer_means_off(self):
        for other in ((200, None), (302, "/auth/login?provider=umbrel"), (302, "/login?next=%2F"),
                      (302, "http://10.21.0.1:2001/?app=x&path=%2F"), (302, "http://[bad"), (200, LOGIN_2),
                      (401, None), (404, None)):
            with self.subTest(other), Gateway(other) as gateway:
                self.assertIs(answer(login_check.LoginWatch(gateway.url)), False)

    def test_the_gateways_own_trouble_changes_nothing(self):
        with Gateway(ON) as gateway:
            watch = login_check.LoginWatch(gateway.url)
            answer(watch)
            gateway.answer = (502, None)
            asked = gateway.asked
            watch.ask_now()
            self.assertTrue(until(lambda: gateway.asked > asked))
            self.assertIs(answer(watch, 0.2), True)

    def test_no_answer_changes_nothing(self):
        with Gateway(ON) as gateway, mock.patch.object(login_check, "_TIMEOUT", 0.1):
            watch, silent = login_check.LoginWatch(gateway.url), login_check.LoginWatch(gateway.url)
            self.assertIs(answer(watch), True)
            gateway.answer = None
            self.assertIs(answer(watch, 0.5), True)
            self.assertIsNone(answer(silent, 0.5))
        self.assertIs(answer(watch, 0.5), True)  # nor does a gateway that's gone
        self.assertIsNone(answer(silent, 0.5))

    def test_it_notices_the_switch_by_itself_and_says_when_it_goes_on(self):
        went_on = mock.Mock()
        with Gateway(OFF) as gateway, mock.patch.object(login_check, "_EVERY", 0.02):
            watch = login_check.LoginWatch(gateway.url, went_on)
            self.assertIs(answer(watch), False)
            went_on.assert_not_called()
            for times in (1, 2):
                gateway.answer = ON
                self.assertTrue(until(lambda: went_on.call_count == times))
                self.assertIs(watch.on, True)
                asked = gateway.asked
                self.assertTrue(until(lambda: gateway.asked > asked + 2))  # still on: said once
                self.assertEqual(went_on.call_count, times)
                gateway.answer = OFF
                self.assertTrue(until(lambda: watch.on is False))

    def test_it_passes_on_each_new_answer_before_it_counts(self):
        told = []
        with Gateway(ON) as gateway:
            watch = login_check.LoginWatch(gateway.url, heard=lambda on: told.append((on, watch._on)))
            for state in (ON, ON, OFF, OFF, ON):
                gateway.answer = state
                answer(watch)
            self.assertEqual(told, [(True, None), (False, True), (True, False)])

    def test_it_never_passes_on_a_missing_answer(self):
        heard = mock.Mock()
        with Gateway(ON) as gateway:
            watch = login_check.LoginWatch(gateway.url, heard=heard)
            answer(watch)
            with mock.patch.object(login_check, "_SIGN_IN_WAIT", 0.05):
                self.assertFalse(watch.on_since(time.monotonic()))
            self.assertIs(watch.on, False)  # it counts as off
            self.assertIs(answer(watch), True)
        heard.assert_called_once_with(True)

    def test_an_answer_that_could_not_be_noted_is_passed_on_again(self):
        heard = mock.Mock(side_effect=[OSError("disk full"), None, None])
        with Gateway(ON) as gateway:
            watch = login_check.LoginWatch(gateway.url, heard=heard)
            with self.assertLogs(login_check.log, "ERROR"):
                self.assertIs(answer(watch), True)  # and counts all the same
            answer(watch)
            answer(watch)
        self.assertEqual(heard.call_args_list, [mock.call(True)] * 2)

    def test_a_gateway_that_cannot_be_asked_counts_as_off_after_a_while(self):
        went_on = mock.Mock()
        with Gateway(ON) as gateway, mock.patch.object(login_check, "_UNTIL_KNOWN", 0.02), \
                mock.patch.object(login_check, "_GIVE_UP", 0.3):
            watch = login_check.LoginWatch(gateway.url, went_on)
            port, watch._port = watch._port, 1
            self.assertIsNone(watch.on)
            with self.assertLogs(login_check.log, "WARNING"):
                self.assertTrue(until(lambda: watch.on is False))
            watch._port = port
            self.assertIs(answer(watch), True)
            self.assertTrue(until(lambda: went_on.called))

    def test_only_an_answer_to_a_later_question_counts_for_a_sign_in(self):
        with Gateway(ON) as gateway:
            watch = login_check.LoginWatch(gateway.url)
            answer(watch)
            started = time.monotonic()
            with mock.patch.object(login_check, "_SIGN_IN_WAIT", 0.05):
                self.assertFalse(watch.on_since(started))
            self.assertIs(watch.on, False)  # it answers at once when it's on
            answer(watch)
            watch.ask_now()
            self.assertTrue(watch.on_since(started))
            gateway.answer = OFF
            started = time.monotonic()
            watch.ask_now()
            self.assertFalse(watch.on_since(started))

    def test_a_sign_in_waits_only_a_moment_while_the_login_is_off(self):
        with Gateway(OFF) as gateway, mock.patch.object(login_check, "_SIGN_IN_WAIT", 60):
            watch = login_check.LoginWatch(gateway.url)
            answer(watch)
            gateway.answer = None  # as when this Webapp has to answer, and is waiting here
            watch.ask_now()
            started = time.monotonic()
            self.assertFalse(watch.on_since(started))
            self.assertLess(time.monotonic() - started, 30)

    def test_a_sign_in_just_as_the_login_goes_on_waits_until_all_before_it_has_ended(self):
        ended = []
        with Gateway(OFF) as gateway, mock.patch.object(login_check, "_SIGN_IN_WAIT_OFF", 0.5):
            watch = login_check.LoginWatch(
                gateway.url, heard=lambda on: on and (time.sleep(1), ended.append(True)))
            answer(watch)
            gateway.answer = ON
            started = time.monotonic()
            watch.ask_now()
            self.assertTrue(watch.on_since(started))
            self.assertEqual(ended, [True])

    def test_reading_it_never_waits_for_the_gateway(self):
        with Gateway(None) as gateway:
            watch = login_check.LoginWatch(gateway.url)
            started = time.monotonic()
            self.assertIsNone(watch.on)
            self.assertLess(time.monotonic() - started, 0.8)  # it answers after 1 s
            self.assertTrue(until(lambda: gateway.asked))

    def test_it_stops_asking_once_nobody_holds_it(self):
        with Gateway(OFF) as gateway, mock.patch.object(login_check, "_EVERY", 0.02):
            watch = login_check.LoginWatch(gateway.url)
            answer(watch)
            thread = watch._thread
            del watch
            gc.collect()
            thread.join(10)
            self.assertFalse(thread.is_alive())

    def test_it_takes_only_an_http_address(self):
        for url in ("none", "https://10.21.0.1:18790/", "http://:18790/"):
            with self.subTest(url), self.assertRaises(ValueError):
                login_check.LoginWatch(url)


@unittest.skipUnless(HAS_HERMES, "Requires the Hermes image")
class SignIn(unittest.TestCase):
    def setUp(self):
        self.plugin = load("umbrel_signin", "__init__.py")
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.key = self.home / "webapp" / "umbrel-signin-2.key"
        patcher = mock.patch.object(self.plugin, "get_hermes_home", lambda: self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gateway = Gateway(ON)
        self.addCleanup(self.gateway.__exit__)
        self.provider = self.start()

    def start(self):
        """The plugin as Hermes loads it: at a start, and again while it runs."""
        secret = self.plugin._Secret(self.home)
        return self.plugin.UmbrelSignIn(
            secret, login_check.LoginWatch(self.gateway.url, self.plugin._close_connections, secret.login_is))

    def turn(self, state, *providers):
        self.gateway.answer = state
        for provider in providers or [self.provider]:
            self.assertIs(answer(provider._login), state is ON)

    def later(self, **time_passed):
        """The plugin's clock, that much ahead."""
        ahead = datetime.timedelta(**time_passed).total_seconds()
        return mock.patch.object(self.plugin, "time", types.SimpleNamespace(
            time=lambda: time.time() + ahead, monotonic=time.monotonic))

    def sign_in(self, provider=None):
        provider = provider or self.provider
        started = provider.start_login(redirect_uri="http://umbrel.local:18790/auth/callback")
        path, _, query = started.redirect_url.partition("?")
        self.assertEqual(path, "/auth/callback")
        given = dict(pair.split("=", 1) for pair in query.split("&"))
        cookie = dict(pair.split("=", 1) for pair in started.cookie_payload["hermes_session_pkce"].split(";"))
        return provider.complete_login(
            code=given["code"], state=given["state"], code_verifier=cookie["verifier"], redirect_uri="")

    def works(self, session, provider=None):
        """Whether *session* is accepted, and whether it renews: always both or neither."""
        provider = provider or self.provider
        accepted = provider.verify_session(access_token=session.access_token) is not None
        try:
            provider.refresh_session(refresh_token=session.refresh_token)
            renews = True
        except self.plugin.RefreshExpiredError:
            renews = False
        self.assertEqual(accepted, renews)
        return accepted

    def test_one_made_behind_the_login_goes_on_while_the_login_is_off(self):
        self.turn(ON)
        session = self.sign_in()
        for state in (ON, OFF, OFF):
            self.turn(state)
            self.assertTrue(self.works(session))
        renewed = self.provider.refresh_session(refresh_token=session.refresh_token)
        self.assertTrue(self.works(renewed))

    def test_turning_the_login_off_and_on_ends_every_sign_in(self):
        self.turn(ON)
        behind = self.sign_in()
        self.turn(OFF)
        outside = self.sign_in()
        renewed = self.provider.refresh_session(refresh_token=outside.refresh_token)
        self.assertTrue(self.works(behind) and self.works(outside) and self.works(renewed))
        self.turn(ON)
        self.assertFalse(self.works(behind) or self.works(outside) or self.works(renewed))
        again = self.sign_in()
        self.turn(ON)
        self.assertTrue(self.works(again))

    def test_a_slow_gateway_ends_only_what_was_signed_in_meanwhile(self):
        self.turn(ON)
        behind = self.sign_in()
        self.gateway.answer = None
        with mock.patch.object(login_check, "_SIGN_IN_WAIT", 0.05):
            meanwhile = self.sign_in()
        self.assertTrue(self.works(behind) and self.works(meanwhile))
        self.turn(ON)
        self.assertTrue(self.works(behind))
        self.assertFalse(self.works(meanwhile))

    def test_one_renewed_just_as_the_login_goes_on_ends_too(self):
        self.turn(ON)
        session = self.sign_in()
        self.turn(OFF)
        accepted = self.provider._accepted

        def and_then_it_goes_on(*args):
            payload = accepted(*args)
            self.turn(ON)
            return payload

        with mock.patch.object(self.provider, "_accepted", and_then_it_goes_on):
            renewed = self.provider.refresh_session(refresh_token=session.refresh_token)
        self.assertFalse(self.works(renewed))

    def test_one_lasts_30_days_from_the_login_however_often_it_renews(self):
        self.turn(ON)
        session = self.sign_in()
        for days in (10, 20, 29.99):
            with self.later(days=days):
                session = self.provider.refresh_session(refresh_token=session.refresh_token)
                self.assertTrue(self.works(session))
        with self.later(days=30):
            self.assertFalse(self.works(session))
            self.turn(OFF)
            self.assertTrue(self.works(session))  # the login has nothing to do with it now
            self.turn(ON)
            self.assertFalse(self.works(session))
            self.assertTrue(self.works(self.sign_in()))

    def test_one_that_renews_while_the_login_is_off_goes_on(self):
        self.turn(OFF)
        session = self.sign_in()
        for days in (25, 50, 75):
            with self.later(days=days):
                session = self.provider.refresh_session(refresh_token=session.refresh_token)
                self.assertTrue(self.works(session))

    def test_one_made_right_after_the_login_went_on_counts_as_behind_it(self):
        self.turn(OFF)
        self.gateway.answer = ON  # and the plugin doesn't know yet
        self.assertTrue(self.works(self.sign_in()))
        self.assertIs(self.provider._login.on, True)

    def test_one_made_right_after_the_login_went_off_does_not(self):
        self.turn(ON)
        self.gateway.answer = OFF
        session = self.sign_in()
        self.turn(ON)
        self.assertFalse(self.works(session))

    def refused_for_now(self, session, provider):
        for ask in (lambda: provider.verify_session(access_token=session.access_token),
                    lambda: provider.refresh_session(refresh_token=session.refresh_token)):
            with self.assertRaises(self.plugin.ProviderError):
                ask()

    def test_a_restart_ends_nothing_and_needs_no_answer_for_one_made_behind_the_login(self):
        self.turn(ON)
        behind = self.sign_in()
        self.gateway.answer = None
        with mock.patch.object(login_check, "_SIGN_IN_WAIT", 0.05):
            meanwhile = self.sign_in()
        restarted = self.start()
        self.assertTrue(self.works(behind, restarted))
        self.refused_for_now(meanwhile, restarted)
        self.turn(ON, restarted)
        self.assertTrue(self.works(behind, restarted))
        self.assertFalse(self.works(meanwhile, restarted))

    def test_a_restart_does_not_forget_that_the_login_was_off(self):
        for next_state in (OFF, ON):
            with self.subTest(next_state):
                self.turn(ON)
                behind = self.sign_in()
                self.turn(OFF)
                outside = self.sign_in()
                self.gateway.answer = None
                restarted = self.start()
                self.refused_for_now(behind, restarted)
                self.refused_for_now(outside, restarted)
                self.turn(next_state, restarted)
                self.assertIs(self.works(behind, restarted), next_state is OFF)
                self.assertIs(self.works(outside, restarted), next_state is OFF)

    def test_loaded_again_whichever_copy_hears_of_the_switch_ends_them(self):
        self.turn(ON)
        session = self.sign_in()
        self.turn(OFF)
        other = self.start()
        self.assertIs(answer(other._login), False)
        self.gateway.answer = ON
        self.assertIs(answer(other._login), True)
        self.assertFalse(self.works(session))
        again = self.sign_in(other)
        self.turn(ON)  # the first copy hears of it last, and there's nothing left to end
        self.assertTrue(self.works(again) and self.works(again, other))

    def test_the_key_is_whole_private_and_new_once_its_file_is_gone(self):
        self.turn(ON)
        session = self.sign_in()
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(bytes.fromhex(self.key.read_text())), 32)
        for cut_short in ("", "00", "not hex"):
            self.assertTrue(self.works(session))
            self.key.write_text(cut_short)
            self.assertFalse(self.works(session))
            session = self.sign_in()
        self.key.unlink()
        self.assertFalse(self.works(session))
        self.assertEqual([path.name for path in self.key.parent.iterdir()], [self.key.name])

    def test_a_sign_in_works_without_an_answer(self):
        self.gateway.answer = None
        with mock.patch.object(login_check, "_SIGN_IN_WAIT", 0.05):
            session = self.sign_in()
        self.assertTrue(self.works(session))
        self.turn(ON)
        self.assertFalse(self.works(session))

    def test_one_from_before_this_counts_as_made_while_it_was_off(self):
        old = self.plugin._sign({"kind": "access", "exp": int(time.time()) + 600}, self.provider._secret.read())
        self.turn(OFF)
        self.assertIsNotNone(self.provider.verify_session(access_token=old))
        self.turn(ON)
        self.assertIsNone(self.provider.verify_session(access_token=old))

    def test_with_none_one_lasts_until_there_is_something_to_ask(self):
        provider = self.plugin.UmbrelSignIn(self.provider._secret)
        session = self.sign_in(provider)
        for days in (25, 50, 75):
            with self.later(days=days):
                session = provider.refresh_session(refresh_token=session.refresh_token)
                self.assertTrue(self.works(session, provider))
        self.turn(ON)
        self.assertFalse(self.works(session))  # the same home, now with an address to ask

    def test_a_code_works_once_and_for_a_minute(self):
        started = self.provider.start_login(redirect_uri="/auth/callback")
        code, (state, verifier, at) = next(iter(self.provider._codes.items()))
        self.provider._codes[code] = (state, verifier, at - self.plugin._CODE_TTL)
        for _ in range(2):
            with self.assertRaises(self.plugin.InvalidCodeError):
                self.provider.complete_login(code=code, state=state, code_verifier=verifier, redirect_uri="")
        self.assertIn("state=", started.cookie_payload["hermes_session_pkce"])

    def test_going_on_ends_open_sockets_and_the_tickets_for_new_ones(self):
        from hermes_cli import web_session_sockets, webapp_sign_in
        from hermes_cli.dashboard_auth import ws_tickets

        async def run():
            browser, app, murmur = Socket(), Socket(), Socket()
            with mock.patch.object(web_session_sockets, "_admission_current", lambda binding: True):
                web_session_sockets.track(browser, "generation")
                web_session_sockets.track(app, "native:0123")
            ticket = ws_tickets.mint_ticket(user_id="owner", provider="umbrel")
            await asyncio.to_thread(self.plugin._close_connections)
            await asyncio.sleep(0.05)
            with self.assertRaises(ws_tickets.TicketInvalid):
                ws_tickets.consume_ticket(ticket)
            return browser.closed, app.closed, murmur.closed

        self.assertEqual(asyncio.run(run()), (4401, 4401, None))
        self.assertTrue(webapp_sign_in.is_current)

    def with_webapp(self, **state):
        """Hermes's web server as far as this needs it: the real one takes seconds to load."""
        import hermes_cli

        web_server = types.SimpleNamespace(
            _SESSION_TOKEN="before", app=types.SimpleNamespace(state=types.SimpleNamespace(**state)))
        for patcher in (mock.patch.dict(sys.modules, {"hermes_cli.web_server": web_server}),
                        mock.patch.object(hermes_cli, "web_server", web_server, create=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return web_server

    def test_a_chat_let_in_just_before_the_login_went_on_does_not_open_after_it(self):
        from hermes_cli import browser_credential, web_session_sockets, webapp_sign_in
        from hermes_cli.dashboard_auth import ws_tickets

        web_server = self.with_webapp(ui_surface="webapp", auth_required=True, webapp_home=self.home)
        request = types.SimpleNamespace(state=types.SimpleNamespace(), app=web_server.app)
        self.addCleanup(webapp_sign_in._reset_for_tests)

        def ticket_opens(sign_in):
            ticket = ws_tickets.mint_ticket(user_id="owner", provider="umbrel", extra={"sign_in": sign_in})
            return web_session_sockets.ticket_refusal(
                ws_tickets.consume_ticket(ticket), "gateway", auth_required=True) is None

        async def stays_open(sign_in):
            socket = Socket()
            web_session_sockets.track(socket, sign_in)
            await asyncio.sleep(0.05)
            return socket.closed is None

        self.turn(ON)
        app, _ = webapp_sign_in.gave_native_app(request, self.sign_in())
        browser = browser_credential.generation()
        for state, opens in ((OFF, True), (ON, False)):
            self.turn(state)
            for sign_in in (app, browser):
                self.assertIs(ticket_opens(sign_in), opens)
                self.assertIs(asyncio.run(stays_open(sign_in)), opens)
        kept = (self.home / "webapp" / "session-token").read_text().strip()
        self.assertEqual(web_server._SESSION_TOKEN, kept)  # so a restart ends no sign-in made since

    def test_it_leaves_a_hermes_that_is_still_starting_alone(self):
        session = self.sign_in()
        web_server = self.with_webapp()
        self.turn(OFF)
        self.turn(ON)
        self.assertFalse(self.works(session))
        self.assertEqual(web_server._SESSION_TOKEN, "before")

    def registered(self, *command, **env):
        context = mock.Mock()
        with mock.patch.dict(self.plugin.os.environ, env, clear=True), \
                mock.patch.object(sys, "argv", ["hermes", *command]):
            self.plugin.register(context)
        return [call.args[0] for call in context.register_dashboard_auth_provider.call_args_list]

    def test_it_registers_only_when_it_is_told_what_to_ask(self):
        self.assertEqual(self.registered(), [])
        self.assertEqual(self.registered(HERMES_UMBREL_SIGNIN="1"), [])
        self.assertEqual(len(self.registered(HERMES_UMBREL_SIGNIN="1", HERMES_UMBREL_LOGIN_URL=self.gateway.url)), 1)
        self.assertEqual(len(self.registered(HERMES_UMBREL_SIGNIN="1", HERMES_UMBREL_LOGIN_URL="none")), 1)

    def test_only_the_gateway_asks_before_anyone_comes(self):
        env = {"HERMES_UMBREL_SIGNIN": "1", "HERMES_UMBREL_LOGIN_URL": self.gateway.url}
        [elsewhere] = self.registered("chat", **env)
        self.assertIsNone(elsewhere._login._thread)
        [gateway] = self.registered("gateway", "run", **env)
        self.assertTrue(until(lambda: gateway._login._on is True))


if __name__ == "__main__":
    unittest.main()
