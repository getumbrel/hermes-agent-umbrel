"""Keep each GPU job shorter than its driver allows, so a local model works on Intel and AMD graphics.

A graphics driver takes a job that runs too long for a hang, and cuts it off:

- Intel's (i915; umbrelOS builds it with CONFIG_DRM_I915_REQUEST_TIMEOUT=20000) gives a job 20
  seconds. llama.cpp's Vulkan backend carries on with the half-done work without an error. Past a
  few thousand tokens the model then reads garbage and answers "!#!#!#" or "This This This", and
  the kernel logs "Fence expiration time out" every 20 s.
- AMD's (amdgpu) gives it 2 seconds since Linux 6.19, 10 in 6.17 and 6.18, and 60 before that. Its
  lockup_timeout option sets another time. The driver resets the chip and llama.cpp loses it
  ("vk::Queue::submit: ErrorDeviceLost"), so the reply never comes. The kernel logs
  "ring comp_1.0.0 timeout".

The longest step is attention. It compares every token of a micro-batch (--ubatch-size) with every
token of the window, and llama.cpp can't split it. Hermes reads 2048 tokens at a time.

Intel, measured on an N150 with Qwen3.5 4B: 2048 breaks at once, 512 by about 4K tokens, 256 past
about 15K, and 128 held through 30K. Capping llama.cpp's nodes per submission changed nothing;
serializing submissions fixed 512 but cost a fifth of the writing speed. Smaller micro-batches cost
nothing: 256 and 128 read 13K tokens at the same 20.5 tokens a second as 2048, and every size wrote
at the same 4.6. So a job gets about 2M token pairs, half of what held.

AMD's chips differ too much for one number, but a step's work is known: 2 x heads x (key + value
size) operations a pair. What a chip does of its peak (units x 128 x clock) in that step, worked out
from what people measured with llama.cpp on Mesa's RADV:

  Radeon Vega 8 (Ryzen 5700G)  15%; it hung at 51K tokens, 512 at a time (llama.cpp#26447)
  Radeon RX 580                6 to 13% (llama.cpp#26813)
  Radeon RX 7900 XTX           9 to 14%; it hung at 104K, 2048 at a time (llama.cpp#30010)
  Radeon 8060S (Strix Halo)    42%, and 26% with heads 512 wide, Gemma 4's (llama.cpp#27703)
  Radeon RX 6800               with heads 512 wide, 2048 at a time hung within 16K tokens, and 512
                               read 33K (NousResearch/hermes-agent#160345)

The 8060S has matrix cores and shares its memory, as the 780M and 890M do. A job gets a third to a
half of that in the time its driver allows, and far less with wide heads on the others. Where the
driver allows a minute, next to nothing changes.

hermes_cli/local_runtime/presets.py, where a driver cuts jobs off:

- The micro-batch shrinks until a job fits at the full window, never below 32.
- The window stops where that would take a micro-batch under 128, which reads slowly, but never
  short of 64K, the least Hermes gives a model. On Intel that's always 64K: past it even 32 tokens a
  job leaves the margin above, and a 262K window (which a 16 GB Umbrel Home was given) holds several
  GB for a conversation Intel's graphics would take hours to read. The agent compresses older turns
  instead. Models are priced at the window they get.
- A picture is read whole, each patch against all the others. On an AMD chip that can't do Qwen's or
  Gemma 4's largest in time, pictures are made smaller. (A 12-megapixel photo is 4096 tokens to
  Qwen, about 5 s a step on a Vega 8; that chip now gets 1.5 megapixels.) Gemma 4 reads several of
  the same size at once, up to 1024 tokens; there, no more than one of the largest.
- The larger Gemma 4 models also take a picture in one micro-batch, and make a small one 70 tokens,
  which stops the engine when the micro-batch is shorter. The least a picture takes comes down too.

Other graphics, discrete Intel cards and the processor keep Hermes's own.

llama.cpp also packs up to 100 operations into one job. It splits them by their work, except in the
first picture after a model loads, and hardly on a card with 24 units or more: a page-sized picture
came out as garbage on an RX 580 at 100 and 64, and right at 32, 16, 8 and 1, as fast at every one
(llama.cpp#26813). The Dockerfile sets GGML_VK_MAX_NODES_PER_SUBMIT=16, so that a job never holds
two attention steps. On an Intel chip 25 wrote 8.1 tokens a second and 100 wrote 8.2
(llama.cpp#32370).

Carried until Hermes or llama.cpp bounds how long a job takes (NousResearch/hermes-agent#160345;
ggml-org/llama.cpp#34646 and #35704 make Gemma 4's faster); then drop this file, its tests, and its
COPY, ENV and RUN lines in the Dockerfile. Check on every Hermes bump: a failed apply here ("anchor
not found") means upstream changed this code.
"""

