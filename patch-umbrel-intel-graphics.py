"""Keep each GPU job short on Intel's integrated graphics, so a local model reads correctly.

Intel's graphics driver (i915; umbrelOS builds it with CONFIG_DRM_I915_REQUEST_TIMEOUT=20000) cuts
off any GPU job that runs past 20 seconds, and llama.cpp's Vulkan backend carries on with the
half-done work without an error. Past a few thousand tokens the model then reads garbage and
answers "!#!#!#" or "This This This", and the kernel logs "Fence expiration time out" every 20 s.

A job is one micro-batch (--ubatch-size) of the prompt, and its work grows with the micro-batch
times the tokens already read. Hermes reads 2048 tokens a job, which on an Intel N150 breaks from
the second job. Measured on the N150 with Qwen3.5 4B: 2048 breaks at once, 512 by about 4K tokens,
256 past about 15K, and 128 held through 30K. Capping llama.cpp's nodes per submission changed
nothing; serializing submissions fixed 512 but cost a fifth of the writing speed. Smaller
micro-batches cost nothing: 256 and 128 read 13K tokens at the same 20.5 tokens a second as 2048,
and every size wrote at the same 4.6.

hermes_cli/local_runtime/presets.py: on Intel's integrated graphics, the micro-batch shrinks as
the window grows, to about 2M token pairs a job at the full window (half of what 128 held at 30K),
never below 32: 64K gets 32, 32K gets 64, 16K gets 128. Discrete Intel cards and other GPUs keep
Hermes's own.

The same file holds the window to 64K there, and prices models at it. A job's work grows with the
window too, so past 64K even 32 tokens a job leaves the margin measured above, and a 262K window
(which a 16 GB Umbrel Home was given) holds several GB for a conversation Intel's graphics would
take hours to read. At 64K the agent compresses older turns instead of growing the window.

Carried until upstream Hermes or llama.cpp bounds a job's time on Intel graphics; then drop this
file and its COPY and RUN lines in the Dockerfile. Check on every Hermes bump: a failed apply here
("anchor not found") means upstream changed this code.
"""

from pathlib import Path
import os


PRESETS_PATH = Path(
    os.environ.get("HERMES_PRESETS_PATH", "/opt/hermes/hermes_cli/local_runtime/presets.py")
)

HELPER_ANCHOR = """def preset_for_model(gguf: Path, budget: HardwareBudget,
"""
HELPER = '''# About 2M token pairs a GPU job, half of what held on an Intel N150 (128 tokens a job at 30K).
_INTEL_IGPU_JOB_PAIRS = 1 << 21
_INTEL_IGPU_MIN_UBATCH = 32
# The widest window whose jobs stay that short at the smallest micro-batch.
_INTEL_IGPU_MAX_WINDOW = _INTEL_IGPU_JOB_PAIRS // _INTEL_IGPU_MIN_UBATCH


def _on_intel_igpu(budget: HardwareBudget) -> bool:
    from hermes_platform.host.facts import gpu_class

    return budget.uma and gpu_class() == "intel"


def _intel_igpu_window(budget: HardwareBudget, window: int) -> int | None:
    """The widest window Intel's integrated graphics read correctly, where ``window`` is wider;
    None anywhere else. (Umbrel patch; see patch-umbrel-intel-graphics.py)"""
    if window > _INTEL_IGPU_MAX_WINDOW and _on_intel_igpu(budget):
        return _INTEL_IGPU_MAX_WINDOW
    return None


def _intel_igpu_ubatch(budget: HardwareBudget, window: int, ubatch: int) -> int | None:
    """The micro-batch that keeps every GPU job at ``window`` under the 20 s Intel's driver allows,
    on Intel's integrated graphics; None anywhere else, or where ``ubatch`` already does.
    (Umbrel patch; see patch-umbrel-intel-graphics.py)"""
    if window <= 0 or not _on_intel_igpu(budget):
        return None
    fits = max(_INTEL_IGPU_MIN_UBATCH, _INTEL_IGPU_JOB_PAIRS // window)
    fits = 1 << (fits.bit_length() - 1)  # a power of two, as llama.cpp's kernels like
    return fits if fits < ubatch else None


'''

PRESET_DFLASH = """    if dflash is not None:
        plan, decision = dflash, dflash.decision
"""
PRESET_WINDOW_DFLASH = """    if dflash is not None:
        plan, decision = dflash, dflash.decision
    # Past 64K, Intel's integrated graphics can't read in jobs short enough for their driver; at
    # 64K the agent compresses instead of growing. (Umbrel patch)
    window = _intel_igpu_window(budget, decision.window)
    if window is not None:
        decision = replace(decision, window=window)
"""

FOOTPRINT_PRICE = """    price = footprint_bytes(plan.profile, plan.decision.window, overhead_bytes=plan.overhead_bytes)
    # Where the engine loads the draft, the preset runs it in place of MTP: the model holds the
    # larger of the two launches, never both.
    dflash = None if plan.decision.spilled else _dflash_plan(
        entry, profile, budget, None, fixed_overhead=fixed_overhead, requested_window=requested,
        engine_tag=engine_tag, window_without=plan.decision.window)
    if dflash is not None:
        price = max(price, footprint_bytes(dflash.profile, dflash.decision.window,
                                           overhead_bytes=dflash.overhead_bytes))
"""
FOOTPRINT_PRICE_WINDOW = """    # Priced at the window preset_for_model grants, which Intel's integrated graphics hold to 64K.
    # (Umbrel patch)
    def granted(window: int) -> int:
        return _intel_igpu_window(budget, window) or window

    price = footprint_bytes(plan.profile, granted(plan.decision.window),
                            overhead_bytes=plan.overhead_bytes)
    # Where the engine loads the draft, the preset runs it in place of MTP: the model holds the
    # larger of the two launches, never both.
    dflash = None if plan.decision.spilled else _dflash_plan(
        entry, profile, budget, None, fixed_overhead=fixed_overhead, requested_window=requested,
        engine_tag=engine_tag, window_without=plan.decision.window)
    if dflash is not None:
        price = max(price, footprint_bytes(dflash.profile, granted(dflash.decision.window),
                                           overhead_bytes=dflash.overhead_bytes))
"""

PRESET_LAZY = """    if profile.lazy_bytes:
        # The price above leaves these tensors on disk;"""
PRESET_UBATCH_LAZY = """    # Intel's driver cuts off a GPU job past 20 s and llama.cpp reads on with the half-done work.
    # (Umbrel patch)
    ubatch = _intel_igpu_ubatch(budget, decision.window, int(keys.get("ubatch-size", 512)))
    if ubatch is not None:
        keys["ubatch-size"] = str(ubatch)
    if profile.lazy_bytes:
        # The price above leaves these tensors on disk;"""


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(
            f"Expected upstream {what} anchor not found exactly once: upstream changed this code. "
            "Check whether it now bounds GPU jobs on Intel itself, and drop or update "
            "patch-umbrel-intel-graphics.py."
        )
    return text.replace(old, new)


def main() -> None:
    text = PRESETS_PATH.read_text(encoding="utf-8")
    text = replace_once(text, HELPER_ANCHOR, HELPER + HELPER_ANCHOR, "Intel micro-batch helper")
    text = replace_once(text, PRESET_DFLASH, PRESET_WINDOW_DFLASH, "Intel window")
    text = replace_once(text, FOOTPRINT_PRICE, FOOTPRINT_PRICE_WINDOW, "Intel window price")
    text = replace_once(text, PRESET_LAZY, PRESET_UBATCH_LAZY, "Intel micro-batch")
    PRESETS_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
