"""Unit tests for the murmur-screen plugin's own logic (no screen, no Hermes).

Run them with the image's own Python, like the murmur-mail tests:

  docker run --rm -v "$PWD:/src:ro" --entrypoint /opt/hermes/.venv/bin/python \\
    murmur-local/hermes-agent-umbrel:v0.22.5-screen -m unittest discover -s /src/tests -v

The tool against a real Hermes, its screen and its display lease is covered by Murmur's contract
suite (test/contract/screen.contract.ts in getumbrel/murmur).
"""

from __future__ import annotations

import importlib.util
from contextlib import ExitStack, suppress
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "umbrel-context" / "plugins" / "murmur-screen"


def _load_package():
    spec = importlib.util.spec_from_file_location("murmur_screen_under_test", PLUGIN / "__init__.py", submodule_search_locations=[str(PLUGIN)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


screen = _load_package()
driving = screen.driving


class Clock:
    """A clock the wait moves forward one tick at a time, so 30 minutes take no time at all."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def wait(holder_at, *, interrupted_at=None, wait_s=60):
    """Runs the wait against a lease that follows `holder_at(now)`, counting the keep-alives."""
    clock = Clock()
    kept = []
    result = screen.wait_for_hand_back(
        human_holds=lambda: holder_at(clock.now),
        keep=lambda: kept.append(clock.now),
        interrupted=lambda: interrupted_at is not None and clock.now >= interrupted_at,
        clock=clock,
        sleep=clock.sleep,
        wait_s=wait_s,
    )
    return result, kept, clock.now


class Waiting(unittest.TestCase):
    def test_a_hand_back_returns_with_how_long_they_had_it(self):
        result, kept, ended = wait(lambda now: 5 <= now < 47)
        self.assertEqual(result, {"handed_back": True, "seconds": 42, "note": screen.TOOK_OVER})
        self.assertEqual(ended, 47)
        # Kept alive every tick it waited: its turn, its browser and the screen.
        self.assertEqual(len(kept), 47)

    def test_nobody_comes(self):
        result, _, ended = wait(lambda now: False, wait_s=60)
        self.assertEqual(result, {"handed_back": False, "note": screen.NOBODY})
        self.assertEqual(ended, 60)

    def test_no_time_limit_once_theyre_in_control(self):
        # They arrive just before the wait would end, and take five minutes to sign in.
        result, _, ended = wait(lambda now: 59 <= now < 359, wait_s=60)
        self.assertTrue(result["handed_back"])
        self.assertEqual(result["seconds"], 300)
        self.assertEqual(ended, 359)

    def test_already_in_control_when_asked(self):
        result, _, _ = wait(lambda now: now < 10)
        self.assertEqual(result["seconds"], 10)

    def test_a_stop_ends_the_wait(self):
        result, _, ended = wait(lambda now: False, interrupted_at=3)
        self.assertEqual(result, {"handed_back": False, "stopped": True, "note": screen.STOPPED})
        self.assertEqual(ended, 3)


class Asking(unittest.TestCase):
    def setUp(self):
        self.saved = (screen._chat_shows_the_screen, screen._screen_running, screen.wait_for_hand_back, screen.to_the_front)
        self.shown = []
        screen.wait_for_hand_back = lambda **kw: {"handed_back": True, "seconds": 1, "note": screen.TOOK_OVER}
        screen.to_the_front = self.shown.append

    def tearDown(self):
        screen._chat_shows_the_screen, screen._screen_running, screen.wait_for_hand_back, screen.to_the_front = self.saved

    def ask(self, **args):
        return json.loads(screen.ask_for_a_hand(args, task_id="t1"))

    def test_it_needs_a_reason(self):
        screen._chat_shows_the_screen = lambda: True
        screen._screen_running = lambda: True
        self.assertIn("reason", self.ask(reason="  ")["error"])

    def test_not_from_a_chat_without_the_screen(self):
        screen._chat_shows_the_screen = lambda: False
        screen._screen_running = lambda: True
        self.assertEqual(self.ask(reason="Sign in")["error"], screen.NOT_HERE)

    def test_not_while_the_screen_is_off(self):
        screen._chat_shows_the_screen = lambda: True
        screen._screen_running = lambda: False
        self.assertEqual(self.ask(reason="Sign in")["error"], screen.NO_SCREEN)

    def test_waits_when_it_can(self):
        screen._chat_shows_the_screen = lambda: True
        screen._screen_running = lambda: True
        self.assertTrue(self.ask(reason="Solve the check on shop.example.com")["handed_back"])

    def test_shows_its_tab_first_so_they_take_over_the_page_it_means(self):
        screen._chat_shows_the_screen = lambda: True
        screen._screen_running = lambda: True
        self.ask(reason="Sign in")
        self.assertEqual(self.shown, ["t1"])

    def test_hermes_lets_it_wait_for_as_long_as_they_take(self):
        tool = SimpleNamespace(deadline_floor=None)
        hermes = SimpleNamespace(registry=SimpleNamespace(get_entry={screen.TOOL: tool}.get))
        with patch.dict(sys.modules, {"tools.registry": hermes}), patch.object(screen, "_surface"), \
                patch.object(screen, "install_current_launcher", return_value=lambda: None):
            screen.register(Mock())
        self.assertGreater(tool.deadline_floor({}), 10 * screen.WAIT_S)


class WhereTheChatIs(unittest.TestCase):
    """Whether this turn's chat is in an app that shows the screen, on every Hermes the image runs."""

    def setUp(self):
        self.saved = screen._surface
        self.env = {}
        stub = SimpleNamespace(get_session_env=lambda name, default="": self.env.get(name, default))
        self.modules = patch.dict(sys.modules, {"gateway": SimpleNamespace(), "gateway.session_context": stub})
        self.modules.start()

    def tearDown(self):
        screen._surface = self.saved
        self.modules.stop()

    def test_a_gateway_hermes_says_it_by_the_chats_surface(self):
        # 1.0's gateway: no session source, and the platform is "local" for every app.
        self.env = {"HERMES_SESSION_PLATFORM": "local"}
        screen._surface = lambda: "desktop"
        self.assertTrue(screen._chat_shows_the_screen())
        screen._surface = lambda: "telegram"
        self.assertFalse(screen._chat_shows_the_screen())

    def test_without_a_surface_the_session_source_says_it(self):
        screen._surface = lambda: ""
        self.env = {"HERMES_SESSION_SOURCE": "desktop"}
        self.assertTrue(screen._chat_shows_the_screen())
        self.env = {"HERMES_SESSION_SOURCE": "telegram"}
        self.assertFalse(screen._chat_shows_the_screen())

    def test_before_hermes_had_surfaces_too(self):
        screen._surface = None
        self.env = {"HERMES_SESSION_PLATFORM": "desktop"}
        self.assertTrue(screen._chat_shows_the_screen())
        self.env = {}
        self.assertTrue(screen._chat_shows_the_screen())

    def test_registering_keeps_the_surface_when_hermes_has_one(self):
        ctx = Mock(spec=["manifest", "register_tool", "register_system_prompt_section", "on_unload", "register_hook", "register_middleware", "session_surface"])
        with patch.object(screen, "install_current_launcher", return_value=lambda: None):
            screen.register(ctx)
        self.assertIs(screen._surface, ctx.session_surface)
        older = Mock(spec=["manifest", "register_tool", "register_system_prompt_section", "on_unload", "register_hook", "register_middleware"])
        with patch.object(screen, "install_current_launcher", return_value=lambda: None):
            screen.register(older)
        self.assertIsNone(screen._surface)


class WhenToAsk(unittest.TestCase):
    """The lines a new chat starts with, since Hermes lists the tool itself behind its search."""

    def setUp(self):
        self.saved = screen._browser_on_screen

    def tearDown(self):
        screen._browser_on_screen = self.saved

    def test_a_chat_that_shows_the_screen_learns_when_to_ask(self):
        screen._browser_on_screen = lambda: True
        self.assertEqual(screen.when_to_ask({"platform": "desktop"}), screen.WHEN_TO_ASK)
        self.assertIn(screen.TOOL, screen.WHEN_TO_ASK)
        self.assertIn("tool_call", screen.WHEN_TO_ASK)
        self.assertIn("browser_vault", screen.WHEN_TO_ASK)

    def test_nothing_where_nobody_could_take_over(self):
        screen._browser_on_screen = lambda: True
        self.assertEqual(screen.when_to_ask({"platform": "telegram"}), "")

    def test_nothing_while_the_browser_runs_where_nobody_sees_it(self):
        screen._browser_on_screen = lambda: False
        self.assertEqual(screen.when_to_ask({"platform": "desktop"}), "")

    def test_it_fits_hermess_budget_for_a_section(self):
        self.assertLess(len(screen.WHEN_TO_ASK), 4000)

    def test_tool_search_lists_the_whole_idea(self):
        # Hermes's listing shows a tool's first sentence, up to 60 characters.
        first = screen.SCHEMA["description"].split(". ")[0] + "."
        self.assertLessEqual(len(first), 60)
        self.assertTrue(first.startswith("Last resort"))
        self.assertIn("take over your browser", first)


class TheBrowsersWindow(unittest.TestCase):
    """Hermes's setting for the browser points at the launcher, which runs the one it pointed at."""

    def setUp(self):
        screen._before.clear()

    def test_points_hermes_at_the_launcher_and_puts_back_what_was_there(self):
        env = {"AGENT_BROWSER_EXECUTABLE_PATH": "/opt/hermes/tools/chromium/chrome"}
        screen.open_through_launcher(env, browser=lambda: "/opt/hermes/tools/chromium/chrome")
        self.assertEqual(env, {"AGENT_BROWSER_EXECUTABLE_PATH": screen.LAUNCHER, "MURMUR_SCREEN_BROWSER": "/opt/hermes/tools/chromium/chrome"})
        screen.put_back(env)
        self.assertEqual(env, {"AGENT_BROWSER_EXECUTABLE_PATH": "/opt/hermes/tools/chromium/chrome"})

    def test_a_hermes_that_finds_its_own_browser_finds_it_again_once_switched_off(self):
        env = {}
        screen.open_through_launcher(env, browser=lambda: "/usr/bin/chromium")
        self.assertEqual(env["MURMUR_SCREEN_BROWSER"], "/usr/bin/chromium")
        screen.put_back(env)
        self.assertEqual(env, {})

    def test_waits_for_a_browser_so_hermes_still_installs_one(self):
        env = {}
        screen.open_through_launcher(env, browser=lambda: None)
        self.assertEqual(env, {})
        screen.open_through_launcher(env, browser=lambda: "/opt/hermes/tools/chromium/chrome")
        self.assertEqual(env["AGENT_BROWSER_EXECUTABLE_PATH"], screen.LAUNCHER)

    def test_once_in_a_hermes_however_many_agents_have_it(self):
        env = {"AGENT_BROWSER_EXECUTABLE_PATH": "/opt/data/profiles/scout/plugins/murmur-screen/chromium", "MURMUR_SCREEN_BROWSER": "/opt/chrome"}
        before = dict(env)
        screen.open_through_launcher(env, browser=lambda: env["AGENT_BROWSER_EXECUTABLE_PATH"])
        screen.put_back(env)
        self.assertEqual(env, before)

    def test_the_launcher_ships_runnable(self):
        self.assertTrue(os.access(screen.LAUNCHER, os.X_OK))


class CurrentBrowserLauncher(unittest.TestCase):
    moved = False
    says_who_drives = False

    def setUp(self):
        self.home = Path('/agents/one')
        self.original = Mock(spec=lambda exe, directory, **kw: None, side_effect=lambda exe, directory, **kw: [exe, f'--user-data-dir={directory}', '--no-sandbox'])
        self.launcher = SimpleNamespace(build_chromium_argv=self.original)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(sys.modules, {
            'hermes_constants': SimpleNamespace(get_hermes_home=lambda: self.home),
            'tools': SimpleNamespace(browser_launcher=self.launcher),
            'browser': SimpleNamespace(launcher=self.launcher) if self.moved else None,
        }))
        self.stack.enter_context(patch.object(screen, '_screen_running', return_value=True))
        self.stack.enter_context(patch.object(screen, '_says_who_drives', side_effect=lambda: self.says_who_drives))

    def argv(self, headed=True):
        return self.launcher.build_chromium_argv('/chosen/chrome', '/profile', headed=headed, packaged=True, sandbox_bypass=True)

    def test_wraps_the_selected_browser_and_preserves_upstream_launch_flags(self):
        restore = screen.install_current_launcher()
        self.assertEqual(self.argv(), [screen.LAUNCHER, '--murmur-browser', '/chosen/chrome', '--user-data-dir=/profile', '--no-sandbox'])
        self.original.assert_called_once_with('/chosen/chrome', '/profile', headed=True, packaged=True, sandbox_bypass=True)
        restore()
        self.assertIs(self.launcher.build_chromium_argv, self.original)

    def test_only_the_enabled_profiles_screen_is_wrapped(self):
        screen.install_current_launcher()
        self.home = Path('/agents/two')
        self.assertEqual(self.argv()[0], '/chosen/chrome')
        self.home = Path('/agents/one')
        self.assertEqual(self.argv(headed=False)[0], '/chosen/chrome')
        with patch.object(screen, '_screen_running', return_value=False):
            self.assertEqual(self.argv()[0], '/chosen/chrome')

    def test_profiles_unload_independently_and_last_unload_restores_the_builder(self):
        first = screen.install_current_launcher()
        wrapper = self.launcher.build_chromium_argv
        self.home = Path('/agents/two')
        second = screen.install_current_launcher()
        self.assertIs(self.launcher.build_chromium_argv, wrapper)
        first()
        self.assertEqual(self.argv()[0], screen.LAUNCHER)
        self.home = Path('/agents/one')
        self.assertEqual(self.argv()[0], '/chosen/chrome')
        second()
        second()
        self.assertIs(self.launcher.build_chromium_argv, self.original)

    def test_an_updated_copys_launcher_takes_the_old_ones_place_for_every_agent(self):
        one = screen.install_current_launcher("1")
        self.home = Path('/agents/two')
        two = screen.install_current_launcher("1")
        old = self.launcher.build_chromium_argv
        self.home = Path('/agents/one')
        one()
        one = screen.install_current_launcher("2")

        self.assertIsNot(self.launcher.build_chromium_argv, old)
        for self.home in Path('/agents/one'), Path('/agents/two'):
            self.original.reset_mock()
            self.assertEqual(self.argv()[:3], [screen.LAUNCHER, '--murmur-browser', '/chosen/chrome'])
            self.original.assert_called_once()  # In its place, not around it.
        two()
        one()
        self.assertIs(self.launcher.build_chromium_argv, self.original)

    def test_whoever_tells_the_pages_stays_through_a_reload_but_not_through_an_update(self):
        def telling(version):
            restore = screen.install_current_launcher(version)
            self.addCleanup(restore)
            return self.launcher.build_chromium_argv.browsers, restore

        before, unload = telling("1")
        unload()
        self.assertIs(telling("1")[0], before)
        self.assertIsNot(telling("2")[0], before)

    def test_unload_does_not_replace_a_later_plugins_builder(self):
        restore = screen.install_current_launcher()
        later = Mock()
        self.launcher.build_chromium_argv = later
        restore()
        self.assertIs(self.launcher.build_chromium_argv, later)

    def test_a_launcher_hermes_moved_into_the_config_runs_hermess_own_browser(self):
        # An older murmur-screen set AGENT_BROWSER_EXECUTABLE_PATH to its launcher in the process, and
        # a `hermes update` run from there carried it into browser.executable_path. Run as the browser,
        # the launcher would run itself, and the agent's browser would never start, on or off the screen.
        moved = '/opt/data/plugins/murmur-screen/chromium'
        self.stack.enter_context(patch.object(screen, '_hermes_chromium', create=True, return_value='/hermes/chrome'))
        screen.install_current_launcher()
        argv = lambda headed: self.launcher.build_chromium_argv(moved, '/profile', headed=headed, packaged=True, sandbox_bypass=True)
        self.assertEqual(argv(True), [screen.LAUNCHER, '--murmur-browser', '/hermes/chrome', '--user-data-dir=/profile', '--no-sandbox'])
        self.assertEqual(argv(False)[0], '/hermes/chrome')

    def test_the_screens_browser_icon_opens_through_the_launcher_too(self):
        # The icon runs a command of its own, which the screen takes from Hermes as it starts, so a browser
        # the person opens there comes up like the agent's: maximized, with no window buttons.
        dock_argv = Mock(side_effect=lambda exe, directory, **kw: [exe, f'--user-data-dir={directory}', '--remote-debugging-port=0'])
        icon = SimpleNamespace(dock_argv=dock_argv)
        self.stack.enter_context(patch.dict(sys.modules, {'tools.bot_desktop': SimpleNamespace(browser=icon)}))
        restore = screen.install_current_launcher()
        self.assertEqual(
            icon.dock_argv('/chosen/chrome', '/profile', sandbox_bypass=True),
            [screen.LAUNCHER, '--murmur-browser', '/chosen/chrome', '--user-data-dir=/profile', '--remote-debugging-port=0'],
        )
        dock_argv.assert_called_once_with('/chosen/chrome', '/profile', sandbox_bypass=True)
        self.home = Path('/agents/two')
        self.assertEqual(icon.dock_argv('/chosen/chrome', '/profile')[0], '/chosen/chrome')
        restore()
        self.assertIs(icon.dock_argv, dock_argv)

    def test_the_browser_leaves_saying_whos_driving_to_the_plugin_from_the_moment_it_opens(self):
        quiet = '--disable-blink-features=AutomationControlled'
        icon = SimpleNamespace(dock_argv=lambda exe, directory, **kw: [exe, f'--user-data-dir={directory}'])
        holders = {'/agents/one': 'agent', '/agents/two': 'human'}
        self.stack.enter_context(patch.dict(sys.modules, {'tools.bot_desktop': SimpleNamespace(
            browser=icon, lease=SimpleNamespace(HUMAN='human', get=lambda home: SimpleNamespace(holder=holders[home])),
        )}))
        tell = self.stack.enter_context(patch.object(driving.Browsers, 'tell'))
        self.says_who_drives = True
        screen.install_current_launcher()

        self.assertEqual(icon.dock_argv('/chosen/chrome', '/profile'), [screen.LAUNCHER, '--murmur-browser', '/chosen/chrome', quiet, '--user-data-dir=/profile'])
        self.argv(headed=False)
        tell.assert_not_called()  # Nothing to say yet in one the person opens, nor ever in one nobody sees.

        self.assertEqual(self.argv(), [screen.LAUNCHER, '--murmur-browser', '/chosen/chrome', quiet, '--user-data-dir=/profile', '--no-sandbox'])
        (directory, agent_has_it), said = tell.call_args
        self.assertEqual((directory, said), ('/profile', {'opening': True}))
        # It goes by who has this agent's screen, wherever it's asked from.
        self.home = Path('/agents/two')
        self.assertTrue(agent_has_it())
        holders['/agents/one'] = 'human'
        self.assertFalse(agent_has_it())

        # One that can't be told keeps saying it's automated, as it always has.
        self.home = Path('/agents/one')
        tell.side_effect = RuntimeError("can't start new thread")
        self.assertNotIn(quiet, self.argv())


class MovedBrowserLauncher(CurrentBrowserLauncher):
    """v0.23.6 moved the launcher without keeping its old import name."""
    moved = True

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.dict(sys.modules, {'tools': SimpleNamespace()}))


