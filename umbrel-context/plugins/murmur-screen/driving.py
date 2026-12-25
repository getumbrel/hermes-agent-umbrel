"""Who's driving: what the pages in the agent's browser are told.

A browser tells its pages when a program drives it instead of a person (`navigator.webdriver`, a web
standard), and some sites go by it: Google turns a sign-in down with "This browser or app may not be
secure". Hermes opens the agent's browser with a debugging port, and with one Chromium says it all the
time, so the pages were told it even once the person had taken over to sign in themselves.

On the agent's screen the browser opens without saying it (`opens_quiet`), and it's said here instead,
for as long as the agent has the browser: to every page, frame and pop-up, before its first line of
script. Chromium keeps saying it for the length of the DevTools connection that asked, so when the
person takes over the connection closes, and nothing on a page is reloaded or lost. Only Google's
sign-in starts over then: it goes by what it heard as it loaded, and that was while the agent had it.
When they hand the browser back it's said again.

For as long, every page also takes itself to be the one in front. Behind another tab a page throws away what's
typed and clicked in it, without an error, and that's where Browser Use opens the agent's (it's made for a
person's own browser, where it mustn't take the focus): a form filled in as its page opened stayed empty. And a
tab that opens comes to the front at once, so the person watching sees the page from its start, and has the
keyboard in it: what they type once they take over goes into the page, not into the address bar.
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
import time
from inspect import signature
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

log = logging.getLogger(__name__)

# Chromium's switch for turning features of its engine off, and the one that says a program is driving.
SWITCH = "--disable-blink-features="
SAYS_SO = "AutomationControlled"

TICK_S = 0.1  # how soon the pages hear that the browser changed hands
OPENS_WITHIN_S = 120  # a browser on its way up: as long as Hermes gives a first launch
CLOSED_AFTER_S = 1  # one that was open and doesn't answer any more
ANSWERS_WITHIN_S = 1  # what a change of hands waits at most for a page that's too busy to answer

# What's told: what has a navigator.webdriver.
PAGES = ("page", "iframe")
# What's followed in the browser, and in a page. A page's workers have nothing to be told, but Chromium
# holds them at their start along with its frames, so they're followed to be let go. Not its service
# worker: that one isn't held, and never rests while something's connected to it.
IN_THE_BROWSER = [{"type": "page"}]
IN_A_PAGE = [{"type": "service_worker", "exclude": True}, {}]

# Starts Google's sign-in over, on its way to the same place, also from the page that turned the agent down.
# It's what Google's own "Try again" does, which leaves out what the address says of the attempt so far (its
# number, and why it failed). A later step (a password, a code) is loaded again as it is: its address keeps it.
STARTS_OVER = r"""(({ origin, pathname, search }) => {
  const step = origin === "https://accounts.google.com" && pathname.match(/^\/v\d+\/signin\/(.+)/)?.[1]
  if (!step) return
  if (step !== "identifier" && step !== "rejected") return location.reload()
  const to = new URLSearchParams(search)
  for (const said of ["dsh", "epd", "idnf", "rhlk", "rrk"]) to.delete(said)
  location.replace(pathname.replace("rejected", "identifier") + "?" + to)
})(location)"""


def opens_quiet(argv: Sequence[str]) -> list[str]:
    """The command that opens the browser, without it saying so by itself. Chromium goes by the last of
    these switches alone, so the features another one turns off are kept in this one."""
    off = [name for arg in argv if arg.startswith(SWITCH) for name in arg[len(SWITCH) :].split(",") if name]
    rest = [arg for arg in argv if not arg.startswith(SWITCH)]
    return [rest[0], SWITCH + ",".join(dict.fromkeys([*off, SAYS_SO])), *rest[1:]]


def can_say_so() -> bool:
    """Hermes has the WebSocket client for it (websockets 15, which can leave a proxy out of it). Without
    one, the browser is left saying it all the time."""
    try:
        from websockets.sync.client import connect
    except ImportError:
        return False
    return "proxy" in signature(connect).parameters


def _address(user_data_dir: str) -> Optional[str]:
    """Where the browser that's open on this profile answers, as Chromium notes it there, or None."""
    try:
        port, path = Path(user_data_dir, "DevToolsActivePort").read_text(encoding="utf-8").split()
        return f"ws://127.0.0.1:{int(port)}{path}"
    except (OSError, ValueError):
        return None


def _connect(address: str):
    from websockets.sync.client import connect

    return connect(address, open_timeout=2, close_timeout=0.5, max_size=None, proxy=None)


