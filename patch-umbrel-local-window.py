#!/usr/bin/env python3
"""Let a local model's chats each have the whole window, and keep the chats it parks in the RAM that's free.

Hermes's local runtime serves models through llama.cpp's router, with the --ctx-size Hermes planned
for the memory there is (often 64K, where the model was trained for 262,144). Hermes reads that
window from the router since v1.0.1 (upstream's fix for
https://github.com/NousResearch/hermes-agent/issues/155853), so the agent plans against the window
the model really has. Three things are still left to this image:

1. agent/model_metadata_cache.py (agent/model_metadata.py before Hermes 1.0.8),
   parse_context_limit_from_error: read llama.cpp's overflow wording,
   "request (68920 tokens) exceeds the available context size (65536 tokens)", so if the window
   ever shrinks under a live chat (a re-plan while the model was idle), the agent takes the real
   limit and summarizes instead of retrying against the old one.
2. hermes_cli/local_runtime/presets.py: every model runs with one slot (--parallel 1). Upstream
   leaves llama.cpp's default of four slots sharing one KV cache the size of the window, so a
   routine, a messaging chat and the open chat running at once share that window between them,
   and one fails with "failed to find free space in the KV cache" while another generates. With
   one slot each request gets the whole window and the others wait their turn; llama.cpp's prompt
   cache brings a waiting chat's context back. Upstream already runs its DFlash drafts this way.
3. hermes_cli/local_runtime/presets.py: on Linux, size that prompt cache (--cache-ram) to the
   memory that's free. llama.cpp keeps the chats it switched away from in RAM, up to 8 GiB
   whatever is free, and Hermes sizes it only on Windows, so on a machine short on memory the
   parked chats grow until the kernel kills the server. They now get half of the RAM left beside
   the model, and never less than 1 GiB: its estimate of a model on a CPU runs gigabytes over
   what llama.cpp holds, so a tight machine would otherwise get no cache. 1 GiB, not the 512 MiB
   Hermes keeps on Windows: with one slot, the title Hermes asks for after a reply parks the
   chat, and the next message parks the title. A Qwen3.5 4B chat of 13K tokens is 421 MiB in the
   cache and its title 155 MiB, so 512 MiB pushed the chat out and every message read it all
   again (minutes on a CPU or integrated graphics).

Carried until upstream reads llama.cpp's overflow wording and sizes the router's slots and Linux's
prompt cache itself (related: https://github.com/NousResearch/hermes-agent/issues/108596); then drop
this file and its COPY and RUN lines in the Dockerfile. Check on every Hermes bump: a failed apply
here ("anchor not found") means upstream changed this code, maybe to fix it. Check the release
notes even when this applies cleanly: a fix made elsewhere could leave these lines as they are.
"""

from pathlib import Path
import os


METADATA_PATH = Path(
    os.environ.get("HERMES_MODEL_METADATA_PATH", "/opt/hermes/agent/model_metadata_cache.py")
)
PRESETS_PATH = Path(
    os.environ.get("HERMES_PRESETS_PATH", "/opt/hermes/hermes_cli/local_runtime/presets.py")
)
HARDWARE_PATH = Path(
    os.environ.get("HERMES_HARDWARE_PATH", "/opt/hermes/hermes_cli/local_runtime/hardware.py")
)

# 1. llama.cpp's overflow error names the window. Its wording has no throughput or output words, so
# it takes the parser's ordinary branch.
LIMIT_PATTERNS = """    else:
        patterns = (
"""
LIMIT_PATTERNS_LLAMACPP = """    else:
        patterns = (
            r'available context size\\s*\\((\\d{4,})',  # llama.cpp: "exceeds the available context size (65536 tokens)" (Umbrel patch)
"""

# 2. One slot per model.
PRESET_KEYS = """    keys["model"] = str(gguf)
"""
PRESET_KEYS_ONE_SLOT = """    keys["model"] = str(gguf)
    # One request at a time gets the whole window; the router's default is four slots sharing it.
    # (Umbrel patch)
    keys["parallel"] = "1"
"""