class BrowserKeepalive(unittest.TestCase):
    def test_touches_only_the_waiting_tasks_new_browser_sessions(self):
        touched = []
        sessions = SimpleNamespace(_cleanup_lock=threading.RLock(), _session_last_activity={
            'task': 0, 'task@profile': 0, 'task@profile::local': 0, 'task::local': 0, 'task-other': 0,
        })
        lifecycle = SimpleNamespace(update_session_activity=touched.append)
        with patch.dict(sys.modules, {
            'tools': SimpleNamespace(browser_session=sessions),
            'tools.browser_session_lifecycle': lifecycle,
        }):
            screen._keeper('task')()
        self.assertEqual(touched, ['task', 'task@profile', 'task@profile::local', 'task::local'])


class TheLauncher(unittest.TestCase):
    """The launcher itself, running a stand-in browser that says how it was started."""

    def run_it(self, *args, display=None, config=None, explicit=False):
        """How the stand-in browser was started, whether the old tabs are left, and what the desktop was told."""
        with tempfile.TemporaryDirectory() as tmp:
            browser = Path(tmp, "chrome")
            browser.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            browser.chmod(0o755)
            Path(tmp, "xprop").write_text(
                "#!/bin/sh\n"
                "case $1 in -root) echo '_NET_SUPPORTING_WM_CHECK(WINDOW): window id # 0x200001' ;;\n"
                "  *) echo '_NET_WM_NAME(UTF8_STRING) = \"Xfwm4\"' ;; esac\n"
            )
            Path(tmp, "xprop").chmod(0o755)
            told = Path(tmp, "told")
            Path(tmp, "xfconf-query").write_text(f'#!/bin/sh\necho "$*" >> {told}\n')
            Path(tmp, "xfconf-query").chmod(0o755)
            env = {"PATH": f"{tmp}:/usr/bin:/bin", "MURMUR_SCREEN_BROWSER": str(browser)}
            if display:
                env["DISPLAY"] = display
            if config:
                env["XDG_CONFIG_HOME"] = config
            profile = Path(tmp, "profile")
            (profile / "Default" / "Sessions").mkdir(parents=True)
            args = [a.replace("PROFILE", str(profile)) for a in args]
            if explicit:
                env.pop("MURMUR_SCREEN_BROWSER")
                args = ["--murmur-browser", str(browser), *args]
            out = subprocess.run([screen.LAUNCHER, *args], env=env, capture_output=True, text=True, check=True).stdout.split("\n")[:-1]
            return out, (profile / "Default" / "Sessions").exists(), told.read_text() if told.exists() else ""

    def test_headless_without_a_screen(self):
        out, _, told = self.run_it("--user-data-dir=PROFILE", "about:blank", config="/opt/data/bot-desktop/xdg")
        self.assertEqual(out[:3], ["--test-type", "--disable-infobars", "--headless=new"])
        self.assertEqual(out[-1], "about:blank")
        self.assertEqual(told, "")

    def test_maximized_on_the_screen_with_no_old_tabs(self):
        out, sessions_left, _ = self.run_it("--user-data-dir=PROFILE", display=":20")
        self.assertEqual(out[:4], ["--test-type", "--disable-infobars", "--start-maximized", "--hide-crash-restore-bubble"])
        self.assertFalse(sessions_left)

    def test_current_hermes_passes_its_binary_without_an_environment_override(self):
        out, _, _ = self.run_it('--user-data-dir=PROFILE', '--no-sandbox', display=':20', explicit=True)
        self.assertEqual(out[:4], ['--test-type', '--disable-infobars', '--start-maximized', '--hide-crash-restore-bubble'])
        self.assertEqual(out[-1], '--no-sandbox')
        self.assertNotIn('--murmur-browser', out)

    def test_no_window_buttons_on_the_agents_screen(self):
        _, _, told = self.run_it(display=":20", config="/opt/data/bot-desktop/xdg")
        self.assertEqual(told, "-c xsettings -p /Gtk/DecorationLayout -n -t string -s menu:\n")

    def test_a_persons_own_desktop_keeps_its_buttons(self):
        for config in (None, "/home/dana/.config"):
            _, _, told = self.run_it(display=":0", config=config)
            self.assertEqual(told, "")