class Browsers:
    """The browsers open on this Hermes's screens, and whoever tells their pages: one of these for the
    whole process, since each agent has a plugin of its own in it and they share the launcher."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.telling: dict[str, _Telling] = {}

    def tell(self, user_data_dir: str, agent_has_it: Callable[[], bool], *, opening: bool = False) -> Optional[threading.Event]:
        """Tells the pages in the browser on this profile whenever the agent has it, until it closes.
        `opening`: it's about to open. Returns what says that every page open now has heard, or None when
        no browser is open."""
        with self.lock:
            telling = self.telling.get(user_data_dir)
            if telling is None:
                if not opening and _address(user_data_dir) is None:
                    return None
                telling = _Telling(self, user_data_dir, agent_has_it)
                telling.start()
                self.telling[user_data_dir] = telling
            if opening:
                telling.until = time.monotonic() + OPENS_WITHIN_S
            return telling.heard


class _Telling(threading.Thread):
    """Tells the pages in one browser, until it closes."""

    def __init__(self, browsers: Browsers, user_data_dir: str, agent_has_it: Callable[[], bool]):
        super().__init__(name="murmur-screen-driving", daemon=True)
        self.browsers, self.user_data_dir, self.agent_has_it = browsers, user_data_dir, agent_has_it
        self.heard = threading.Event()
        self.until = time.monotonic() + CLOSED_AFTER_S  # with no answer by then, it's closed

    def run(self) -> None:
        while not self._closed():
            address = _address(self.user_data_dir)
            if not self.agent_has_it():
                self._still_open()
            elif address:
                try:
                    with _connect(address) as browser:
                        self.until = 0  # It's up, and closed as soon as it stops answering.
                        try:
                            self._tell(browser)
                        finally:
                            self._still_open()
                except Exception:  # closed, or not quite up yet
                    log.debug("murmur-screen: the browser on %s went quiet", self.user_data_dir, exc_info=True)
            time.sleep(TICK_S)

    def _still_open(self) -> None:
        self.until = max(self.until, time.monotonic() + CLOSED_AFTER_S)

    def _closed(self) -> bool:
        with self.browsers.lock:  # So one that's about to open is never taken for the one that just closed.
            if time.monotonic() < self.until:
                return False
            self.browsers.telling.pop(self.user_data_dir, None)
        self.heard.set()  # Nobody waits for a browser that's gone.
        return True

    def _tell(self, browser: Any) -> None:
        """Every page in the browser, and each one that opens, until the person takes over."""
        ids, unanswered, telling = itertools.count(1), set(), True
        followed: dict[Optional[str], str] = {None: "browser"}  # the browser itself, and what's in it that hears it

        def ask(method: str, page: Optional[str], **params: Any) -> int:
            message = {"id": next(ids), "method": method, "params": params}
            browser.send(json.dumps({**message, "sessionId": page} if page else message))
            return message["id"]

        def follow(page: Optional[str]) -> int:
            """What opens in the browser, or in a page. While we're telling, it waits for a word before it starts."""
            what = IN_A_PAGE if page else IN_THE_BROWSER
            asked = ask("Target.setAutoAttach", page, autoAttach=True, waitForDebuggerOnStart=telling, flatten=True, filter=what)
            unanswered.add(asked)
            return asked

        def listen() -> bool:
            """To the browser, for a moment: whether it said anything. A page that's there or has just opened is told."""
            try:
                message = json.loads(browser.recv(timeout=TICK_S))
            except TimeoutError:
                return False
            unanswered.discard(message.get("id"))
            event, about = message.get("method"), message.get("params", {})
            if event == "Target.attachedToTarget":
                opened, kind = about["sessionId"], about["targetInfo"]["type"]
                if telling and kind in PAGES:
                    unanswered.add(ask("Emulation.setAutomationOverride", opened, enabled=True))
                    if kind == "page":
                        unanswered.add(ask("Emulation.setFocusEmulationEnabled", opened, enabled=True))
                        if there not in unanswered:  # Chromium has told of all that were open, so it's a new one.
                            # With the keyboard in it: Target.activateTarget puts that in a blank tab's address bar.
                            ask("Page.bringToFront", opened)
                    follow(opened)
                    followed[opened] = kind
                # Whether or not Chromium says it's waiting: it loses track of that. Nor do we wait for the
                # answer, which a worker that's busy or asleep never gives.
                ask("Runtime.runIfWaitingForDebugger", opened)
            elif event == "Target.detachedFromTarget":
                followed.pop(about["sessionId"], None)
            return True

        there = follow(None)
        enough = time.monotonic() + ANSWERS_WITHIN_S
        try:
            while self.agent_has_it():
                listen()
                if not unanswered or time.monotonic() > enough:
                    self.heard.set()
        finally:
            self.heard.clear()

        # What opens from here on doesn't wait, and what already did is let go before we leave, once the browser
        # has gone quiet. It wouldn't do it for us: a worker that was starting just then would stand still for good.
        telling = False
        unanswered.clear()
        for page in followed:
            follow(page)
        enough = time.monotonic() + ANSWERS_WITHIN_S
        while (listen() or unanswered) and time.monotonic() < enough:
            pass
        # Nothing waits any more, so Google's sign-in can start over, with a person driving from its first line.
        for page, kind in followed.items():
            if kind == "page":
                ask("Emulation.setAutomationOverride", page, enabled=False)
                unanswered.add(ask("Runtime.evaluate", page, expression=STARTS_OVER))
        while unanswered and time.monotonic() < enough:
            listen()
