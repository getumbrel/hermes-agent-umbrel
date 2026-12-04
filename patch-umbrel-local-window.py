#!/usr/bin/env python3
"""Give the agent the context window its local model really runs with.

Hermes's local runtime serves models through llama.cpp's router. The router's model list reports
each model's trained window ("context_length": 262144 for Qwen 3.5), while the model runs with the
smaller --ctx-size Hermes planned for the memory there is (often 64K). Hermes reads that list and
means to correct it from llama.cpp's /props, but the router answers /props for itself with an
n_ctx of 0, so the correction never runs, whether the model is loaded or not. The agent then plans
against 262,144 tokens: summarizing a long chat and growing the window both wait until about 196K,
and the server refuses every request past 64K ("exceeds the available context size"). Pinning
model.context_length doesn't help either, because the pin is dropped when the runtime's address
moves, and model_overrides only match the provider id "custom".

Four changes:

1. agent/model_metadata.py, _apply_llamacpp_props: a router answers n_ctx 0 for itself, so read
   each of its models instead: a loaded one's n_ctx from /props?model=…&autoload=false (as
   upstream already meant to), and one that isn't loaded (the router loads on demand and unloads
   when idle) from the --ctx-size the router launches it with (its /models status.args). A
   single-model llama-server is read as before. Compression, growth and the context meter then
   work from the window the model really has.
2. agent/model_metadata.py, parse_context_limit_from_error: read llama.cpp's overflow wording,
   "request (68920 tokens) exceeds the available context size (65536 tokens)", so if the window
   ever shrinks under a live chat (a re-plan while the model was idle), the agent takes the real
   limit and summarizes instead of retrying against the old one.
3. hermes_cli/local_runtime/presets.py: every model runs with one slot (--parallel 1). Upstream
   leaves llama.cpp's default of four slots sharing one KV cache the size of the window, so a
   routine, a messaging chat and the open chat running at once share that window between them,
   and one fails with "failed to find free space in the KV cache" while another generates. With
   one slot each request gets the whole window and the others wait their turn; llama.cpp's prompt
   cache brings a waiting chat's context back. Upstream already runs its DFlash drafts this way.
4. hermes_cli/local_runtime/presets.py: on Linux, size that prompt cache (--cache-ram) to the
   memory that's free. llama.cpp keeps the chats it switched away from in RAM, up to 8 GiB
   whatever is free, and Hermes sizes it only on Windows, so on a machine short on memory the
   parked chats grow until the kernel kills the server. They now get half of the RAM left beside
   the model, and never less than 1 GiB: its estimate of a model on a CPU runs gigabytes over
   what llama.cpp holds, so a tight machine would otherwise get no cache. 1 GiB, not the 512 MiB
   Hermes keeps on Windows: with one slot, the title Hermes asks for after a reply parks the
   chat, and the next message parks the title. A Qwen3.5 4B chat of 13K tokens is 421 MiB in the
   cache and its title 155 MiB, so 512 MiB pushed the chat out and every message read it all
   again (minutes on a CPU or integrated graphics).

Carried until upstream Hermes ships its own fix; then drop this file and its COPY and RUN lines in
the Dockerfile. Upstream issue: https://github.com/NousResearch/hermes-agent/issues/155853 (and its
duplicate #162317). The slots and cache changes go with it unless upstream sizes the router's
slots and Linux's prompt cache itself (related: https://github.com/NousResearch/hermes-agent/issues/108596).
Check on every Hermes bump: a failed apply here ("anchor not found") means upstream changed this
code, maybe to fix it. Check the issue and the release notes even when this applies cleanly: a fix
made elsewhere could leave these lines as they are. To see whether a release still has the bug,
point it at a llama.cpp router whose model runs below its trained window: the router's /models
says "context_length": 262144, and agent.model_metadata.get_model_context_length should answer the
--ctx-size instead.
"""

from pathlib import Path
import os


METADATA_PATH = Path(
    os.environ.get("HERMES_MODEL_METADATA_PATH", "/opt/hermes/agent/model_metadata.py")
)
PRESETS_PATH = Path(
    os.environ.get("HERMES_PRESETS_PATH", "/opt/hermes/hermes_cli/local_runtime/presets.py")
)
HARDWARE_PATH = Path(
    os.environ.get("HERMES_HARDWARE_PATH", "/opt/hermes/hermes_cli/local_runtime/hardware.py")
)