from pathlib import Path
import os


PRESETS_PATH = Path(
    os.environ.get("HERMES_PRESETS_PATH", "/opt/hermes/hermes_cli/local_runtime/presets.py")
)

HELPER_ANCHOR = """def preset_for_model(gguf: Path, budget: HardwareBudget,
"""
HELPER = r'''# A graphics driver cuts off a job that runs too long. A model's longest is an attention step, which
# compares every token of a micro-batch with every token of the window ("pairs").
# (Umbrel patch; see patch-umbrel-gpu-jobs.py for what was measured)
_SYS = Path("/sys")
_INTEL_IGPU_JOB_PAIRS = 1 << 21
_JOB_MIN_UBATCH = 32
# Reading slows down below this, so a longer window isn't worth it.
_JOB_QUICK_UBATCH = 128
# The largest picture llama.cpp gives a model, in tokens, and how many patches make one.
_PICTURES = {"qwen": (4096, 4), "gemma4": (1120, 9)}


def _amd_job_seconds() -> float | None:
    """How long AMD's driver lets a compute job run, or None where it never cuts one off."""
    import os
    import re
    from contextlib import suppress

    linux = tuple(map(int, re.findall(r"\d+", os.uname().release)[:2]))
    with suppress(OSError, ValueError):
        # In ms, for graphics, compute and the rest. One alone is for them all since 6.19, and for
        # all but compute before. 0 is the driver's own time, and a negative one is forever.
        limits = (_SYS / "module/amdgpu/parameters/lockup_timeout").read_text().split(",")
        limit = int(limits[1] if len(limits) > 1 else limits[0] if linux >= (6, 19) else 0)
        if limit:
            return limit / 1000 if limit > 0 else None
    return 2 if linux >= (6, 19) else 10 if linux >= (6, 17) else 60


def _amd_chip(integrated: bool) -> tuple[float, bool]:
    """An AMD chip's peak in operations a second, and whether it has matrix cores."""
    from contextlib import suppress

    chips = []
    for node in _SYS.glob("class/kfd/kfd/topology/nodes/*/properties"):
        # The processor is listed too, without units. A chip this container isn't given can't be read.
        with suppress(OSError, ValueError, KeyError, ZeroDivisionError):
            facts = dict(line.split() for line in node.read_text().splitlines())
            units = int(facts["simd_count"]) // int(facts["simd_per_cu"])
            # Radeon 700M, 800M and RX 7000. Mesa 25.0 doesn't use the RX 9000's yet.
            matrix_cores = 110000 <= int(facts["gfx_target_version"]) < 120000
            if units:
                chips.append((units * 128 * int(facts["max_engine_clk_fcompute"]) * 1e6, matrix_cores))
    # With nothing to go by, a Vega 8: the slowest in common use.
    return (min if integrated else max)(chips, default=(2e12, False))


def _amd_job_ops(budget: HardwareBudget, head_dim: int) -> float | None:
    """The operations one job may hold on the AMD chip a model runs on, or None without one."""
    from hermes_platform.host.facts import gpu_class

    amd = gpu_class() == "amd" if budget.uma else "AMD" in budget.gpu_name
    seconds = _amd_job_seconds() if amd and not budget.cpu_engine else None
    if seconds is None:
        return None
    peak, matrix_cores = _amd_chip(budget.uma)
    share = 0.15 if matrix_cores and budget.uma else 0.04
    if head_dim > 256:
        share /= 1.5 if matrix_cores else 4
    return peak * share * seconds


def _gpu_job_pairs(budget: HardwareBudget, header) -> int | None:
    """The most token pairs one job of this model may hold, or None where nothing cuts a job off."""
    from hermes_platform.host.facts import gpu_class

    if budget.uma and not budget.cpu_engine and gpu_class() == "intel":
        return _INTEL_IGPU_JOB_PAIRS
    ops = _amd_job_ops(budget, header.head_dim_k)
    ops_a_pair = 2 * header.n_head * (header.head_dim_k + header.head_dim_v)
    return None if ops is None or not ops_a_pair else int(ops / ops_a_pair)


def _gpu_job_picture(budget: HardwareBudget, architecture: str) -> int | None:
    """The largest picture, in tokens, this model's vision part reads within one job, or None where
    it reads any. It compares every patch with every other, at 4 operations for each of 1152."""
    from math import isqrt

    ops = _amd_job_ops(budget, 72)
    for family, (largest, patches) in _PICTURES.items():
        if ops is not None and architecture.startswith(family):
            tokens = isqrt(int(ops / (4 * 1152))) // patches
            return tokens if tokens < largest else None
    return None


def _job_window(pairs: int | None, window: int) -> int:
    """``window``, or the longest step under it that jobs of ``pairs`` still read quickly."""
    from hermes_cli.local_runtime.context_policy import FLOOR, ladder

    if pairs is None:
        return window
    longest = max(FLOOR, pairs // _JOB_QUICK_UBATCH)
    return max(step for step in ladder(window) if step <= longest)


def _job_ubatch(pairs: int | None, window: int, ubatch: int) -> int:
    """``ubatch``, or the largest that keeps a job at ``window`` within ``pairs``: a power of two,
    as llama.cpp's kernels like."""
    if pairs is None:
        return ubatch
    return min(ubatch, 1 << (max(_JOB_MIN_UBATCH, pairs // window).bit_length() - 1))


'''

