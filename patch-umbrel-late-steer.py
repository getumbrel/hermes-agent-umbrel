#!/usr/bin/env python3
"""Turn away a nudge that comes after the reply's last word, so it's asked next instead of held.

While a reply runs, `session.steer` hands the person's words to the turn's agent, and the turn
takes them in at its next step. Right after the last model call, the turn finalizer drains what is
left (`_drain_leftover_steer`, agent/turn_finalizer.py) and hands it back as the next turn. The turn
then still has its wrap-up to do (memory, hooks), from a fraction of a second to longer, and stays
running all that time, so a steer in that window is accepted (`queued`) into a buffer that nothing
drains until the next message: the person's words go unanswered until they send something else,
and are then answered after it. Hermes 0.23 turned such a steer away (`rejected`), which every
client sends as the next message.

Three changes, one idea: once the finalizer has drained, the turn takes no more steers.

1. agent/interrupt_control.py: `_drain_leftover_steer` closes the agent to ticketless steers, and
   `steer()` answers False while it is closed (the callers' "rejected": send it as the next message).
   Ticketed steers (the gateway handing over a queued message) are kept as upstream keeps them.
   `_reopen_steer()` opens it again.
2. agent/conversation_loop.py: each turn opens it as it starts.
3. gateway/session_authority.py: so does a turn adopting its agent, before it hands that agent the
   steers it held for it (they'd be lost otherwise: the agent is the last turn's, still closed).

Carried until upstream Hermes ships its own fix; then drop this file, its COPY and RUN lines in the
Dockerfile, and tests/test_umbrel_late_steer.py.
On a Hermes bump, a failed apply here ("anchor not found") is the signal to check whether upstream
changed or fixed this. Check its release notes even when this applies cleanly: a fix made elsewhere
could leave these lines as they are.
"""

from pathlib import Path
import os


INTERRUPT_PATH = Path(os.environ.get("HERMES_INTERRUPT_CONTROL_PATH", "/opt/hermes/agent/interrupt_control.py"))
LOOP_PATH = Path(os.environ.get("HERMES_CONVERSATION_LOOP_PATH", "/opt/hermes/agent/conversation_loop.py"))
AUTHORITY_PATH = Path(os.environ.get("HERMES_SESSION_AUTHORITY_PATH", "/opt/hermes/gateway/session_authority.py"))

# 1. Closed once the finalizer drains, open again for the next turn.
STEER_APPEND = """        cleaned = text.strip()
        with _ic_lock(self, "_pending_steer_lock"):
            _set_steer_parts(self, _steer_parts(self) + [SteerPart(ticket, cleaned, voice)])
"""
STEER_APPEND_UNLESS_CLOSED = """        cleaned = text.strip()
        with _ic_lock(self, "_pending_steer_lock"):
            # After the finalizer's drain, nothing takes a steer in this turn: turned away, it's sent
            # as the next message rather than held until one comes (umbrel: patch-umbrel-late-steer).
            if ticket is None and vars(self).get("_steer_closed"):
                return False
            _set_steer_parts(self, _steer_parts(self) + [SteerPart(ticket, cleaned, voice)])
"""
LEFTOVER_DRAIN = """        with _ic_lock(self, "_pending_steer_lock"):
            parts = _steer_parts(self)
            _set_steer_parts(self, [part for part in parts if part.ticket is not None])
        leftover = [part for part in parts if part.ticket is None]
        self._steer_leftover_voices = [part.voice for part in leftover]  # voice_turn_route.note_leftover_aside
        return "\\n".join(part.text for part in leftover) or None
"""
LEFTOVER_DRAIN_CLOSES = """        with _ic_lock(self, "_pending_steer_lock"):
            parts = _steer_parts(self)
            _set_steer_parts(self, [part for part in parts if part.ticket is not None])
            self._steer_closed = True
        leftover = [part for part in parts if part.ticket is None]
        self._steer_leftover_voices = [part.voice for part in leftover]  # voice_turn_route.note_leftover_aside
        return "\\n".join(part.text for part in leftover) or None

    def _reopen_steer(self) -> None:
        \"\"\"A new turn takes steers again (umbrel: patch-umbrel-late-steer).\"\"\"
        with _ic_lock(self, "_pending_steer_lock"):
            self._steer_closed = False
"""

# 2. Each turn opens it.
TURN_START = """    agent._turn_user_intervened = False
    turn_tool_tally.reset(agent)
"""
TURN_START_REOPENS = """    agent._turn_user_intervened = False
    # The last turn's finalizer closed the agent to steers; this turn takes them (umbrel: patch-umbrel-late-steer).
    reopen_steer = getattr(agent, "_reopen_steer", None)
    if reopen_steer is not None:
        reopen_steer()
    turn_tool_tally.reset(agent)
"""

# 3. So does adopting the agent, before the steers held for it reach it.
ADOPT = """            self.adopted[session_id] = (generation, agent)
"""
ADOPT_REOPENS = """            self.adopted[session_id] = (generation, agent)
            # This turn takes steers, the ones held for it below included (umbrel: patch-umbrel-late-steer).
            reopen_steer = getattr(agent, '_reopen_steer', None)
            if reopen_steer is not None:
                reopen_steer()
"""


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(f"Expected upstream {what} anchor not found exactly once")
    return text.replace(old, new)


def main() -> None:
    text = INTERRUPT_PATH.read_text(encoding="utf-8")
    text = replace_once(text, STEER_APPEND, STEER_APPEND_UNLESS_CLOSED, "steer buffer append")
    text = replace_once(text, LEFTOVER_DRAIN, LEFTOVER_DRAIN_CLOSES, "finalizer leftover steer drain")
    INTERRUPT_PATH.write_text(text, encoding="utf-8")

    text = LOOP_PATH.read_text(encoding="utf-8")
    text = replace_once(text, TURN_START, TURN_START_REOPENS, "turn start")
    LOOP_PATH.write_text(text, encoding="utf-8")

    text = AUTHORITY_PATH.read_text(encoding="utf-8")
    text = replace_once(text, ADOPT, ADOPT_REOPENS, "agent adoption")
    AUTHORITY_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