# 1. A router's models at the window they run with.
ROUTER_PROPS = """        if n_ctx and model_alias and model_alias in cache:
            cache[model_alias]["context_length"] = n_ctx
        return
"""
ROUTER_PROPS_FALLTHROUGH = """        if n_ctx and model_alias and model_alias in cache:
            cache[model_alias]["context_length"] = n_ctx
        if n_ctx:
            return
        # A router answers for itself with n_ctx 0: read each of its models below. (Umbrel patch)
"""
ROUTER_CHILDREN = """        if not child_id or child_id not in cache or (child.get("status") or {}).get("value") not in ("loaded", "ready"):
            continue
        pr = _props({"model": child_id, "autoload": "false"})  # it may have unloaded since /models
        child_ctx = _n_ctx(pr.json()) if not pr.is_error else None
        if child_ctx:
"""
ROUTER_CHILDREN_LAUNCH = """        if not child_id or child_id not in cache:
            continue
        status = child.get("status") if isinstance(child.get("status"), dict) else {}
        child_ctx = None
        if status.get("value") in ("loaded", "ready"):
            pr = _props({"model": child_id, "autoload": "false"})  # it may have unloaded since /models
            child_ctx = _n_ctx(pr.json()) if not pr.is_error else None
        if not child_ctx:
            # Not loaded: the router loads it on demand with these args. (Umbrel patch)
            args = [str(a) for a in status.get("args") or []] if isinstance(status.get("args"), list) else []
            child_ctx = next((int(v) for f, v in zip(args, args[1:])
                              if f in ("--ctx-size", "-c") and v.isdigit() and int(v) > 0), None)
        if child_ctx:
"""

# 2. llama.cpp's overflow error names the window.
LIMIT_PATTERNS = """    patterns = (
"""
LIMIT_PATTERNS_LLAMACPP = """    patterns = (
        r'available context size\\s*\\((\\d{4,})',  # llama.cpp: "exceeds the available context size (65536 tokens)" (Umbrel patch)
"""

# 3. One slot per model.
PRESET_KEYS = """    keys["model"] = str(gguf)
"""
PRESET_KEYS_ONE_SLOT = """    keys["model"] = str(gguf)
    # One request at a time gets the whole window; the router's default is four slots sharing it.
    # (Umbrel patch)
    keys["parallel"] = "1"
"""

# 4. The prompt cache sized to the RAM that's free, on Linux.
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
            "Check whether https://github.com/NousResearch/hermes-agent/issues/155853 is fixed, "
            "and drop or update patch-umbrel-local-window.py."
        )
    return text.replace(old, new)


def main() -> None:
    text = METADATA_PATH.read_text(encoding="utf-8")
    text = replace_once(text, ROUTER_PROPS, ROUTER_PROPS_FALLTHROUGH, "llama.cpp router props")
    text = replace_once(text, ROUTER_CHILDREN, ROUTER_CHILDREN_LAUNCH, "llama.cpp router children")
    text = replace_once(text, LIMIT_PATTERNS, LIMIT_PATTERNS_LLAMACPP, "context limit patterns")
    METADATA_PATH.write_text(text, encoding="utf-8")

    hardware = HARDWARE_PATH.read_text(encoding="utf-8")
    for name in HARDWARE_NAMES:
        if name not in hardware:
            raise RuntimeError(f"hardware.py has no {name!r}: upstream changed it. Check "
                               "https://github.com/NousResearch/hermes-agent/issues/155853 "
                               "and update patch-umbrel-local-window.py.")
    text = PRESETS_PATH.read_text(encoding="utf-8")
    text = replace_once(text, PRESET_KEYS, PRESET_KEYS_ONE_SLOT, "preset model key")
    text = replace_once(text, PRESET_DEF, PRESET_DEF_CACHE_HELPER, "preset function")
    text = replace_once(text, PRESET_CACHE, PRESET_CACHE_LINUX, "preset prompt cache")
    PRESETS_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