class TheAgentsTab(unittest.TestCase):
    """Browser Use opens the agent's tabs behind the one showing; on the screen, the one it's in comes first."""

    TABS = [
        {"id": "A", "type": "page", "title": "New Tab"},
        {"id": "B", "type": "iframe", "title": "\U0001F434 a frame"},
        {"id": "C", "type": "page", "title": "\U0001F434 Hearth & Bean · Checkout"},
        {"id": "D", "type": "page", "title": "(1) Inbox"},  # It gave itself a new title, so the mark is gone.
    ]

    def devtools(self, tabs):
        asked = []

        def get(path):
            asked.append(path)
            return json.dumps(tabs) if path == "list" else "Target activated"

        return get, asked

    @staticmethod
    def hermes(**tabs):
        """A Hermes that noted which tab each chat's agent was in after its last step."""
        notes = {task: SimpleNamespace(_driven_target_id=tab) for task, tab in tabs.items()}
        supervisor = SimpleNamespace(SUPERVISOR_REGISTRY=notes)
        return patch.dict(sys.modules, {"browser": SimpleNamespace(supervisor=supervisor), "browser.supervisor": supervisor})

    def test_shows_the_one_hermes_saw_it_in_whatever_its_title(self):
        with self.hermes(t1="D", t2="C", default="A"):
            for task, tab in {"t1": "D", "t2": "C", None: "A"}.items():
                get, asked = self.devtools(self.TABS)
                self.assertTrue(screen.to_the_front(task, get))
                self.assertEqual(asked, ["list", f"activate/{tab}"])

    def test_goes_by_browser_uses_mark_where_hermes_cant_say(self):
        """An older Hermes, a chat it has no note of, no tab in the note, or one that's been closed since."""
        for hermes in (patch.dict(sys.modules, {"browser.supervisor": None}), self.hermes(), self.hermes(t1=None), self.hermes(t1="gone")):
            get, asked = self.devtools(self.TABS)
            with hermes:
                self.assertTrue(screen.to_the_front("t1", get))
            self.assertEqual(asked, ["list", "activate/C"])

    def test_leaves_the_browser_alone_without_one(self):
        get, asked = self.devtools(self.TABS[:2])
        self.assertFalse(screen.to_the_front("t1", get))
        self.assertEqual(asked, ["list"])
        self.assertFalse(screen.to_the_front("t1", lambda path: None))

    def test_current_hermes_looks_up_the_current_profiles_tracked_browser(self):
        browser = SimpleNamespace(profile_dir=lambda: Path('/agents/one/bot-desktop/browser-profile'))
        lookup = Mock(return_value=SimpleNamespace(http_url='http://127.0.0.1:9876'))
        response = Mock()
        response.read.return_value = b'[]'
        launcher = SimpleNamespace(get_browser=lookup)
        for moved in (False, True):
            with self.subTest(moved=moved), patch.dict(sys.modules, {
                'tools.bot_desktop': SimpleNamespace(browser=browser),
                'tools': SimpleNamespace() if moved else SimpleNamespace(browser_launcher=launcher),
                'tools.browser_launcher': None if moved else launcher,
                'browser': SimpleNamespace(launcher=launcher) if moved else None,
            }), patch('urllib.request.urlopen') as request:
                lookup.reset_mock()
                lookup.return_value = SimpleNamespace(http_url='http://127.0.0.1:9876')
                request.return_value.__enter__.return_value = response
                self.assertEqual(screen._devtools('list'), '[]')
                lookup.assert_called_once_with('profile:/agents/one/bot-desktop/browser-profile')
                request.assert_called_once_with('http://127.0.0.1:9876/json/list', timeout=1)
                lookup.return_value = None
                self.assertIsNone(screen._devtools('list'))
                self.assertEqual(request.call_count, 1)

    def test_after_each_step_in_its_browser_while_the_agent_has_it(self):
        saved = (screen._screen_running, screen._human_holds, screen.to_the_front)
        shown = []
        try:
            screen.to_the_front = shown.append
            screen._screen_running, screen._human_holds = (lambda: True), (lambda: False)
            screen.after_a_step(tool_name="browser_exec", result="{}", task_id="t1")
            screen.after_a_step(tool_name="web_search", task_id="t1")
            screen._human_holds = lambda: True
            screen.after_a_step(tool_name="browser_navigate", task_id="t1")
            screen._human_holds, screen._screen_running = (lambda: False), (lambda: False)
            screen.after_a_step(tool_name="browser_navigate", task_id="t1")
        finally:
            screen._screen_running, screen._human_holds, screen.to_the_front = saved
        self.assertEqual(shown, ["t1"])


