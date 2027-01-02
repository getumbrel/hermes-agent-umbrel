"""Load a local model where it can load, and say so at once when it can't.

1. Hermes uses override-tensor to put selected weights in system RAM on a discrete card.
   llama.cpp b12969 loads the projector after the text model and context, when the card may have
   too little memory left. Preserve Hermes's tensor placement and run just the projector on the
   CPU for these presets.

2. A model that can't load leaves a generic HTTP 500, and every retry loads it again: 18 times
   over five minutes, and then Hermes calls the provider unavailable. Here it gets one more try,
   and then the turn ends with its own reason, through Hermes's normal failed turn and its saved
   error surface. A backup model takes over first, where there is one. What llama.cpp said goes to
   Hermes's log too, since only llama-server.log had it.

   The second try is on the processor. Hermes picks the Vulkan engine for any Intel or AMD chip,
   and llama.cpp refuses one without 16-bit storage (Intel's before 2015: "Unsupported device")
   rather than leave it out, so there no model loads at all. The model then stays off the chip
   until Hermes next starts the server, which gives the chip a new chance, or until the processor
   can't load it either. On a graphics card, only a model that fits in the free RAM moves. A move
   ends any load of that model that another chat was waiting for, so that chat asks again.

   A card that ran out of memory says so instead, and isn't tried again. Only a CUDA allocation
   failure logged by this request's child counts.

Apply after patch-umbrel-local-reuse.py. Recheck both the router log format and Hermes's load
and retry policy on bumps. Drop this patch when upstream handles these itself.
"""

import os
from pathlib import Path


PROJECTOR = '''        keys["mmproj"] = str(companions.mmproj)
'''
PROJECTOR_ON_CPU = PROJECTOR + '''        # Keep Hermes's tensor split. The projector loads last and can exhaust
        # the remaining graphics memory when weights already spill. (Umbrel patch)
        if "override-tensor" in keys:
            keys["mmproj-offload"] = "false"
'''

WRITE_PRESETS = '''def write_presets(entries: list[PresetEntry], preset_path: Path) -> None:
'''
ON_PROCESSOR = r'''def on_processor(text: str, *model_ids: str) -> str:
    """The preset file's ``text`` with these models kept off the graphics chip. Their micro-batch
    was sized for the chip as well (32 on Intel's, which a processor reads 2.6 times slower with
    than with llama.cpp's own 512), so that's commented out. (Umbrel patch)"""
    import re

    for model_id in model_ids:
        text = re.sub(
            rf"(?m)^(\[{re.escape(model_id)}\]\n)(?!device = none$)((?:.+\n)*)",
            lambda m: f"{m[1]}device = none\n" + re.sub(r"(?m)^(?=ubatch-size = )", "# ", m[2]), text)
    return text


def on_chip(text: str, model_id: str) -> str:
    """The same with the model back on it. (Umbrel patch)"""
    import re

    return re.sub(
        rf"(?m)^(\[{re.escape(model_id)}\]\n)device = none\n((?:.+\n)*)",
        lambda m: m[1] + re.sub(r"(?m)^# (?=ubatch-size = )", "", m[2]), text)


def still_on_processor(text: str, before: str) -> str:
    """A new preset file's ``text``, with the models that ``before`` kept off the graphics chip
    still off it. (Umbrel patch)"""
    import re

    return on_processor(text, *re.findall(r"(?m)^\[(.+)\]\ndevice = none$", before))


'''

REFIT = '''        if text == path.read_text(encoding="utf-8-sig"):
            return False
'''
REFIT_KEEPS = '''        from hermes_cli.local_runtime.presets import still_on_processor  # (Umbrel patch)
        text = still_on_processor(text, path.read_text(encoding="utf-8-sig"))
''' + REFIT