# 3. The prompt cache sized to the RAM that's free, on Linux.
PRESET_DEF = """def preset_for_model(gguf: Path, budget: HardwareBudget,
"""
PRESET_DEF_CACHE_HELPER = '''_LINUX_PROMPT_CACHE_MIN = 1 << 30


def _prompt_cache_beside(model_ram_bytes: int, residents: int) -> int | None:
    """Linux: room for llama.cpp's prompt cache (the chats it switched away from) beside a model
    that holds ``model_ram_bytes`` of RAM, or None where Hermes's own sizing or the engine default
    applies. (Umbrel patch)

    llama.cpp's default is 8 GiB whatever is free, and Hermes sizes it only on Windows, so on a
    machine short on memory the parked chats grow until the kernel kills the server. They get half
    of the RAM left free beside the model, shared by the models the router may hold at once; the
    other half stays free for everything else. Never less than 1 GiB: Hermes's estimate of a
    model on a CPU runs gigabytes over what llama.cpp holds (4.3 GiB for Qwen3.5 0.8B at 64K,
    where llama.cpp holds 1.3), so a tight machine would lose the cache, and every chat switch
    would read the whole chat again. And a chat has to fit beside the title Hermes asks the same
    model for after a reply: a Qwen3.5 4B chat of 13K tokens is 421 MiB in the cache and its title
    155 MiB, so Hermes's smallest, 512 MiB, pushed the chat out before its next message.
    """
    import sys

    from hermes_cli.local_runtime.hardware import _PROMPT_CACHE_MAX, _ram_bytes

    if not sys.platform.startswith("linux"):
        return None
    free = _ram_bytes()[1]
    if free <= 0:
        return None
    share = max(0, free - model_ram_bytes) // 2 // max(1, residents)
    return min(_PROMPT_CACHE_MAX, max(_LINUX_PROMPT_CACHE_MIN, share))


def preset_for_model(gguf: Path, budget: HardwareBudget,
'''
PRESET_CACHE = """    cache = prompt_cache_bytes(live, footprint_bytes(plan.profile, decision.window,
                                                     overhead_bytes=plan.overhead_bytes), residents)
"""
PRESET_CACHE_LINUX = """    model_bytes = footprint_bytes(plan.profile, decision.window, overhead_bytes=plan.overhead_bytes)
    cache = prompt_cache_bytes(live, model_bytes, residents)
    if cache is None:
        # Elsewhere llama.cpp keeps up to 8 GiB of parked chats, whatever is free. The model's RAM:
        # all of it on a CPU or integrated graphics, what doesn't fit on a graphics card otherwise.
        # (Umbrel patch)
        in_ram = model_bytes if budget.uma else decision.spill_bytes + (
            0 if decision.kv_on_gpu else ctx_bytes(plan.profile, decision.window))
        cache = _prompt_cache_beside(in_ram, residents)
"""
# What the cache helper reads from hardware.py.
HARDWARE_NAMES = ("_PROMPT_CACHE_MAX = ", "def _ram_bytes() -> tuple[int, int]:")


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(
            f"Expected upstream {what} anchor not found exactly once: upstream changed this code. "
            "Check Hermes's release notes for what it fixed (see this file's docstring), "
            "and drop or update patch-umbrel-local-window.py."
        )
    return text.replace(old, new)


def main() -> None:
    text = METADATA_PATH.read_text(encoding="utf-8")
    text = replace_once(text, LIMIT_PATTERNS, LIMIT_PATTERNS_LLAMACPP, "context limit patterns")
    METADATA_PATH.write_text(text, encoding="utf-8")

    hardware = HARDWARE_PATH.read_text(encoding="utf-8")
    for name in HARDWARE_NAMES:
        if name not in hardware:
            raise RuntimeError(f"hardware.py has no {name!r}: upstream changed it. Check what "
                               "it sizes now and update patch-umbrel-local-window.py.")
    text = PRESETS_PATH.read_text(encoding="utf-8")
    text = replace_once(text, PRESET_KEYS, PRESET_KEYS_ONE_SLOT, "preset model key")
    text = replace_once(text, PRESET_DEF, PRESET_DEF_CACHE_HELPER, "preset function")
    text = replace_once(text, PRESET_CACHE, PRESET_CACHE_LINUX, "preset prompt cache")
    PRESETS_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
