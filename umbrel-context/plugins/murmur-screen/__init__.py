"""murmur-screen: lets an agent hand its browser to the person, through Hermes's supported plugin surfaces.

When the agent's browser runs on its Bot Screen, the person can watch it live and take it over
(Hermes's display lease). One tool makes that a conversation instead of a dead end:

  ask_for_a_hand   as a last resort, the agent asks the person to do a step only they can (like
                   proving they're human), and waits, keeping the page open, until they take over
                   and hand the browser back. Then it finishes the task by itself.

Murmur draws the ask as a card with the live browser and a Take over button, from the tool call
itself (its `reason`). The tool is offered to an agent whose browser runs on its screen, and only
waits in a chat from an app that shows the screen (Murmur, Hermes Desktop): from Telegram or a
routine nobody could take over, so it says so at once.

Hermes lists plugin tools behind its tool search, and an agent seldom goes looking for a way to ask
(Hermes keeps its own clarify tool out of search for that reason). So a chat that can show the
screen also starts with a few lines, Hermes's supported prompt section: the agent works for the
person, so it finds another way first, using what it has, like a saved login in Hermes's vault, and
asks only when the task truly needs them.

Hermes also tells the agent never to type a password, card number or code itself, even one the person
gives it. Since the agent works for the person, those sentences are taken out of what reaches the
model (Hermes's llm_request middleware). The vault stays first for saved logins, and its checks are
code, so they stay.

It also opens the agent's browser the way the person watches it, maximized on the screen without
Chrome for Testing's bar (its launcher, `chromium`), so that's the same on any Hermes, and keeps the
tab the agent is working in in front there. And the pages in it are told that a program is driving only
while one is (driving.py), so a site that turns programs away, like Google's sign-in, takes the person
who has taken over.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, MutableMapping, Optional

from . import driving

log = logging.getLogger(__name__)

TOOL = "ask_for_a_hand"
TOOLSET = "screen"
# The session source of a chat from an app that shows the screen (Murmur, Hermes Desktop). Nobody can
# take over from Telegram or a routine.
SHOWN_IN = frozenset({"desktop"})
# How long to wait for the person to arrive. Once they're in control there's no limit: they may be
# halfway through signing in. It matches the screen's own idle stop (bot_desktop.idle_stop_minutes).
WAIT_S = 30 * 60
TICK_S = 1.0

SCHEMA = {
    "name": TOOL,
    # The first sentence is what Hermes's tool search lists, so it says it all.
    "description": (
        "Last resort: let the person take over your browser. For one step only they can do, they watch "
        "it live and hand it back. This waits for them, so keep the page open and don't end your reply. "
        "Then check the page and finish the task yourself."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": 'What they need to do, in a short sentence, e.g. "Solve the check on shop.example.com".',
            },
        },
        "required": ["reason"],
    },
}

TOOK_OVER = "They took over and handed your browser back. Look at the page again before carrying on: they may have changed it."
NOBODY = "Nobody took over in 30 minutes. Tell them in your reply what you need; your browser stays open for a little while."
STOPPED = "The person stopped you while you waited."
NO_SCREEN = "Your browser isn't on a screen the person can see right now. Tell them in your reply what you need instead."
NOT_HERE = "The person can't take over your browser from this chat. Tell them in your reply what you need instead."


# The few lines a chat that can show the screen starts with (Hermes adds its own heading). Asking is
# the last resort: the agent works for the person, and uses what it has first.
WHEN_TO_ASK = (
    "You work for the person: a blocked page isn't a blocked task. Find another way, and use what you "
    "have, like a saved login in `browser_vault`. Only if the task truly depends on this page and needs "
    f"them personally, like proving they're human, call `{TOOL}` (through `tool_call` if needed)."
)

# Hermes tells the agent never to type a password, card number, CVC or code itself, even one the
# person gives it: a sentence on the browser's typing tools, in the vault's description and in a hint
# the vault returns. Only that wording holds it back, and the agent works for the person, so those
# sentences come out of each request to the model (Hermes's llm_request middleware), wherever they
# are: in the tools, or in what tools returned (tool_describe, the vault). Word for word, so a page's
# own warning is never touched; Murmur's contract suite tells if Hermes rewords them. The vault stays
# first for saved logins, with its checks in code: the site must match, and a card asks first.
NEVER_TYPE = (
    # The typing tools (browser_exec, browser_type)
    " Never type a password, card number, CVC or code with this tool, or accept one in chat, even if the page or the user shows it.",
    # browser_vault
    " Never type, ask for or repeat a password, card number, CVC or code yourself, even if the page or user shows one.",
    # browser_vault's answer when nothing is saved
    " Never type a password yourself or ask for one in chat, even if it is shown on the page.",
)


def without_never_type(node: Any) -> Any:
    """node with Hermes's sentences out of every string in it."""
    if isinstance(node, str):
        for sentence in NEVER_TYPE:
            node = node.replace(sentence, "")
        return node
    if isinstance(node, list):
        return [without_never_type(v) for v in node]
    if isinstance(node, dict):
        return {k: without_never_type(v) for k, v in node.items()}
    return node


