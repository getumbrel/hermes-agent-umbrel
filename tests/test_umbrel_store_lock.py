"""A chat's naming thread that never started gives its hold on the store back without freezing Hermes.

Runs on the patched image's Python, like the plugin suite: Hermes's own stores and its own chat naming. What could
wait for good runs in a process of its own, which prints where it stands and ends after a deadline. A developer
environment without Hermes skips these checks.
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

DEADLINE_S = 20

# A chat whose first reply failed: the thread that would have named it never started, and nothing but the garbage
# collector still knows of it. Its model is on an address of its own, so that thread was waiting for the reply to end.
FAILED_REPLY = f"""
import faulthandler, gc, sys, time
from pathlib import Path
from unittest import mock

import persistence_assembly
from agent.title_generator import maybe_auto_title
from persistence.conversation.sessions import NewSession
from persistence.sqlite import _registry
from persistence.sqlite._state import lockguard
from persistence_assembly import open_persistence, profile_scope

faulthandler.dump_traceback_later({DEADLINE_S}, exit=True)
gc.disable()  # it runs where the test says
one, two = (profile_scope(home=Path(sys.argv[1]) / name) for name in ("one", "two"))
chat = open_persistence(one, eager=True)
chat.sessions.create(NewSession(session_id="chat", source="webapp"))
naming = maybe_auto_title(chat, "chat", "Plan a week in Lisbon", main_runtime={{
    "provider": "custom", "base_url": "http://127.0.0.1:9/v1", "model": "local"}}, persistence=chat)
assert naming.ident is None, "the thread started: this no longer tests one that didn't"
naming.itself = naming  # like the real one, which its chat's agent holds, and which holds that agent
del naming


def holds():
    entry = persistence_assembly._shared.get(one.hermes_home_key)
    return entry[1] if entry else 0


def within_seconds(what, true):
    deadline = time.monotonic() + 5
    while not true():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)
"""


@unittest.skipIf(importlib.util.find_spec("persistence_assembly") is None, "Requires the Hermes image")
class StoreLock(unittest.TestCase):
    def after_a_failed_reply(self, code):
        with tempfile.TemporaryDirectory() as home:
            for agent in ("one", "two"):
                Path(home, agent).mkdir()
            ended = subprocess.run([sys.executable, "-c", FAILED_REPLY + textwrap.dedent(code), home],
                                   env={**os.environ, "HERMES_HOME": home}, capture_output=True, text=True)
        self.assertEqual(ended.returncode, 0, ended.stderr)

    def test_another_agents_chat_opens_while_the_collector_runs(self):
        self.after_a_failed_reply("""
            read = persistence_assembly._provider_for_home

            def read_as_the_collector_runs(home):  # Hermes holds the lock on its list of stores here
                gc.collect()
                return read(home)

            assert holds() == 2, "the chat's own hold, and its naming thread's"
            with mock.patch.object(persistence_assembly, "_provider_for_home", read_as_the_collector_runs):
                open_persistence(two, eager=True).close()
            within_seconds("the naming thread's hold wasn't given back", lambda: holds() == 1)
            assert chat.sessions.get_title("chat"), "the chat's store closed under it"
        """)

    def test_the_last_hold_closes_the_store_once_the_locks_that_takes_are_free(self):
        self.after_a_failed_reply("""
            store = Path(sys.argv[1], "one", "state.db").resolve()
            chat.close()
            assert holds() == 1 and store in _registry._generations, "the naming thread's hold keeps the store open"
            with lockguard._LOCK:  # closing a store takes this one too, after the lock on the list of stores
                gc.collect()
            within_seconds("the store stayed open", lambda: store not in _registry._generations)
        """)


if __name__ == "__main__":
    unittest.main()