PRESET_DFLASH = """    if dflash is not None:
        plan, decision = dflash, dflash.decision
"""
PRESET_WINDOW_DFLASH = """    if dflash is not None:
        plan, decision = dflash, dflash.decision
    # Where the driver cuts off a long job, the window stops while a short one still reads quickly.
    # (Umbrel patch)
    job_pairs = _gpu_job_pairs(budget, header)
    decision = replace(decision, window=_job_window(job_pairs, decision.window))
"""

FOOTPRINT_HEADER = """    from hermes_cli.local_runtime.growth import load_window_overrides

    model_id = model_id_from_stem(gguf.stem)
    try:
        profile = as_loaded(profile_from_gguf(read_gguf_header(gguf)), budget)
    except (ValueError, OSError) as exc:
        logger.debug("footprint skip %s: %s", gguf.name, exc)
"""
FOOTPRINT_HEADER_KEPT = """    from hermes_cli.local_runtime.growth import load_window_overrides

    model_id = model_id_from_stem(gguf.stem)
    try:
        header = read_gguf_header(gguf)
        profile = as_loaded(profile_from_gguf(header), budget)
    except (ValueError, OSError) as exc:
        logger.debug("footprint skip %s: %s", gguf.name, exc)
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
FOOTPRINT_PRICE_WINDOW = """    # Priced at the window preset_for_model grants, which stops where GPU jobs would run too long.
    # (Umbrel patch)
    job_pairs = _gpu_job_pairs(budget, header)
    price = footprint_bytes(plan.profile, _job_window(job_pairs, plan.decision.window),
                            overhead_bytes=plan.overhead_bytes)
    # Where the engine loads the draft, the preset runs it in place of MTP: the model holds the
    # larger of the two launches, never both.
    dflash = None if plan.decision.spilled else _dflash_plan(
        entry, profile, budget, None, fixed_overhead=fixed_overhead, requested_window=requested,
        engine_tag=engine_tag, window_without=plan.decision.window)
    if dflash is not None:
        price = max(price, footprint_bytes(dflash.profile, _job_window(job_pairs, dflash.decision.window),
                                           overhead_bytes=dflash.overhead_bytes))
"""

PRESET_LAZY = """    if profile.lazy_bytes:
        # The price above leaves these tensors on disk;"""
PRESET_UBATCH_LAZY = """    # Each job ends before its driver cuts it off. (Umbrel patch)
    own = int(keys.get("ubatch-size", 512))
    ubatch = _job_ubatch(job_pairs, decision.window, own)
    if ubatch < own:
        keys["ubatch-size"] = str(ubatch)
    if companions.mmproj is not None:
        picture = _gpu_job_picture(budget, header.architecture)
        if picture is not None:
            # Gemma 4 takes pictures sent together in one job.
            keys["image-max-tokens"] = keys["mtmd-batch-max-tokens"] = str(picture)
        if header.architecture == "gemma4" and ubatch < 128:
            # It may take a picture in one micro-batch, and makes a small one 70 tokens.
            keys["image-min-tokens"] = str(ubatch // 2)
    if profile.lazy_bytes:
        # The price above leaves these tensors on disk;"""


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(
            f"Expected upstream {what} anchor not found exactly once: upstream changed this code. "
            "Check whether it now bounds how long a GPU job takes itself, and drop or update "
            "patch-umbrel-gpu-jobs.py."
        )
    return text.replace(old, new)


def main() -> None:
    text = PRESETS_PATH.read_text(encoding="utf-8")
    text = replace_once(text, HELPER_ANCHOR, HELPER + HELPER_ANCHOR, "GPU job helper")
    text = replace_once(text, PRESET_DFLASH, PRESET_WINDOW_DFLASH, "GPU job window")
    text = replace_once(text, FOOTPRINT_HEADER, FOOTPRINT_HEADER_KEPT, "launch price header")
    text = replace_once(text, FOOTPRINT_PRICE, FOOTPRINT_PRICE_WINDOW, "GPU job window price")
    text = replace_once(text, PRESET_LAZY, PRESET_UBATCH_LAZY, "GPU job micro-batch")
    PRESETS_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