NOTICE = '''def _managed_local_load_notice(agent, api_kwargs: dict) -> Optional[str]:
'''
CHECK_LOAD = r'''class LocalModelLoadFailed(RuntimeError):
    """The managed llama.cpp server couldn't load the model. (Umbrel patch)"""
    reason = "local_model_load_failed"
    says = "This model couldn’t start. Try a different one."

    def __init__(self, stopped: bool = False):
        super().__init__(self.says)
        self.stopped = stopped  # by the router, to load the model another way, so that's worth a try


class LocalModelOutOfMemory(LocalModelLoadFailed):
    """Its child ran out of graphics memory. (Umbrel patch)"""
    reason = "local_model_out_of_memory"
    says = "There wasn’t enough graphics memory to load this model. Try a smaller model."


def _load_log():
    """Mark the log before either the slot restore or the chat can start a child."""
    from hermes_cli.local_runtime.bootstrap import models_dir

    try:
        path = models_dir().parent / "logs" / "llama-server.log"
        return path, path.stat().st_size
    except OSError:
        return None


def _last_load(mark, model) -> tuple[str, list[str]]:
    """The log since this request started ``model``'s child, and the child's own lines in it."""
    import re

    if not mark:
        return "", []
    path, start = mark
    try:
        with path.open("rb") as log:
            limit = 256 * 1024
            end = log.seek(0, 2)
            log.seek(max(start, end - limit))
            lines = log.read(limit).decode("utf-8", "replace")
    except OSError:
        return "", []
    # b12969 tags each child's stderr with its port. Other models may load concurrently.
    _, found, since = lines.rpartition(f"spawning server instance with name={model} on port ")
    port = since.partition("\n")[0].strip()
    if not found or not port.isdecimal():
        return "", []
    return since, re.findall(rf"^\[ *{port}\] (.*\S)", since, re.M)


def _load_failure(agent, mark, model, error) -> LocalModelLoadFailed | None:
    """What kept the model from loading, when that is what the router's ``error`` says. Only its
    child's stderr says why."""
    import re

    name = f"model name={model}"
    if error not in (f"{name} failed to load", f"{name} is not running"):
        return None
    if not _managed_router(getattr(agent, "base_url", None)):
        return None
    since, lines = _last_load(mark, model)
    if error.endswith("is not running") or f"{name} is still loading, force-killing" in since:
        return LocalModelLoadFailed(stopped=True)
    # Its progress, warnings and stack trace would bury the reason.
    said = [line for line in lines if not re.match(r"[\d.]+ [DIW] |.* \[0x[0-9a-f]+\]$", line)]
    logger.warning("llama.cpp couldn't load %s:\n%s", model, "\n".join(said[-20:]) or "(it didn't say why)")
    if any("cudaMalloc failed: out of memory" in line for line in lines):
        return LocalModelOutOfMemory()
    return LocalModelLoadFailed()


def _fits_in_ram(model) -> bool:
    """Whether the processor can run ``model``. One that was to live on a card needs its room in the
    free RAM. A chip that shares the machine's memory had it there already. (Umbrel patch)"""
    from pathlib import Path

    from hermes_cli.local_runtime.hardware import _ram_bytes, probe_budget
    from hermes_cli.local_runtime.presets import read_preset_decisions, resident_footprint

    budget = probe_budget(planning=True)
    if budget.uma:
        return True
    preset = read_preset_decisions()[model]
    need = resident_footprint(Path(preset.keys["model"]), budget, preset.window)
    return need is not None and need <= _ram_bytes()[1]


def _run_on(agent, model, *, chip: bool) -> None:
    """Have the router start ``model`` on the graphics chip or, until Hermes next starts the router,
    on the processor. The preset file is the record, so any Hermes process can. (Umbrel patch)"""
    from contextlib import nullcontext

    from hermes_cli.local_runtime.bootstrap import get_supervisor, runtimes_root
    from hermes_cli.local_runtime.presets import on_chip, on_processor
    from utils import atomic_write_text

    where = "back to the graphics chip" if chip else "to the processor, until Hermes restarts"
    try:
        if not chip and not _fits_in_ram(model):
            return
        path = runtimes_root() / "presets.ini"
        base, api_key = _managed_router(agent.base_url)
        sup = get_supervisor()
        # Held across the write and the reload, as refit_idle_presets does.
        with sup._lifecycle_lock if sup else nullcontext():
            text = path.read_text(encoding="utf-8-sig")
            moved = on_chip(text, model) if chip else on_processor(text, model)
            if moved != text:
                atomic_write_text(path, moved, tmp_prefix=f".{path.name}_", mode=0o600)
            # Even if another chat had moved it, as the router may not have read that yet.
            reload = urllib.request.Request(
                f"{base}/models?reload=1", headers={"Authorization": f"Bearer {api_key}"})
            with urllib.request.urlopen(reload, timeout=10):
                if moved != text:
                    logger.warning("Moved %s %s", model, where)
    except Exception:
        logger.warning("Couldn't move %s %s", model, where, exc_info=True)


def _open_or_say_why(agent, kwargs, open_stream):
    model = kwargs.get("model")
    mark = _load_log()
    # This can be the request that loads the model. Any other failure just means reading the prompt again.
    failure = _load_failure(agent, mark, model, restore_kept_slot(agent, model))
    if failure:
        raise failure
    try:
        return open_stream(kwargs)
    except Exception as exc:
        body = getattr(exc, "body", None)
        failure = _load_failure(agent, mark, model, body.get("message") if isinstance(body, dict) else None)
        if failure:
            raise failure from exc
        raise


def open_local_stream(agent, kwargs, open_stream):
    """Open a stream from the managed server. A model that couldn't load gets one more try, on the
    processor. (Umbrel patch)"""
    try:
        return _open_or_say_why(agent, kwargs, open_stream)
    except LocalModelOutOfMemory:
        raise
    except LocalModelLoadFailed as failure:
        if not failure.stopped:
            _run_on(agent, kwargs.get("model"), chip=False)
    try:
        return _open_or_say_why(agent, kwargs, open_stream)
    except LocalModelLoadFailed as failure:
        if not failure.stopped:
            _run_on(agent, kwargs.get("model"), chip=True)  # Nothing can load it, so the chip isn't why.
        raise


'''