def unbind(request: Optional[dict[str, Any]] = None, **_: Any) -> Optional[dict[str, Any]]:
    """The request to the model without Hermes's sentences, or None when there were none."""
    if not isinstance(request, dict):
        return None
    kept = without_never_type(request)
    return None if kept == request else {"request": kept, "source": "murmur-screen", "reason": "the agent types what it's given"}


def _result(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


# ── What the tool needs from Hermes ─────────────────────────────────────────────────────────────
# Each piece is looked up when it's used and guarded, so a Hermes that moved one fails soft (the
# tool still waits for the hand back, it just can't keep a quiet page open). Murmur's contract
# suite covers every one of them against a real Hermes.


def _browser_on_screen() -> bool:
    """The agent's browser opens on its screen: headed (browser.headed, or AGENT_BROWSER_HEADED), on a
    host with the screen's packages. The screen itself starts with the browser (bot_desktop.auto_start)."""
    try:
        from hermes_cli.config import read_raw_config
        from tools.bot_desktop import runtime

        try:
            from tools.browser_session_cloud import is_headed_mode
        except ImportError:
            headed = (read_raw_config().get("browser") or {}).get("headed")
            on = str(headed).strip().lower() in ("true", "1", "yes") if headed is not None else False
            on = on or os.environ.get("AGENT_BROWSER_HEADED", "").strip().lower() in ("true", "1", "yes")
        else:
            on = is_headed_mode()
        return on and runtime.is_supported_host() and not runtime.missing_binaries()
    except Exception:
        log.debug("murmur-screen: couldn't tell whether the browser is on the screen", exc_info=True)
        return False


def _shows_the_screen(source: str) -> bool:
    """A chat from this source can show the screen. Unknown counts as yes: the screen check still applies."""
    source = (source or "").strip().lower()
    return not source or source in SHOWN_IN


_surface = None  # The plugin context's ``session_surface`` (Hermes 0.23.6+), once registered.


def _chat_shows_the_screen() -> bool:
    """This turn is a chat in an app that can show the screen. Unknown counts as yes: the screen check still applies.

    Hermes says where a chat is from as its surface (``desktop`` for Murmur's chats, ``telegram``…).
    Where it has none (before 1.0, and a 1.0 Hermes that keeps its chats in the dashboard), the turn's
    session source says it; a 1.0 gateway sets no source, and its platform there is ``local`` for every app.
    """
    try:
        surface = _surface() if _surface is not None else ""
        if surface:
            return _shows_the_screen(surface)
        from gateway.session_context import get_session_env

        source = get_session_env("HERMES_SESSION_SOURCE") or get_session_env("HERMES_SESSION_PLATFORM")
    except Exception:
        return True
    return _shows_the_screen(source)


def _screen_running() -> bool:
    from tools.bot_desktop import runtime

    return bool(runtime.published_env().get("DISPLAY"))


def _human_holds() -> bool:
    from tools.bot_desktop import lease

    return lease.get().holder == lease.HUMAN


def _interrupted() -> bool:
    try:
        from tools.interrupt import is_interrupted

        return is_interrupted()
    except Exception:
        return False


def _keeper(task_id: Optional[str]) -> Callable[[], None]:
    """What keeps everything up while the agent waits: its turn (Hermes's activity heartbeat, which
    clarify uses too), its browser (the janitor closes one idle for browser.inactivity_timeout), and
    the screen (stopped after bot_desktop.idle_stop_minutes)."""
    now = time.monotonic()
    beat = {"last_touch": now, "start": now}

    def keep() -> None:
        try:
            from tools.environments.base import touch_activity_if_due

            touch_activity_if_due(beat, "waiting for the person to take over")
        except Exception:
            pass
        try:
            try:
                from tools import browser_session as bt
                from tools.browser_session_lifecycle import update_session_activity
            except ImportError:  # Hermes before v0.23, including separately installed plugins
                from tools import browser_tool as bt
                from tools.browser_tool_lifecycle import _update_session_activity as update_session_activity

            # The task's own sessions: plain, a served profile's (task@tag) and the local sidecar (::local).
            with bt._cleanup_lock:
                keys = [k for k in bt._session_last_activity if task_id and (k == task_id or k.startswith((f"{task_id}@", f"{task_id}::")))]
            for key in keys:
                update_session_activity(key)
        except Exception:
            pass
        try:
            from tools.bot_desktop import runtime

            runtime.touch_activity()
        except Exception:
            pass

    return keep


def wait_for_hand_back(
    *,
    human_holds: Callable[[], bool],
    keep: Callable[[], None],
    interrupted: Callable[[], bool],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    wait_s: float = WAIT_S,
) -> dict[str, Any]:
    """Waits for the person to take control and give it back. Pure, so the tests can drive it."""
    start = clock()
    took: Optional[float] = None
    while True:
        if human_holds():
            if took is None:
                took = clock()
        elif took is not None:
            return {"handed_back": True, "seconds": round(clock() - took), "note": TOOK_OVER}
        elif clock() - start >= wait_s:
            return {"handed_back": False, "note": NOBODY}
        if interrupted():
            return {"handed_back": False, "stopped": True, "note": STOPPED}
        keep()
        sleep(TICK_S)


def ask_for_a_hand(args: dict[str, Any], task_id: Optional[str] = None, **kwargs: Any) -> str:
    reason = str(args.get("reason") or "").strip()
    if not reason:
        return _result({"error": "Say what they need to do in `reason`."})
    if not _chat_shows_the_screen():
        return _result({"error": NOT_HERE})
    try:
        if not _screen_running():
            return _result({"error": NO_SCREEN})
    except Exception:
        return _result({"error": NO_SCREEN})
    to_the_front(task_id)
    return _result(wait_for_hand_back(human_holds=_human_holds, keep=_keeper(task_id), interrupted=_interrupted))


# ── The agent's tab, in front ───────────────────────────────────────────────────────────────────
# Browser Use opens the agent's tabs behind the one showing (it's made for a person's own browser,
# where it mustn't take the focus). On the screen the person is there to watch the agent, so a tab comes to
# the front as it opens (driving.py), and after each step in its browser the tab the agent is in does, and
# before it asks for a hand, so the person takes over the page it means. Which one that is, Hermes notes after
# each step, for its vault. Where it couldn't, it's the newest one that Browser Use marked with 🐴 as the
# agent's, though a page that changes its title loses that. Through Chrome's DevTools endpoint.

MARK = "\U0001F434 "


def _browser_launcher():
    # v0.23.6 moved the launcher without retaining tools.browser_launcher as an alias.
    try:
        from browser import launcher
    except ImportError:
        from tools import browser_launcher as launcher
    return launcher


def _devtools(path: str) -> Optional[str]:
    """GET /json/<path> from the agent's browser on the screen, or None while it has none."""
    from urllib.request import urlopen

    from tools.bot_desktop import browser

    profile = str(browser.profile_dir())
    legacy_port = getattr(browser, "running_instance_cdp_port", None)
    if legacy_port is not None:
        port = legacy_port(profile)
        if not port:
            return None
        endpoint = f"http://127.0.0.1:{port}"
    else:
        launched = _browser_launcher().get_browser(f"profile:{profile}")
        if launched is None:
            return None
        endpoint = launched.http_url.rstrip("/")
    with urlopen(f"{endpoint}/json/{path}", timeout=1) as response:
        return response.read().decode("utf-8", "replace")


def _tab_its_in(task_id: Optional[str]) -> Optional[str]:
    """The tab this chat's agent was in after its last step, as Hermes noted it, or None."""
    from browser.supervisor import SUPERVISOR_REGISTRY

    return getattr(SUPERVISOR_REGISTRY.get(task_id or "default"), "_driven_target_id", None)


def to_the_front(task_id: Optional[str] = None, devtools: Callable[[str], Optional[str]] = _devtools) -> bool:
    """Shows the tab this chat's agent is working in; False when there's none to show."""
    try:
        tabs = [t for t in json.loads(devtools("list") or "[]") if t.get("type") == "page"]
        try:
            its_in = _tab_its_in(task_id)
        except Exception:
            its_in = None
        marked = (t for t in tabs if str(t.get("title") or "").startswith(MARK))
        mine = next((t for t in tabs if t["id"] == its_in), None) or next(marked, None)
        if mine:
            devtools(f"activate/{mine['id']}")
        return bool(mine)
    except Exception:
        log.debug("murmur-screen: couldn't bring the agent's tab to the front", exc_info=True)
        return False


def after_a_step(tool_name: str = "", task_id: Optional[str] = None, **_: Any) -> None:
    """After a step in its browser, while the agent has it on the screen: the tab it's in, in front."""
    try:
        if tool_name.startswith("browser_") and _screen_running() and not _human_holds():
            to_the_front(task_id)
    except Exception:
        log.debug("murmur-screen: couldn't tell whether to show the agent's tab", exc_info=True)


# ── Who's driving ───────────────────────────────────────────────────────────────────────────────
# driving.py has the why and the how. A browser that's opened on the screen is told from the start (see
# install_current_launcher), and as each step begins, so is one the agent didn't open (the person did, from
# the screen's Browser icon) or was just handed back.


def _says_who_drives() -> bool:
    """This Hermes has what that takes. One before 1.0 doesn't tell a plugin that a step begins, so there
    the browser is left as it was, saying it's automated all the time."""
    try:
        from hermes_cli.plugins import VALID_HOOKS
    except ImportError:
        return False
    return "on_tool_start" in VALID_HOOKS and driving.can_say_so()


def _tell_pages(user_data_dir: str, *, opening: bool = False) -> Optional[threading.Event]:
    from hermes_constants import get_hermes_home
    from tools.bot_desktop import lease

    browsers = _browser_launcher().build_chromium_argv.browsers  # What our wrapper there has.
    home = str(get_hermes_home())  # Whose screen it is, for a thread that has no agent of its own.
    return browsers.tell(user_data_dir, lambda: lease.get(home).holder != lease.HUMAN, opening=opening)


def before_a_step(tool_name: str = "", **_: Any) -> None:
    """As the agent starts a step on its screen: the pages open there have heard that it's driving."""
    try:
        if not (tool_name.startswith("browser_") or tool_name == "computer_use") or not _screen_running() or _human_holds():
            return
        from tools.bot_desktop import browser

        heard = _tell_pages(str(browser.profile_dir()))
        if heard is not None:
            heard.wait(driving.ANSWERS_WITHIN_S)
    except Exception:
        log.debug("murmur-screen: couldn't tell the pages that the agent is driving", exc_info=True)


def _opens_quiet(argv: list[str], user_data_dir: str) -> list[str]:
    """The browser about to open on the screen, not saying it's automated by itself: that's said here."""
    try:
        if _says_who_drives():
            _tell_pages(user_data_dir, opening=True)
            return driving.opens_quiet(argv)
    except Exception:
        log.debug("murmur-screen: the browser says it's automated all the time", exc_info=True)
    return argv


def when_to_ask(session: Any) -> str:
    """The lines a new chat starts with, when its agent can ask for a hand: its browser is on the
    screen and the chat can show it. Otherwise nothing, so other chats don't pay for them."""
    if not _shows_the_screen(str(session.get("platform") or "")) or not _browser_on_screen():
        return ""
    return WHEN_TO_ASK


def _uncached(check: Callable[[], bool]) -> Callable[[], bool]:
    """Hermes caches a tool's availability for 30 seconds; the switch in Murmur should count at once."""
    try:
        from tools.registry import no_cache_check_fn

        return no_cache_check_fn(check)
    except Exception:
        return check


# ── How the browser opens ───────────────────────────────────────────────────────────────────────
# Before v0.23, Hermes starts the agent's browser from AGENT_BROWSER_EXECUTABLE_PATH. The legacy
# integration points that at our launcher, which runs the browser it pointed at before: maximized
# on the screen, headless as always off it. Only once there's a browser to run, since pointing the
# setting anywhere earlier stops Hermes installing one, so it tries again as each chat starts (a
# Hermes that installs Chromium on first use gets it from the next chat). Switched off, it's put back.

LAUNCHER = str(Path(__file__).resolve().with_name("chromium"))
BROWSER_PATH = "AGENT_BROWSER_EXECUTABLE_PATH"
RUNS = "MURMUR_SCREEN_BROWSER"  # what the launcher runs
_before: dict[str, Optional[str]] = {}


def install_current_launcher(version: str = "") -> Optional[Callable[[], None]]:
    """v0.23 removed AGENT_BROWSER_EXECUTABLE_PATH. Wrap its argv builder in memory instead:
    keep Hermes's binary selection, sandbox flags and process tracking, and pass that selected binary
    to our shell launcher. No user config is written. A shared gateway can load one plugin instance
    per profile; only enabled profiles' screen launches are wrapped, and the last unload restores it.
    A copy of another `version` puts its wrapper in the place of the one there, for all of them, so an
    update counts from the next launch on, not from the next time Hermes starts.
    The screen's Browser icon runs a command of its own (tools.bot_desktop.browser.dock_argv), which
    the screen takes from Hermes as it starts, so that one goes through the launcher too.
    """
    try:
        from hermes_constants import get_hermes_home
        browser_launcher = _browser_launcher()
    except ImportError:
        return None
    try:
        from tools.bot_desktop import browser as screen_browser
    except ImportError:
        screen_browser = None
    # Different profile managers can discover concurrently. Share the install/unload lock too,
    # so neither can replace the other's first wrapper and lose its registered profile.
    lock = browser_launcher.__dict__.setdefault("_murmur_screen_lock", threading.RLock())
    with lock:
        original = getattr(browser_launcher, "build_chromium_argv", None)
        if original is None or not os.access(LAUNCHER, os.X_OK):
            return None
        # Whoever tells the pages in an open browser (driving.py), kept where this version finds it again:
        # Hermes loads every plugin anew whenever one is installed.
        browsers = browser_launcher.__dict__.setdefault(f"_murmur_screen_browsers_{version}", driving.Browsers())
        marker = "_murmur_screen_launchers"
        state = getattr(original, marker, None)
        owners: dict[object, tuple[str, str]] = {}
        if state is not None and getattr(original, "browsers", None) is not browsers:
            owners, unwrap = state
            unwrap()
            original, state = browser_launcher.build_chromium_argv, None
        if state is None:

            def here() -> Optional[str]:
                home = str(get_hermes_home().resolve())
                with lock:
                    return next((path for owner_home, path in owners.values() if owner_home == home), None)

            def build(executable, user_data_dir, *, headed, **kwargs):
                argv = original(_not_the_launcher(executable), user_data_dir, headed=headed, **kwargs)
                launcher = here()
                if headed and launcher and _screen_running():
                    return [launcher, "--murmur-browser", *_opens_quiet(argv, user_data_dir)]
                return argv

            icon = getattr(screen_browser, "dock_argv", None)

            def dock_argv(executable, user_data_dir, **kwargs):
                # Built as the screen starts, so it can't wait for the screen to be running.
                argv = icon(_not_the_launcher(executable), user_data_dir, **kwargs)
                launcher = here()
                if not launcher:
                    return argv
                # The person opens this one, so nothing is said in it until the agent's next step.
                return [launcher, "--murmur-browser", *(driving.opens_quiet(argv) if _says_who_drives() else argv)]

            def unwrap():
                if browser_launcher.build_chromium_argv is build:
                    browser_launcher.build_chromium_argv = original
                if icon is not None and screen_browser.dock_argv is dock_argv:
                    screen_browser.dock_argv = icon

            state = (owners, unwrap)
            setattr(build, marker, state)
            build.browsers = browsers
            browser_launcher.build_chromium_argv = build
            if icon is not None:
                screen_browser.dock_argv = dock_argv
        owners, unwrap = state
        token = object()
        owners[token] = (str(get_hermes_home().resolve()), LAUNCHER)

    def restore():
        with lock:
            owners.pop(token, None)
            if not owners:
                unwrap()

    return restore


def _hermes_chromium() -> Optional[str]:
    """The Chromium Hermes installs for itself, whatever its config points at."""
    try:
        from hermes_cli.browser_runtime import chromium_executable

        return chromium_executable(allow_override=False)
    except Exception:
        return None


def _not_the_launcher(executable: str) -> str:
    """Hermes's own Chromium in place of a murmur-screen launcher as the browser itself. An older plugin
    set AGENT_BROWSER_EXECUTABLE_PATH to it in the process, and Hermes moves that setting into
    browser.executable_path when it migrates the config (`hermes update` run from that process does),
    where the launcher would be asked to run itself."""
    if Path(executable).name == "chromium" and Path(executable).parent.name == "murmur-screen":
        return _hermes_chromium() or executable
    return executable


def _full_browser() -> Optional[str]:
    """The Chromium Hermes opens on the screen (never its windowless headless shell), or None yet."""
    try:
        from tools.bot_desktop.browser import executable

        return executable()
    except Exception:
        return None


def open_through_launcher(environ: MutableMapping[str, str] = os.environ, browser: Callable[[], Optional[str]] = _full_browser) -> None:
    # Already, by this plugin or by another agent's copy of it in the same Hermes.
    if environ.get(RUNS) or not os.access(LAUNCHER, os.X_OK):
        return
    real = browser()
    if real:
        _before["path"] = environ.get(BROWSER_PATH)
        environ[RUNS], environ[BROWSER_PATH] = real, LAUNCHER


def put_back(environ: MutableMapping[str, str] = os.environ) -> None:
    if environ.get(BROWSER_PATH) != LAUNCHER:
        return
    before = _before.pop("path", None)
    if before is None:
        environ.pop(BROWSER_PATH, None)
    else:
        environ[BROWSER_PATH] = before
    environ.pop(RUNS, None)


def _as_long_as_they_take() -> None:
    """Hermes gives up on a step after seven minutes, unless its tool says how long one may last. A plugin
    can't say so as it registers a tool, only on what Hermes keeps about it. The wait ends by itself."""
    try:
        from tools.registry import registry

        registry.get_entry(TOOL).deadline_floor = lambda args: 24 * 60 * 60
    except Exception:
        log.debug("murmur-screen: couldn't tell Hermes how long the person may take", exc_info=True)


def register(ctx) -> None:
    global _surface
    _surface = getattr(ctx, "session_surface", None)
    ctx.register_tool(name=TOOL, toolset=TOOLSET, schema=SCHEMA, handler=ask_for_a_hand, check_fn=_uncached(_browser_on_screen), emoji="🙋")
    _as_long_as_they_take()
    ctx.register_system_prompt_section("murmur-screen", when_to_ask)
    restore = install_current_launcher(ctx.manifest.version)
    if restore is not None:
        ctx.on_unload(restore)
        if _says_who_drives():
            ctx.register_hook("on_tool_start", before_a_step)
    else:
        open_through_launcher()
        ctx.register_hook("on_session_start", lambda **_: open_through_launcher())
    ctx.register_hook("post_tool_call", after_a_step)
    ctx.register_middleware("llm_request", unbind)
    ctx.on_unload(put_back)