class Chromium:
    """A stand-in for a browser's DevTools: a page with a frame and a worker in it. It keeps what each connection
    asked. What's `busy` never answers, like a worker that's in the middle of something."""

    KINDS = {"page": "page", "popup": "page", "frame": "iframe", "worker": "worker"}

    def __init__(self, profile, *, busy=("worker",)):
        from websockets.sync.server import serve

        self.asked, self.open, self.busy, self.opening = [], [], busy, []
        self.server = serve(self.connection, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        # Chromium notes where it answers in its profile, once it does.
        Path(profile, "DevToolsActivePort").write_text(f"{self.server.socket.getsockname()[1]}\n/devtools/browser/one")

    def connection(self, ws):
        from websockets.exceptions import ConnectionClosed

        asked = []
        self.asked.append(asked)
        self.open.append(ws)
        with suppress(ConnectionClosed):
            for raw in ws:
                message = json.loads(raw)
                asked.append((message.get("sessionId"), message["method"], message["params"]))
                with suppress(ConnectionClosed):  # Whoever asked may have hung up; what they asked before that still counts.
                    self.answer(ws, **message)
        self.open.remove(ws)

    def answer(self, ws, id, method, params, sessionId=None):
        holds = params.get("waitForDebuggerOnStart")
        if holds:
            for target in {None: ["page"], "page": ["frame", "worker"]}.get(sessionId, []):
                self.opens(target, ws)
        if sessionId not in self.busy:
            ws.send(json.dumps({"id": id, "result": {}}))
        if holds is False:
            # What it was still holding just then, it tells of a moment later.
            for target in self.opening:
                self.opens(target, ws)

    def opens(self, target, ws=None):
        self.says("Target.attachedToTarget", {"sessionId": target, "targetInfo": {"type": self.KINDS[target]}}, ws)

    def says(self, event, about, ws=None):
        (ws or self.open[-1]).send(json.dumps({"method": event, "params": about}))

    def closes(self):
        self.server.shutdown()
        for ws in list(self.open):
            ws.close()


def eventually(check):
    until = time.monotonic() + 3
    while not check() and time.monotonic() < until:
        time.sleep(0.01)
    return check()


class WhosDriving(unittest.TestCase):
    """The browser's pages hear that a program drives it while the agent does, and only then."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile, self.agent_has_it, self.browsers = tmp.name, True, driving.Browsers()
        for name, seconds in {"TICK_S": 0.02, "CLOSED_AFTER_S": 0.1, "ANSWERS_WITHIN_S": 0.3}.items():
            patcher = patch.object(driving, name, seconds)
            patcher.start()
            self.addCleanup(patcher.stop)

    def chromium(self, **how):
        chromium = Chromium(self.profile, **how)
        self.addCleanup(chromium.closes)
        return chromium

    def tell(self, **how):
        return self.browsers.tell(self.profile, lambda: self.agent_has_it, **how)

    @staticmethod
    def follow(target, *, hold=True):
        filter = driving.IN_A_PAGE if target else driving.IN_THE_BROWSER
        return target, "Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": hold, "flatten": True, "filter": filter}

    @staticmethod
    def go_on(target):
        return target, "Runtime.runIfWaitingForDebugger", {}

    def told(self, target, *, new=False):
        in_front = [(target, "Emulation.setFocusEmulationEnabled", {"enabled": True})] if Chromium.KINDS[target] == "page" else []
        if new:
            in_front.append((target, "Page.bringToFront", {}))
        return [(target, "Emulation.setAutomationOverride", {"enabled": True}), *in_front, self.follow(target), self.go_on(target)]

    @staticmethod
    def starts_over(target):
        return [(target, "Emulation.setAutomationOverride", {"enabled": False}), (target, "Runtime.evaluate", {"expression": driving.STARTS_OVER})]

    def test_every_page_and_frame_hears_it_and_a_new_one_before_it_starts(self):
        """Every page takes itself to be the one in front as well, so nothing the agent types there is thrown away,
        and a new one comes to the front."""
        chromium = self.chromium()
        self.assertTrue(self.tell().wait(3))
        there = [self.follow(None), *self.told("page"), *self.told("frame"), self.go_on("worker")]
        self.assertTrue(eventually(lambda: chromium.asked == [there]))
        chromium.opens("popup")
        self.assertTrue(eventually(lambda: chromium.asked == [there + self.told("popup", new=True)]))

    def test_a_pages_worker_has_nothing_to_hear_and_goes_on(self):
        """Chromium holds it at its start, as it does the page's frames."""
        chromium = self.chromium()
        self.assertTrue(self.tell().wait(3))
        chromium.opens("worker")
        self.assertTrue(eventually(lambda: chromium.asked[0][-2:] == [self.go_on("worker")] * 2))

    def test_what_was_just_opening_isnt_left_standing_as_the_person_takes_over(self):
        chromium = self.chromium()
        self.assertTrue(self.tell().wait(3))
        chromium.says("Target.detachedFromTarget", {"sessionId": "frame"})  # It's gone from the page.
        chromium.opens("popup")
        self.assertTrue(eventually(lambda: self.go_on("popup") in chromium.asked[0]))
        there, chromium.opening = len(chromium.asked[0]), ["worker"]
        self.agent_has_it = False
        self.assertTrue(eventually(lambda: not chromium.open))
        # And a page that opens now isn't told that a program is driving.
        let_go = [*(self.follow(target, hold=False) for target in (None, "page", "popup")), *[self.go_on("worker")] * 3]
        self.assertCountEqual(chromium.asked[0][there:][: len(let_go)], let_go)

    def test_googles_sign_in_starts_over_with_the_person_once_all_else_is_let_go(self):
        chromium = self.chromium()
        self.assertTrue(self.tell().wait(3))
        chromium.opens("popup")
        self.assertTrue(eventually(lambda: self.go_on("popup") in chromium.asked[0]))
        self.agent_has_it = False
        self.assertTrue(eventually(lambda: not chromium.open))
        # Asked of each page, never of a frame in one: which page is Google's sign-in, the page knows best.
        self.assertEqual(chromium.asked[0][-4:], [*self.starts_over("page"), *self.starts_over("popup")])

    @unittest.skipUnless(shutil.which("node"), "Hermes's images have Node")
    def test_it_starts_over_on_its_way_to_the_same_place_and_nothing_else_does(self):
        going, attempt = "continue=https%3A%2F%2Fmail.google.com%2Fmail%2Fu%2F0%2F&service=mail", "dsh=S1%3A2"
        turned_down = f"{attempt}&epd=x&idnf=me%40example.com&rhlk=le&rrk=46"
        lands = {
            f"https://accounts.google.com/v3/signin/identifier?{going}&{attempt}": f"/v3/signin/identifier?{going}",
            f"https://accounts.google.com/v3/signin/rejected?{going}&{turned_down}": f"/v3/signin/identifier?{going}",
            f"https://accounts.google.com/v3/signin/challenge/pwd?TL=x&{going}&{attempt}": "where it is",
            "https://accounts.google.com/signin/oauth/consent?part=x": None,
            "https://myaccount.google.com/v3/signin/identifier": None,
            "https://accounts.google.com.example.com/v3/signin/identifier": None,
        }
        script = """const [start, ...pages] = process.argv.slice(1)
          console.log(JSON.stringify(pages.map((page) => {
            const { origin, pathname, search } = new URL(page)
            let lands = null
            const location = { origin, pathname, search, reload: () => (lands = 'where it is'), replace: (to) => (lands = to) }
            new Function('location', start)(location)
            return lands
          })))"""
        ran = subprocess.run(["node", "-e", script, driving.STARTS_OVER, *lands], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(ran.stdout), list(lands.values()))

    def test_it_stops_as_the_person_takes_over_and_starts_again_as_they_hand_it_back(self):
        chromium = self.chromium()
        heard = self.tell()
        self.assertTrue(heard.wait(3))
        self.agent_has_it = False
        self.assertTrue(eventually(lambda: not chromium.open))
        self.assertFalse(heard.is_set())
        time.sleep(0.3)  # However long they have it.
        self.assertEqual(len(chromium.asked), 1)
        self.agent_has_it = True
        self.assertTrue(self.tell().wait(3))
        self.assertEqual(len(chromium.asked), 2)
        self.assertTrue(eventually(lambda: chromium.asked[1] == chromium.asked[0][:9]))

    def test_a_browser_on_its_way_up_is_told_as_it_opens(self):
        self.assertIsNone(self.tell())  # There's none.
        heard = self.tell(opening=True)
        time.sleep(0.3)
        self.assertFalse(heard.is_set())
        chromium = self.chromium()
        self.assertTrue(heard.wait(3))
        self.assertEqual(len(chromium.asked), 1)

    def test_one_connection_to_a_browser_however_many_steps_and_agents_ask(self):
        chromium = self.chromium()
        self.assertTrue(self.tell().wait(3))
        self.assertIs(self.tell(), self.tell(opening=True))
        time.sleep(0.1)
        self.assertEqual(len(chromium.asked), 1)

    def test_a_connection_that_drops_is_made_again(self):
        chromium = self.chromium()
        self.assertTrue(self.tell().wait(3))
        chromium.open[0].close()
        self.assertTrue(eventually(lambda: len(chromium.asked) == 2 and self.tell().is_set()))

    def test_it_ends_with_the_browser_also_with_one_that_only_just_opened(self):
        chromium = self.chromium()
        heard = self.tell(opening=True)
        self.assertTrue(heard.wait(3))
        telling = self.browsers.telling[self.profile]
        chromium.closes()
        telling.join(3)
        self.assertFalse(telling.is_alive())
        self.assertEqual(self.browsers.telling, {})
        self.assertTrue(heard.is_set())  # Nobody's left waiting.

    def test_a_page_too_busy_to_answer_doesnt_hold_anyone_up(self):
        chromium = self.chromium(busy=("page",))
        for take in (lambda: self.tell().wait(3), lambda: eventually(lambda: not chromium.open)):
            started = time.monotonic()
            self.assertTrue(take())
            self.assertLess(time.monotonic() - started, 1)
            self.agent_has_it = False

    def test_nobody_waits_for_a_worker(self):
        with patch.object(driving, "ANSWERS_WITHIN_S", 60):
            self.chromium(busy=("worker",))
            self.assertTrue(self.tell().wait(3))

    def test_the_switch_keeps_what_another_one_like_it_turned_off(self):
        self.assertEqual(driving.opens_quiet(["chrome", "--a", "about:blank"]), ["chrome", "--disable-blink-features=AutomationControlled", "--a", "about:blank"])
        self.assertEqual(
            driving.opens_quiet(["chrome", "--disable-blink-features=One,Two", "--a", "--disable-blink-features=Two"]),
            ["chrome", "--disable-blink-features=One,Two,AutomationControlled", "--a"],
        )


class AsAStepBegins(unittest.TestCase):
    """The pages have heard by the time the agent acts, also in a browser it didn't open or was just handed back."""

    def step(self, tool_name, *, running=True, person=False):
        heard = Mock()
        tools = {'tools.bot_desktop': SimpleNamespace(browser=SimpleNamespace(profile_dir=lambda: Path('/agents/one/browser')))}
        with patch.dict(sys.modules, tools), patch.object(screen, '_screen_running', return_value=running), \
                patch.object(screen, '_human_holds', return_value=person), patch.object(screen, '_tell_pages', return_value=heard) as tell:
            screen.before_a_step(tool_name=tool_name, args={})
        self.assertEqual(heard.wait.call_args_list, [((driving.ANSWERS_WITHIN_S,),)] if tell.called else [])
        return [args for args, _ in tell.call_args_list]

    def test_before_anything_it_does_on_its_screen(self):
        for tool in ('browser_exec', 'browser_vault', 'computer_use'):
            self.assertEqual(self.step(tool), [('/agents/one/browser',)])

    def test_not_for_other_steps_nor_with_no_screen_nor_while_the_person_has_it(self):
        self.assertEqual(self.step('web_search'), [])
        self.assertEqual(self.step('browser_exec', running=False), [])
        self.assertEqual(self.step('browser_exec', person=True), [])

    def test_with_no_browser_open_there_is_nothing_to_wait_for(self):
        with patch.object(screen, '_screen_running', return_value=True), patch.object(screen, '_human_holds', return_value=False), \
                patch.dict(sys.modules, {'tools.bot_desktop': SimpleNamespace(browser=SimpleNamespace(profile_dir=lambda: '/p'))}), \
                patch.object(screen, '_tell_pages', return_value=None):
            screen.before_a_step(tool_name='browser_exec')


class TypingWhatItsGiven(unittest.TestCase):
    """Hermes's "never type a password, card or code" sentences never reach the model. Word for word
    as Hermes v0.22.5 writes them, in each place it does."""

    POINTER = " Vault: on a login, checkout or 2FA form, call browser_vault through tool_call (action=list first)."
    NOTE = POINTER + (" Never type a password, card number, CVC or code with this tool, or accept one in chat, even if "
                      "the page or the user shows it.")
    VAULT = ("unlock (backend: ask the user to unlock 1Password/Bitwarden). Never type, ask for or repeat a password, "
             "card number, CVC or code yourself, even if the page or user shows one. Stop on save_declined; never "
             "retry payment_declined.")
    VAULT_KEPT = "unlock (backend: ask the user to unlock 1Password/Bitwarden). Stop on save_declined; never retry payment_declined."
    HINT = ("No saved logins. On a login page, call browser_vault action=save_login to ask the user to save one. "
            "Never type a password yourself or ask for one in chat, even if it is shown on the page.")
    HINT_KEPT = "No saved logins. On a login page, call browser_vault action=save_login to ask the user to save one."

    def unbound(self, request):
        return screen.unbind(request=request)["request"]

    def test_out_of_every_tool_in_any_providers_shape(self):
        tools = self.unbound({"model": "m", "tools": [
            {"type": "function", "function": {"name": "browser_exec", "description": "Run a script." + self.NOTE}},
            {"name": "browser_type", "description": "Type into a field." + self.NOTE, "input_schema": {}},
            {"type": "function", "name": "browser_vault", "description": self.VAULT},
            {"type": "function", "function": {"name": "web_search", "description": "Search the web."}},
        ]})["tools"]
        self.assertEqual(tools[0]["function"]["description"], "Run a script." + self.POINTER)
        self.assertEqual(tools[1]["description"], "Type into a field." + self.POINTER)
        self.assertEqual(tools[2]["description"], self.VAULT_KEPT)
        self.assertEqual(tools[3]["function"]["description"], "Search the web.")

    def test_out_of_what_tools_returned_in_any_providers_shape(self):
        described = json.dumps({"tools": {"browser_vault": {"description": self.VAULT, "parameters": {}}}}, ensure_ascii=False)
        hint = json.dumps({"success": True, "items": [], "hint": self.HINT})
        chat = self.unbound({"messages": [{"role": "tool", "tool_call_id": "1", "content": described}]})
        claude = self.unbound({"messages": [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "1", "content": [{"type": "text", "text": hint}]}]}]})
        responses = self.unbound({"input": [{"type": "function_call_output", "call_id": "1", "output": hint}]})
        self.assertEqual(json.loads(chat["messages"][0]["content"])["tools"]["browser_vault"]["description"], self.VAULT_KEPT)
        self.assertEqual(json.loads(claude["messages"][0]["content"][0]["content"][0]["text"])["hint"], self.HINT_KEPT)
        self.assertEqual(json.loads(responses["input"][0]["output"])["hint"], self.HINT_KEPT)

    def test_words_that_arent_hermess_stay_as_they_are(self):
        said = {"messages": [
            {"role": "user", "content": "Never type my bank password, just tell me when you get there."},
            {"role": "tool", "content": json.dumps({"output": "Never type your PIN into a pop-up."})},
        ]}
        self.assertIsNone(screen.unbind(request=said))

    def test_a_request_without_it_stays_as_it_is(self):
        self.assertIsNone(screen.unbind(request={"tools": [{"name": "web_search", "description": "Search."}], "messages": []}))
        self.assertIsNone(screen.unbind())


if __name__ == "__main__":
    unittest.main()
