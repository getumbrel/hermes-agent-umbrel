"""Has a model on this machine read what an agent's new chats start with before anyone waits for it.

Hermes reads that once and keeps it (hermes_cli/local_runtime/head_start.py), but on a CPU or integrated
graphics once takes minutes. This makes it happen while nobody is waiting: when an app asks, as Murmur
does once it has set a model up, and otherwise when no model has been needed for two minutes, after Hermes
started (an update can change the agent's tools or instructions) or after a chat (the agent may have
remembered something).

To know the start, an agent is put together in memory as a new chat in the app would get it, and asked for
its first request. No chat is made, and nothing leaves the machine.

Calls for the agent they're made to, for a client that may control its chats:

- ``plugin.umbrel-head-start.begin`` reads ahead now, as soon as the model is free.
- ``plugin.umbrel-head-start.status`` only tells. Both answer ``{"state": …}``: ``waiting`` for the model,
  ``reading`` (with ``steps``: each percent it got to, and how many seconds ago, which tell how long is
  left), ``ready``, or ``off`` when there's nothing to read ahead: the agent's model isn't on this machine.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from hermes_cli.local_runtime import head_start

logger = logging.getLogger(__name__)

# How often to see whether there's something to do, and how often when an app has asked for it.
LOOK_EVERY_S, LOOK_SOON_S = 30, 3
# A chat may go on: this long after the last request, nobody is waiting.
QUIET_S = 120
# An agent nobody has started a chat with for this long doesn't get one prepared by itself.
LATELY_S = 14 * 24 * 3600


def chats_of(home: Path):
    """What has the chats of the agent at ``home``, or None while Hermes is starting."""
    from gateway.run_api import _ACTIVE_RUNNER as runner
    from gateway.session_authorities import authority_for_home

    return authority_for_home(runner, home) if runner is not None else None


def start_of_a_new_chat(home: Path) -> head_start.Start | None:
    """What a new chat with the agent at ``home`` starts with in the app, or None when its model isn't on
    this machine."""
    from agent.memory_provider import is_core_memory_provider
    from agent.turn_api_request import build_planned_kwargs
    from gateway.run import _resolve_gateway_model
    from gateway.session_authorities import owner_scope
    from gateway.session_context import set_session_vars
    from gateway.session_local import load_profile_config, profile_env_scope
    from gateway.session_policy import build_policy
    from gateway.session_tui_side import _side_agent, _side_scope

    authority = chats_of(home)
    with owner_scope(authority, hydrate_secrets=True), profile_env_scope():
        config = load_profile_config()
        if not is_core_memory_provider((config.get("memory") or {}).get("provider")):
            return None  # a memory service elsewhere would hear of a chat that isn't one
        policy = build_policy({"source": "gui"}, config, workspace_posture=True)
        if policy.model is None:
            policy = replace(policy, model=_resolve_gateway_model(policy.config()) or None)
    task = f"ahead_{uuid4().hex[:8]}"
    with _side_scope(authority, policy, task):
        # As the app's own chats, which some skills and instructions are only for.
        set_session_vars(platform="local", chat_type="dm", chat_id=task, session_key=task, session_id=task,
                         cwd=policy.cwd)
        chat = SimpleNamespace(route=task, source=SimpleNamespace(chat_id=task), local_pick=None)
        agent = _side_agent(authority, policy, chat, task, persistence=None, side_agent=False)
        agent._end_session_on_close = False
        try:
            messages = [{"role": "system", "content": agent._build_system_prompt(None)}, {"role": "user", "content": "."}]
            return head_start.start_of(agent, build_planned_kwargs(agent, messages, agent.tools))
        finally:
            agent.release_clients()


class Ahead:
    """Reading ahead for one agent."""

    def __init__(self, home: Path):
        self.home = home
        self.kind = head_start.kind_of("desktop", home)
        self.state = "off"
        self.looked = 0.0  # when the last look began that left nothing to do
        # When an app last asked. Hermes may restart before that's done, so it's on disk too.
        self.wish = home / "plugin-data" / "umbrel-head-start" / "asked"
        self.asked = time.monotonic() if self.wish.exists() else 0.0
        self.wake, self.gone = threading.Event(), threading.Event()

    def begin(self, params: dict | None = None, **_) -> dict:
        self.asked = time.monotonic()
        with contextlib.suppress(OSError):
            self.wish.parent.mkdir(parents=True, exist_ok=True)
            self.wish.touch()
        self.wake.set()
        now = head_start.reading(self.kind)
        if now is not None and now.ahead:
            start = start_of_a_new_chat(self.home)
            if start is None or start.marks() != now.marks:
                now.stop.set()  # the agent got a name meanwhile, say: go on with how it starts from now on
        return self.status()

    def is_asked(self) -> bool:
        """Whether an app asked for what isn't done yet."""
        return self.asked > self.looked

    def status(self, params: dict | None = None, **_) -> dict:
        now = head_start.reading(self.kind)
        if now is not None and (steps := now.so_far()):
            return {"state": "reading", "steps": steps}
        return {"state": "waiting" if self.is_asked() else self.state}

    def leave(self) -> None:
        """Hermes loads its plugins again, and another may change how the agent's chats start. The next one
        of these reads that, and goes on from what was read if it didn't."""
        self.gone.set()
        self.wake.set()
        now = head_start.reading(self.kind)
        if now is not None and now.ahead:
            now.stop.set()

    def watch(self, role: Callable[[], str]) -> None:
        while not self.gone.is_set():
            self.wake.wait(LOOK_SOON_S if self.is_asked() else LOOK_EVERY_S)
            self.wake.clear()
            # The process that has the chats. It loads this before it can tell that it's the one.
            if role() != "gateway":
                return
            try:
                head_start.forget_gone_agents()
                if not self.gone.is_set() and chats_of(self.home) is not None and self._is_time():
                    self._look()
            except Exception:
                logger.info("couldn't read ahead for %s", self.kind, exc_info=True)
                self.state, self.looked = "off", time.monotonic()

    def _is_time(self) -> bool:
        needed = head_start.last_needed()
        if self.is_asked() and self.asked > needed:
            return True
        return (needed > self.looked and time.monotonic() - needed > QUIET_S
                and (self.is_asked() or time.time() - head_start.last_used(self.kind) < LATELY_S))

    def _look(self) -> None:
        looked = time.monotonic()
        start = start_of_a_new_chat(self.home)
        if start is not None and not head_start.read_ahead(start):
            return  # someone needs the model: look again later
        self.state, self.looked = "ready" if start else "off", looked
        if not self.is_asked():
            self.wish.unlink(missing_ok=True)


def make_way(base_url: str = "", **_) -> None:
    """Hermes's own side requests need the model too, like the one for a chat's title."""
    from agent.chat_completion_local import _managed_router

    if _managed_router(base_url):
        head_start.make_way()


def register(ctx) -> None:
    from hermes_constants import get_hermes_home

    ahead = Ahead(Path(get_hermes_home()))
    ctx.register_hook("pre_auxiliary_call", make_way)
    ctx.register_rpc("begin", ahead.begin)
    ctx.register_rpc("status", ahead.status)
    ctx.on_unload(ahead.leave)
    threading.Thread(target=ahead.watch, args=(ctx.process_role,), daemon=True, name=f"head-start-{ahead.kind}").start()
