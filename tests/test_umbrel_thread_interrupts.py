"""A stop reaches the thread it was meant for, never the next thread that gets its number.

Runs on the patched image's Python, like the plugin suite: the real interrupt store from Hermes.
A developer environment without Hermes skips these checks.
"""

import importlib.util
import threading
import unittest

if importlib.util.find_spec("hermes_cli") is not None:
    from tools import context
else:
    context = None


def run(fn):
    """Runs *fn* on a thread of its own to the end; its ident and what it returned."""
    out = {}

    def body():
        out["ident"] = threading.get_ident()
        out["value"] = fn()

    thread = threading.Thread(target=body)
    thread.start()
    thread.join()
    return out["ident"], out.get("value")


class Parked:
    """A thread that waits until it's let go, so a stop can be aimed at it while it runs."""

    def __init__(self):
        self.go = threading.Event()
        self.saw = None
        self.thread = threading.Thread(target=self._wait)
        self.thread.start()
        while self.thread.ident is None:
            pass

    def _wait(self):
        self.go.wait(5)
        self.saw = context.is_interrupted()

    def finish(self):
        self.go.set()
        self.thread.join()
        return self.saw


@unittest.skipIf(context is None, "Requires the Hermes image")
class ThreadInterrupts(unittest.TestCase):
    def tearDown(self):
        context.set_interrupt(False)

    def test_a_running_thread_is_stopped_and_sees_why(self):
        parked = Parked()
        context.set_interrupt(True, parked.thread.ident, reason="explicit stop requested")
        self.assertTrue(context.is_thread_interrupted(parked.thread.ident))
        self.assertTrue(parked.finish())

    def test_the_calling_thread_is_stopped_cleared_and_told_why(self):
        context.set_interrupt(True, reason="explicit stop requested")
        self.assertTrue(context.is_interrupted())
        self.assertEqual(context.get_interrupt_reason(), "explicit stop requested")
        self.assertFalse(context.run_if_not_interrupted(lambda: None))
        context.set_interrupt(False)
        self.assertFalse(context.is_interrupted())
        self.assertIsNone(context.get_interrupt_reason())

    def test_a_stop_aimed_at_a_thread_that_has_ended_is_dropped(self):
        ended, _ = run(lambda: None)
        context.set_interrupt(True, ended, reason="user sent a new message")
        self.assertFalse(context.is_thread_interrupted(ended))

    def test_a_stop_left_by_a_thread_that_ended_is_dropped_when_read(self):
        parked = Parked()
        tid = parked.thread.ident
        context.set_interrupt(True, tid, reason="user sent a new message")
        parked.finish()
        self.assertFalse(context.is_thread_interrupted(tid))
        self.assertNotIn(tid, context._interrupted_threads)

    def test_the_next_thread_given_an_ended_thread_s_number_starts_out_running(self):
        # As a routine removed mid-run left it: its thread stopped as it ended, its ident free for the
        # next thread, here every tool call's new worker. glibc hands an ended thread's stack (and so its
        # ident) to the next thread started, so this finds one within a few tries.
        parked = Parked()
        tid = parked.thread.ident
        context.set_interrupt(True, tid, reason="user sent a new message")
        parked.finish()
        for _ in range(50):
            ident, stopped = run(context.is_interrupted)
            if ident == tid:
                self.assertFalse(stopped)
                return
        self.skipTest("no thread got the ended thread's ident")

    def test_a_deadline_worker_still_honours_a_stop_of_the_running_tool_thread_it_acts_for(self):
        parked = Parked()
        context.set_interrupt(True, parked.thread.ident)
        token = context.acting_for_tid.set(parked.thread.ident)
        try:
            self.assertTrue(context.is_interrupted())
        finally:
            context.acting_for_tid.reset(token)
            parked.finish()


if __name__ == "__main__":
    unittest.main()
