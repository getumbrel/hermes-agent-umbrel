"""Read what every new chat starts with once, and go on from it. (Umbrel)

Every chat starts the same way: the agent's tools, then its instructions, about 9,000 tokens before
the person's first word. A graphics card reads that in a second or two. A CPU or integrated graphics
takes minutes: on an Intel N150, Qwen3.5 4B reads about 20 tokens a second, so a first "hi" waited
eight minutes. It wasn't once either. llama.cpp goes on from what it has read only where the next
request starts the same way to the letter, and a model like Qwen3.5 only from a place where its
reading stopped. So a new day, something the agent had remembered, a restart or one long chat in
between, and the next new chat waited all over again.

So the start is read in a few stretches, which end where chats may come to differ (``_places``), and
what the model then holds is kept in a file, next to the chat patch-umbrel-local-reuse.py keeps.
Every new chat goes on from there, and reads only what's new:

- ``get_ready`` runs before a new chat's first request (open_local_stream in chat_completion_local.py).
  It brings the start back, reads what's missing, with progress and with Stop, and keeps it.
- ``read_ahead`` does the same while nobody is waiting (the umbrel-head-start plugin): when a model has
  just been set up, after an update, or once the agent has remembered something. A request that comes
  in meanwhile stops it (``make_way``) and the chat the model held comes back, unless it's a new chat
  waiting for that very start.

A model holds one thing at a time, so a request has it to itself from before it's given anything back
until it's reading the request (``turn``). Another that came in between would write over that.

Where reading is quick, nothing is read ahead and nothing is kept. Nothing here can fail a request: at
worst a chat reads its start as it did before.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from hermes_cli.local_runtime.endpoint import child_query, managed_get_json
from hermes_cli.local_runtime.supervisor import (
    _RESIDENT, _router_error, _slot_post, restore_slot, slot_file, slots_dir,
)

logger = logging.getLogger(__name__)

# A start the model reads in less than this isn't worth keeping: nobody notices the wait.
SLOW_S = 10.0
# Starts kept for one model: an agent's chats and its routines, another agent's, and one to spare.
KEEP = 4
# How long a start outlives its tools: one that hasn't been used since was for tools that are gone.
TOOLS_GONE_S = 24 * 3600
# With less free space than this, nothing new is kept.
FREE_DISK = 5 << 30
# A request is on its way to the model for this long after it made way for itself.
PAUSE_S = 5.0
# Every stop is carried along by the chats that go on from it, in memory too (about 100 MB each with
# Qwen3.5 4B), so a stretch shorter than this, about 250 tokens, doesn't get one of its own.
_WORTH_A_STOP = 1000
# While a chat waits, fewer new tokens than this aren't worth a save: it reads them with its message.
_WORTH_A_SAVE = 250

# Stands in for the person's first message, to see where the start ends.
_FIRST_MESSAGE = "UMBREL-FIRST-MESSAGE"
# Where the agent's skills end, and its day begins, in Hermes's instructions (agent/system_prompt.py).
_SKILLS_END = "</available_skills>"
_DAY = "Conversation started: "
# What a model's chat template looks at besides the messages and the tools.
_SHAPE = ("chat_template_kwargs", "parallel_tool_calls", "reasoning_effort", "reasoning_format", "tool_choice")

# In the name of a kept start: a place that isn't worth a stop, and what comes before the mark of the
# stretch the model was reading when it was interrupted.
_NO_STOP = "0"
_PARTWAY = "p"


class _Interrupted(Exception):
    """The person pressed Stop, or someone needs the model now."""


class _Quick(Exception):
    """This model reads the whole start in no time."""


class _SomethingElse(Exception):
    """The model doesn't have what the kept start's name says."""


class _Refused(OSError):
    """The model server said no, in its own words."""

    def __init__(self, error: urllib.error.HTTPError):
        self.code = error.code
        super().__init__(_router_error(error))


# ── What a new chat starts with ─────────────────────────────────────────────────────────────────


def _places(system: str) -> list[int]:
    """Where new chats may stop being the same, in an agent's instructions: where they begin (the tools
    come before them in most models' templates), after its skills, where what it remembers comes, and
    at the day. Then where they end."""
    day = system.rfind(_DAY)
    day = len(system) if day < 0 else day
    skills = system.find(_SKILLS_END, 0, day)
    return [0, day if skills < 0 else skills + len(_SKILLS_END), day, len(system)]


@dataclass(frozen=True)
class Start:
    """What the new chats of one kind start with, and the server that reads it."""

    kind: str  # where the chats happen and whose they are, like "desktop@default"
    server: _Server
    tools: list
    system: str
    shape: dict
    folder: str  # a name for the one they work in: a project's may have instructions of its own
    rest: int = 0  # about how many tokens of the request's own come after it

    @property
    def model(self) -> str:
        return self.server.model

    def marks(self) -> list[str]:
        """A hash of the start up to each of its places, and of the engine, since only the build that
        kept a start can go on from it."""
        from hermes_cli.local_runtime.recovery import read_state

        engine = str(read_state().get("executable") or "")
        so_far = hashlib.sha256(f"{engine}\0{json.dumps(self.tools)}\0".encode())
        marks, at = [], 0
        for place in _places(self.system):
            so_far.update(self.system[at:place].encode())
            marks.append(so_far.hexdigest()[:12])
            at = place
        return marks


def start_of(agent: Any, request: dict) -> Start | None:
    """What a new chat starts with, from its first request to Hermes's own server; None for any other."""
    from agent.chat_completion_local import _managed_router
    from agent.surface_switch import runtime_host_value

    try:
        messages, model = request.get("messages") or [], str(request.get("model") or "")
        if [m.get("role") for m in messages] != ["system", "user"] or not isinstance(messages[0]["content"], str):
            return None
        # A helper's instructions are its task, and Hermes's own side jobs leave most of them out.
        if getattr(agent, "_delegate_depth", 0) or getattr(agent, "skip_context_files", False):
            return None
        root = _managed_router(getattr(agent, "base_url", None))
        if not root or not model:
            return None
        asked, system = {**request, **(request.get("extra_body") or {})}, messages[0]["content"]
        folder = runtime_host_value(system, "Current working directory")
        return Start(kind_of(agent.platform, _home(agent)), _Server(root, model), request.get("tools") or [],
                     system, {key: asked[key] for key in _SHAPE if asked.get(key) is not None},
                     folder=hashlib.sha256(folder.encode()).hexdigest()[:6],
                     rest=50 + len(str(messages[1].get("content"))) // 4)
    except Exception:
        logger.info("couldn't tell what a new chat starts with", exc_info=True)
        return None


def _home(agent: Any) -> Path:
    from agent.system_prompt import _agent_home
    from hermes_constants import get_hermes_home

    return Path(_agent_home(agent) or get_hermes_home())


def kind_of(platform: str | None, home: Path) -> str:
    """A name for the chats an agent has in one place: they all start the same way."""
    from hermes_constants import profile_name_for_home

    return f"{re.sub(r'[^A-Za-z0-9_-]', '-', platform or 'local')}@{profile_name_for_home(home) or 'default'}"


# ── What's kept of it ───────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Kept:
    """A start in a file. Its name says what it holds: the model's own slot file name, then the kind of
    chat and their folder, then a mark for each place."""

    path: Path
    kind: str
    folder: str
    marks: tuple[str, ...]

    def holds(self, marks: list[str]) -> tuple[int, bool]:
        """How many of a start's places this takes a chat past, and whether it's partway to the next."""
        past = 0
        for place, (mine, theirs) in enumerate(zip(self.marks, marks), 1):
            if mine == theirs:
                past = place
            elif mine != _NO_STOP:
                return past, mine == _PARTWAY + theirs
        return past, False

    def used(self) -> float:
        """When a chat last went on from it."""
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0


def _kept_starts(model: str) -> list[_Kept]:
    """The starts kept for a model, the last one used first."""
    name = slot_file(model)
    return _named(f"{name}.start.*.*.*") if name else []


def _named(pattern: str) -> list[_Kept]:
    kept = []
    for path in slots_dir().glob(pattern):
        _, _, _, kind, folder, marks = path.name.split(".")
        kept.append(_Kept(path, kind, folder, tuple(marks.split("-"))))
    return sorted(kept, key=_Kept.used, reverse=True)


def last_used(kind: str) -> float:
    """When a new chat of this kind last went on from a kept start, as a time; 0 if none did."""
    return max((kept.used() for kept in _named(f"*.slot.start.{kind}.*")), default=0.0)


def _best(model: str, marks: list[str]) -> _Kept | None:
    """The kept start that takes a new one furthest."""
    best = max(_kept_starts(model), key=lambda kept: kept.holds(marks), default=None)
    return best if best and best.holds(marks) > (0, False) else None


def is_kept(start: Start) -> bool:
    """Whether new chats can go on from all of it."""
    marks = start.marks()
    return any(kept.holds(marks)[0] == len(marks) for kept in _kept_starts(start.model))


def _keep(start: Start, marks: list[str]) -> _Kept | None:
    """Write what the model holds to a file, in place of what it makes useless."""
    folder, name = slots_dir(), slot_file(start.model)
    if name is None or shutil.disk_usage(folder).free < FREE_DISK:
        return None
    saving = folder / f"{name}.start.saving"
    new = _Kept(folder / f"{name}.start.{start.kind}.{start.folder}.{'-'.join(marks)}",
                start.kind, start.folder, tuple(marks))
    try:
        result = start.server.save(saving.name)
        saving.replace(new.path)
    except OSError as error:
        logger.info("couldn't keep what new chats start with: %s", error)
        saving.unlink(missing_ok=True)
        return None
    logger.info("kept the %s tokens %s chats start with", result.get("n_saved"), start.kind)
    others = [kept for kept in _kept_starts(start.model) if kept.path != new.path]
    for place, old in enumerate(others, 1):
        # Its chats go on from the new one from here on, unless one had other tools just now.
        replaced = (old.kind, old.folder) == (new.kind, new.folder) and (
            old.holds(marks) > (0, False) or time.time() - old.used() > TOOLS_GONE_S)
        if replaced or place >= KEEP:
            old.path.unlink(missing_ok=True)
    return new


def forget_gone_agents() -> None:
    """Delete what the chats of agents that are gone started with: it has what they remembered in it."""
    from hermes_cli.profiles import profile_exists

    for kept in _named("*.slot.start.*.*.*"):
        if not profile_exists(kept.kind.partition("@")[2]):
            kept.path.unlink(missing_ok=True)


# ── The model server ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Server:
    """Hermes's own llama.cpp, asked about one model."""

    root: tuple[str, str]  # its address and its key
    model: str

    def ask(self, route: str, body: dict, timeout_s: int = 600) -> dict:
        try:
            return _slot_post(*self.root)(route, {"model": self.model, **body}, timeout_s)
        except urllib.error.HTTPError as error:
            raise _Refused(error) from None

    def save(self, name: str) -> dict:
        """Write what the model holds to a file. Never loads a model."""
        return self.ask("/slots/0?action=save&autoload=false", {"filename": name}, 120)

    def restore(self, name: str) -> None:
        self.ask("/slots/0?action=restore", {"filename": name})

    def put_aside(self) -> None:
        """Have the server park the chat the model holds in memory, as it does when another chat comes
        up. Restoring a file writes over it without that."""
        self.ask("/completion", {"prompt": "x", "n_predict": 0})

    def is_free(self) -> bool:
        """Whether nobody is using the server: this model is idle, or not in memory yet, and no other is."""
        status = {model["id"]: model["status"]["value"] for model in managed_get_json(*self.root, "/models", 10)["data"]}
        mine = status.pop(self.model, None)
        if any(value in (*_RESIDENT, "loading") for value in status.values()):
            return False
        return mine not in _RESIDENT or not any(
            slot["is_processing"] for slot in managed_get_json(*self.root, f"/slots?{child_query(self.model)}", 10))

    def text_of(self, start: Start) -> tuple[str, list[int | None]]:
        """A start as the model reads it, and where each of its stops falls in it: None for a place that
        isn't worth one. Where it ends always is, as every new chat goes on from there."""
        text = self.ask("/apply-template", {
            "messages": [{"role": "system", "content": start.system}, {"role": "user", "content": _FIRST_MESSAGE}],
            "tools": start.tools, **start.shape})["prompt"]
        end = text.index(_FIRST_MESSAGE)
        system = text.find(start.system, 0, end)
        # A template that rewrites the instructions gets that one only.
        places = [0] * 3 if system < 0 else [system + place for place in _places(start.system)[:3]]
        stops: list[int | None] = []
        last = 0
        for place in places:
            worth = place - last >= _WORTH_A_STOP
            stops.append(place if worth else None)
            last = place if worth else last
        return text[:end], [*stops, end]

    def count(self, text: str) -> int:
        return len(self.ask("/tokenize", {"content": text, "add_special": True, "parse_special": True})["tokens"])

    def read(self, text: str, stopped: Callable[[], bool]) -> Iterator[dict]:
        """Have the model read ``text`` and write nothing. Says how far it is as it goes."""
        url = urlsplit(self.root[0])
        connection = http.client.HTTPConnection(url.hostname or "", url.port, timeout=900)
        connection.connect()
        wire, over, finished = connection.sock, threading.Event(), False

        def hang_up_when_stopped() -> None:
            # The model can take seconds from one line to the next. A shutdown wakes the reader at once.
            while not over.wait(0.3):
                if stopped():
                    with contextlib.suppress(OSError):
                        wire.shutdown(socket.SHUT_RDWR)
                    return

        threading.Thread(target=hang_up_when_stopped, daemon=True, name="head-start-stop").start()
        try:
            connection.request("POST", "/completion", json.dumps({
                "model": self.model, "prompt": text, "n_predict": 0, "cache_prompt": True,
                "stream": True, "return_progress": True,
            }), {"Authorization": f"Bearer {self.root[1]}", "Content-Type": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise OSError(f"the model server answered {response.status}: {response.read(300)!r}")
            for line in response:
                if not line.startswith(b"data: {"):
                    continue
                event = json.loads(line[6:])
                if "error" in event:
                    raise OSError(f"the model server gave up: {event['error']}")
                if event.get("prompt_progress"):
                    yield event["prompt_progress"]
                finished = finished or bool(event.get("stop"))
            if not finished:
                raise OSError("the model server hung up")
        except (OSError, ValueError, http.client.HTTPException):
            if stopped():
                raise _Interrupted from None
            raise
        finally:
            over.set()
            connection.close()


# ── Reading ─────────────────────────────────────────────────────────────────────────────────────


class Reading:
    """A start being read: how far it is, and a way to stop it."""

    def __init__(self, start: Start, ahead: bool = False):
        self.kind, self.marks = start.kind, start.marks()
        self.ahead = ahead  # nobody was waiting for it when it began
        self.stop, self.over = threading.Event(), threading.Event()
        self.total = 0
        self.steps: list[tuple[int, float]] = []  # how many tokens it got to, and when

    def tell(self, seen: Callable[[dict], None], rest: int) -> None:
        """Say how far it is the way llama.cpp does for a request of its own."""
        for done, _ in self.steps[-1:]:
            seen({"processed": done, "total": self.total + rest})

    def so_far(self) -> list[list[float]]:
        """Each percent it got to, and how many seconds ago."""
        now = time.monotonic()
        return [[round(100 * done / self.total, 1), round(now - at, 1)] for done, at in self.steps]


class _Model:
    """What goes on with one model."""

    def __init__(self) -> None:
        self.turn = threading.Lock()  # held by whoever may change what it holds
        self.reading: Reading | None = None
        self.speed = 0.0  # tokens it reads a second


_models: dict[str, _Model] = {}
_needed = time.monotonic()  # when a request last needed a model


def _model(name: str) -> _Model:
    return _models.setdefault(name, _Model())


def _readings() -> list[Reading]:
    return [model.reading for model in list(_models.values()) if model.reading is not None]


def reading(kind: str) -> Reading | None:
    """The reading under way for a kind of chat, if there is one."""
    return next((now for now in _readings() if now.kind == kind), None)


def last_needed() -> float:
    """When a request last needed a model of this machine's, on the monotonic clock."""
    return _needed


def is_quick(start: Start) -> bool:
    """Whether this model is known to read a start in no time (about 3.5 characters a token)."""
    size = len(start.system) + len(json.dumps(start.tools))
    return size / 3.5 < SLOW_S * _model(start.model).speed


def _read(start: Start, now: Reading, *, stopped: Callable[[], bool],
          seen: Callable[[dict], None] = lambda _: None, put_aside: bool = False) -> _Kept | None:
    """Bring back what's kept of a start, read the rest, and keep that."""
    server, model, kept, have = start.server, _model(start.model), _best(start.model, now.marks), 0
    if kept is not None:
        if put_aside:
            server.put_aside()
        try:
            server.restore(kept.path.name)
            have, _ = kept.holds(now.marks)
        except _Refused as refused:
            # It isn't the file: the model didn't load, or was moved to the processor meanwhile.
            if refused.code != 400 or str(refused).endswith("is not running"):
                raise
            logger.info("couldn't bring back what new chats start with, so reading it again: %s", refused)
            kept.path.unlink(missing_ok=True)
            kept = None
    text, stops = server.text_of(start)
    total = now.total = server.count(text)
    now.steps = []
    names = [_NO_STOP if stop is None else mark for stop, mark in zip(stops, now.marks)]
    behind = [i for i, stop in enumerate(stops) if stop is not None and i < have]
    left = [i for i, stop in enumerate(stops) if stop is not None and i >= have]
    sure = server.count(text[:stops[behind[-1]]]) if behind else 0
    if total - sure < _WORTH_A_SAVE and not now.ahead:
        left = []
    new = fresh = 0  # tokens read since the last save, and in the stretch under way
    # With nothing left to read, the last stop is read again: it takes no time, and shows that it's there.
    for index in left or behind[-1:]:
        new, fresh = new + fresh, 0
        try:
            with contextlib.closing(server.read(text[:stops[index]], stopped)) as progress:
                for at in progress:
                    if at["cache"] < 0.9 * sure:
                        raise _SomethingElse
                    fresh, took = at["processed"] - at["cache"], at["time_ms"] / 1000
                    if fresh >= 256 and took:
                        model.speed = fresh / took
                        if total < SLOW_S * model.speed:
                            raise _Quick
                    now.steps.append((at["processed"], time.monotonic()))
                    now.tell(seen, start.rest)
        except _SomethingElse:
            # Like a template that writes the day above the tools. Read it all, as if nothing was kept.
            logger.info("what new chats start with changed in a way its name doesn't show; reading it again")
            kept.path.unlink(missing_ok=True)
            return _read(start, now, stopped=stopped, seen=seen)
        except _Interrupted:
            if new + fresh >= _WORTH_A_SAVE:
                _keep(start, [*names[:index], _PARTWAY + now.marks[index]])
            raise
        sure = 0  # what's in memory from here on can only have been read now
    return (_keep(start, names) if new + fresh >= (1 if now.ahead else _WORTH_A_SAVE) else None) or kept


@contextlib.contextmanager
def turn(agent: Any, request: dict, seen: Callable[[dict], None], stopped: Callable[[], bool]) -> Iterator[Start | None]:
    """Until the model is reading this request, nobody else changes what it holds. Gives what the chat
    starts with when it's a new one, for ``get_ready``. ``seen`` hears how far the one before it is, and
    InterruptedError says that the person stopped waiting."""
    from agent.chat_completion_local import _managed_router

    if not _managed_router(getattr(agent, "base_url", None)):
        yield None
        return
    start, name = start_of(agent, request), str(request.get("model") or "")
    make_way(start, seen, stopped)
    model = _model(name)
    rest = start.rest if start else 0
    _wait(lambda patience: model.turn.acquire(timeout=patience), stopped,
          lambda: model.reading and model.reading.tell(seen, rest))
    try:
        yield start
        # A chat that was kept before this request isn't what the model holds any more.
        if last_chat := slot_file(name):
            (slots_dir() / last_chat).unlink(missing_ok=True)
    finally:
        model.turn.release()


def get_ready(start: Start | None, seen: Callable[[dict], None], stopped: Callable[[], bool]) -> str | None:
    """Before a new chat's first request, in its turn: have the model at the end of what new chats start
    with. ``seen`` hears how far it is. Returns what the server said when it refused, which may be that
    the model didn't load. Short of that, the caller sends its request either way."""
    if start is None or is_quick(start):
        return None
    model = _model(start.model)
    try:
        model.reading = Reading(start)
        kept = _read(start, model.reading, stopped=stopped, seen=seen, put_aside=True)
        if kept is not None:
            kept.path.touch()
    except (_Interrupted, _Quick):
        pass
    except _Refused as refused:
        logger.info("a new chat reads its start as it goes: %s", refused)
        return str(refused)
    except Exception:
        logger.info("a new chat reads its start as it goes", exc_info=True)
    finally:
        model.reading = None
    return None


# ── While nobody is waiting ─────────────────────────────────────────────────────────────────────


def read_ahead(start: Start) -> bool:
    """Read a start before anyone waits for it, and leave the model holding what it held. False when
    someone needs the model: there's more to read later."""
    global _needed
    model = _model(start.model)
    if is_quick(start) or is_kept(start):
        return True
    if not model.turn.acquire(blocking=False):
        return False
    now, used = Reading(start, ahead=True), last_used(start.kind)
    try:
        model.reading = now  # from here on, a request has it make way
        if time.monotonic() - _needed < PAUSE_S:
            return False
        if not start.server.is_free():
            _needed = time.monotonic()
            return False
        kept = _read_anywhere(start, now)
        if kept is not None and used:
            os.utime(kept.path, (used, used))  # no chat has used it yet
        return True
    except _Quick:
        return True
    except _Interrupted:
        return False
    finally:
        model.reading = None
        now.over.set()
        model.turn.release()


def _read_anywhere(start: Start, now: Reading) -> _Kept | None:
    """Read a start ahead, on the processor if the chip can't load the model, as a chat would."""
    from agent.chat_completion_local import load_anywhere

    def read(check: Callable[[str], None]) -> _Kept | None:
        try:
            with _put_back(start.server):
                return _read(start, now, stopped=now.stop.is_set)
        except _Refused as refused:
            check(str(refused))
            raise

    return load_anywhere(SimpleNamespace(base_url=start.server.root[0]), start.model, read)


@contextlib.contextmanager
def _put_back(server: _Server) -> Iterator[None]:
    """Give the model back the chat it holds now, or held when it last left memory."""
    aside = slots_dir() / f"{slot_file(server.model)}.start.aside"
    try:
        try:
            held = server.save(aside.name).get("n_saved")
        except _Refused:  # the model isn't in memory
            held = 0
        try:
            yield
        finally:
            if held:
                server.restore(aside.name)
            else:
                restore_slot(*server.root, server.model)
    finally:
        aside.unlink(missing_ok=True)


def make_way(start: Start | None = None, seen: Callable[[dict], None] = lambda _: None,
             stopped: Callable[[], bool] = lambda: False) -> None:
    """Someone needs a model: stop reading ahead, and wait until the chat from before is back. A new chat
    that needs the very start being read waits for that instead. InterruptedError says that the person
    stopped waiting."""
    global _needed
    _needed = time.monotonic()
    marks = start.marks() if start else None
    for now in [now for now in _readings() if now.ahead]:
        if now.marks == marks:
            _wait(now.over.wait, stopped, lambda: now.tell(seen, start.rest))
        else:
            now.stop.set()
            _wait(now.over.wait, stopped)


def _wait(free: Callable[[float], bool], stopped: Callable[[], bool], tell: Callable[[], None] = lambda: None) -> None:
    """Until ``free``, which gets how long it may take to answer. Says how far it is meanwhile."""
    patience = 0.0
    while not free(patience):
        if stopped():
            raise InterruptedError("stopped before the model was free")
        tell()
        patience = 0.5
