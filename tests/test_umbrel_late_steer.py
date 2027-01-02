"""A nudge that comes after the reply's last word is turned away, so it's asked next, not held.

Runs on the patched image's Python, like the plugin suite: the real steer buffer, turn start and
agent adoption from Hermes. A developer environment without Hermes skips these checks.
"""

import importlib.util
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from agent import conversation_loop
    from agent.interrupt_control import InterruptControlMixin
    from gateway.session_authority import SessionAuthority
else:
    InterruptControlMixin = None


def make_agent():
    class Agent(InterruptControlMixin):
        def __init__(self):
            self._pending_steer_lock = threading.Lock()
            self._pending_steer = None
            self._turn_user_intervened = False

        def clear_interrupt(self):
            pass

    return Agent()


class TurnStarted(Exception):
    pass


@unittest.skipIf(InterruptControlMixin is None, "Requires the Hermes image")
class LateSteer(unittest.TestCase):
    def test_a_steer_before_the_last_word_is_still_handed_on_as_the_next_turn(self):
        agent = make_agent()
        self.assertTrue(agent.steer("Book it"))
        self.assertEqual(agent._drain_leftover_steer(), "Book it")

    def test_a_steer_after_the_finalizer_drains_is_turned_away_and_nothing_is_held(self):
        agent = make_agent()
        self.assertIsNone(agent._drain_leftover_steer())
        self.assertFalse(agent.steer("Book it"))
        self.assertIsNone(agent._pending_steer)
        self.assertFalse(agent._turn_user_intervened)

    def test_a_correction_is_turned_away_then_too(self):
        # While a tool runs, a correction goes into the same buffer.
        agent = make_agent()
        agent._executing_tools = True
        self.assertTrue(agent.redirect("Make it Tuesday"))
        self.assertEqual(agent._drain_leftover_steer(), "Make it Tuesday")
        self.assertFalse(agent.redirect("No, Wednesday"))
        self.assertIsNone(agent._pending_steer)

    def test_a_queued_message_the_gateway_hands_over_is_kept_as_upstream_keeps_it(self):
        agent = make_agent()
        agent._drain_leftover_steer()
        self.assertTrue(agent.steer("Book it", ticket="admission-1"))
        self.assertTrue(agent.withdraw_steer("admission-1"))

    def test_the_next_turn_takes_steers_again_from_its_start(self):
        agent = make_agent()
        agent._drain_leftover_steer()
        seen = {}

        def turn(agent, *args, **kwargs):
            seen["steer"] = agent.steer("And a window seat")
            raise TurnStarted

        with mock.patch.object(conversation_loop, "_run_conversation_turn", turn), \
                mock.patch("agent.voice_turn_route.end_voice_turn_route"), \
                mock.patch("agent.prompt_cache_lifecycle.end_turn_prompt_cache_warming"):
            with self.assertRaises(TurnStarted):
                conversation_loop.run_conversation(agent, "Find me a flight")
        self.assertTrue(seen["steer"])
        self.assertEqual(agent._pending_steer, "And a window seat")

    def test_a_turn_adopting_the_last_turns_agent_gets_the_steers_held_for_it(self):
        agent = make_agent()
        agent._drain_leftover_steer()
        authority = SimpleNamespace(
            profile_id="default", sessions={}, adopted={}, delivered_stops={}, pending_stops={}, _worker_returned={},
            pending_steers={"local-1": (2, [("And a window seat", None, None)])},
        )
        SessionAuthority.adopt_agent(authority, "local-1", 2, agent)
        self.assertEqual(authority.adopted["local-1"], (2, agent))
        self.assertEqual(agent._pending_steer, "And a window seat")
        self.assertTrue(agent.steer("Aisle is fine too"))


if __name__ == "__main__":
    unittest.main()
