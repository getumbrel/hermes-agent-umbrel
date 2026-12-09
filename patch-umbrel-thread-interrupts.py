#!/usr/bin/env python3
"""Keep a stop for the thread it was meant for, not for the next thread that gets its number.

Hermes stops a tool by its thread: `set_interrupt(True, tid)` puts the thread's ident in a set, and
every tool polls `is_interrupted()` for its own ident (tools/context.py). A bit set for a thread
that then ends stays in the set, and Python hands that ident to the next thread started (glibc
reuses the ended thread's stack). That thread starts out stopped. Each tool call runs on a new
worker thread that clears its bit when it finishes, not when it starts, so the first call that
inherits it fails at once: an app's "MCP call interrupted: user sent a new message", a command
killed as it starts. Seconds or hours later, in any agent's chat.

One way in: a routine removed while it runs. The scheduler stops the run's agent when it notices
(`_abort_if_fire_claim_lost`, cron/scheduler.py), also once the run is already over, aiming at the
thread it ran on, and that thread ends with the bit set.

One change, in tools/context.py: an interrupt notes the thread it is for. A thread that has ended
gets none, and a bit whose thread has ended is dropped when it is next read, so it never reaches
the thread that has its ident now.

Carried until upstream Hermes ships its own fix; then drop this file, its COPY and RUN lines in the
Dockerfile, and tests/test_umbrel_thread_interrupts.py.
On a Hermes bump, a failed apply here ("anchor not found") is the signal to check whether upstream
changed or fixed this. Check its release notes even when this applies cleanly: a fix made elsewhere
could leave these lines as they are.
"""

from pathlib import Path
import os


CONTEXT_PATH = Path(os.environ.get("HERMES_TOOLS_CONTEXT_PATH", "/opt/hermes/tools/context.py"))

STORE = """_interrupt_reasons: dict[int, str] = {}
"""
STORE_WITH_THREADS = """_interrupt_reasons: dict[int, str] = {}
# The thread each bit was set for (umbrel: patch-umbrel-thread-interrupts): an ended thread's ident
# goes to the next thread started, which must not start out stopped.
_interrupt_threads: dict[int, threading.Thread] = {}
"""

SET_DEF = """def set_interrupt(active: bool, thread_id: int | None = None, *, reason: str | None = None) -> None:
"""
HELPERS_THEN_SET_DEF = """def _thread_for(tid: int) -> threading.Thread | None:
    \"\"\"The running thread whose ident is *tid*, or None once it has ended (umbrel: patch-umbrel-thread-interrupts).\"\"\"
    current = threading.current_thread()
    if current.ident == tid:
        return current
    return next((thread for thread in threading.enumerate() if thread.ident == tid), None)


def _held(tid: int) -> bool:
    \"\"\"Whether *tid*'s bit is set for the thread that has that ident now; call under ``_lock``. A bit
    left by a thread that has since ended is dropped here (umbrel: patch-umbrel-thread-interrupts).\"\"\"
    if tid not in _interrupted_threads:
        return False
    thread = _interrupt_threads.get(tid)
    try:
        if thread is None or thread.is_alive():
            return True
    except RuntimeError:  # a thread Python didn't start answers this way once it has ended
        pass
    _interrupted_threads.discard(tid)
    _interrupt_reasons.pop(tid, None)
    _interrupt_threads.pop(tid, None)
    _yield_threads.discard(tid)
    return False


def set_interrupt(active: bool, thread_id: int | None = None, *, reason: str | None = None) -> None:
"""

SET = """    tid = thread_id if thread_id is not None else threading.current_thread().ident
    if tid is None:
        return
    with _lock:
        (_interrupted_threads.add if active else _interrupted_threads.discard)(tid)
"""
SET_FOR_ITS_THREAD = """    tid = thread_id if thread_id is not None else threading.current_thread().ident
    if tid is None:
        return
    # A stop is for a thread, not its ident: one that has ended has nothing to stop, and the next
    # thread started gets its ident (umbrel: patch-umbrel-thread-interrupts).
    thread = _thread_for(tid) if active else None
    if active and thread is None:
        return
    with _lock:
        (_interrupted_threads.add if active else _interrupted_threads.discard)(tid)
        if active:
            _interrupt_threads[tid] = thread
        else:
            _interrupt_threads.pop(tid, None)
"""

READ = """    if thread_id is None:
        return False
    with _lock:
        return thread_id in _interrupted_threads
"""
READ_FOR_ITS_THREAD = """    if thread_id is None:
        return False
    with _lock:
        return _held(thread_id)
"""

RUN_IF = """    with _lock:
        if tid in _interrupted_threads:
            return False
        callback()
"""
RUN_IF_FOR_ITS_THREAD = """    with _lock:
        if _held(tid):
            return False
        callback()
"""

REASON = """    with _lock:
        return _interrupt_reasons.get(threading.current_thread().ident)
"""
REASON_FOR_ITS_THREAD = """    tid = threading.current_thread().ident
    with _lock:
        return _interrupt_reasons.get(tid) if _held(tid) else None
"""


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(f"Expected upstream {what} anchor not found exactly once")
    return text.replace(old, new)


def main() -> None:
    text = CONTEXT_PATH.read_text(encoding="utf-8")
    text = replace_once(text, STORE, STORE_WITH_THREADS, "interrupt store")
    text = replace_once(text, SET_DEF, HELPERS_THEN_SET_DEF, "set_interrupt definition")
    text = replace_once(text, SET, SET_FOR_ITS_THREAD, "set_interrupt")
    text = replace_once(text, READ, READ_FOR_ITS_THREAD, "is_thread_interrupted")
    text = replace_once(text, RUN_IF, RUN_IF_FOR_ITS_THREAD, "run_if_not_interrupted")
    text = replace_once(text, REASON, REASON_FOR_ITS_THREAD, "get_interrupt_reason")
    CONTEXT_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