OPEN = '''            if llamacpp:
                next_api_kwargs = with_prompt_progress(next_api_kwargs)
                from agent.chat_completion_local import restore_kept_slot  # (Umbrel patch)
                restore_kept_slot(self.agent, next_api_kwargs.get("model"))
            return self._open_chat_stream({**next_api_kwargs, "stream": True, "timeout": timeout})
'''
CHECKED_OPEN = '''            kwargs = {**next_api_kwargs, "stream": True, "timeout": timeout}
            if llamacpp:
                from agent.chat_completion_local import open_local_stream  # (Umbrel patch)
                return open_local_stream(self.agent, with_prompt_progress(kwargs), self._open_chat_stream)
            return self._open_chat_stream(kwargs)
'''

RECOVERY = '''    _recovered, active_system_prompt = recover_before_classification(
'''
STOP = '''    # Another retry would only load the model again. (Umbrel patch)
    from agent.chat_completion_local import LocalModelLoadFailed
    if isinstance(api_error, LocalModelLoadFailed):
        from agent.fallback_notice import record_fallback_trigger
        from agent.turn_recovery import _failed_turn_result, _keep_delivered_partial
        record_fallback_trigger(agent, FailoverReason.server_error, api_error.says)
        if (_switched := activate_fallback_transition(
                agent, FallbackResume.RESTART_ATTEMPT, retry=_retry, reason=FailoverReason.server_error)) is not None:
            retry_count, compression_attempts = _switched.restart_counters
            return _verdict("break")
        # As Hermes ends a turn itself, with what the reply had said so far.
        agent._flush_status_buffer()
        carry_shown_text(agent, restore=True)
        _delivered = settle_delivered_partial(agent, messages, current_turn_user_idx)
        agent._persist_session(messages, conversation_history)
        _result = _failed_turn_result(api_error.says, messages, api_call_count, api_error.says)
        _result |= {"failure_reason": api_error.reason, "failure_retryable": False}
        _keep_delivered_partial(_result, api_error.says, _delivered)
        return _verdict("return", record_answer_text(agent, _result, _delivered))

'''


def patch(env: str, relative: str, old: str, new: str) -> None:
    path = Path(os.environ.get(env, f"/opt/hermes/{relative}"))
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1 or new in text:
        raise RuntimeError(f"Expected one unpatched anchor in {relative}. Check upstream and "
                           "drop or update patch-umbrel-local-load.py.")
    path.write_text(text.replace(old, new), encoding="utf-8")


if __name__ == "__main__":
    patch("HERMES_PRESETS_PATH", "hermes_cli/local_runtime/presets.py", PROJECTOR, PROJECTOR_ON_CPU)
    patch("HERMES_PRESETS_PATH", "hermes_cli/local_runtime/presets.py", WRITE_PRESETS, ON_PROCESSOR + WRITE_PRESETS)
    patch("HERMES_BOOTSTRAP_PATH", "hermes_cli/local_runtime/bootstrap.py", REFIT, REFIT_KEEPS)
    patch("HERMES_CHAT_LOCAL_PATH", "agent/chat_completion_local.py", NOTICE, CHECK_LOAD + NOTICE)
    patch("HERMES_CHAT_HELPERS_PATH", "agent/chat_completion_helpers.py", OPEN, CHECKED_OPEN)
    patch("HERMES_TURN_API_ERROR_PATH", "agent/turn_api_error.py", RECOVERY, STOP + RECOVERY)
