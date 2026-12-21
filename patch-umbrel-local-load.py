"""Keep the vision projector in RAM when Hermes spills tensors and stop retries on a load OOM.

Hermes uses override-tensor to put selected weights in system RAM on a discrete card.
llama.cpp b12969 loads the projector after the text model and context, when the card may
have too little memory left. Preserve Hermes's tensor placement and run just the projector
on the CPU for these presets.

A crashed child leaves a generic HTTP 500. The next request starts it again, including after
a failed slot restore. Only diagnose a CUDA allocation failure logged by this request's child.
Return the reason through Hermes's normal failed turn, including its saved error surface.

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

NOTICE = '''def _managed_local_load_notice(agent, api_kwargs: dict) -> Optional[str]:
'''
CHECK_LOAD = r'''class LocalModelOutOfMemory(RuntimeError):
    """A managed llama.cpp child ran out of graphics memory during load. (Umbrel patch)"""


def _load_log():
    """Mark the log before either the slot restore or the chat can start a child."""
    from hermes_cli.local_runtime.bootstrap import models_dir

    try:
        path = models_dir().parent / "logs" / "llama-server.log"
        return path, path.stat().st_size
    except OSError:
        return None


def _load_oom(agent, mark, model, exc):
    """The router reports the failed model over HTTP, but only its child's stderr says why."""
    import re

    if not mark or not model:
        return False
    try:
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code != 500:
                return False
            body = json.loads(exc.read(8192)).get("error", {})
        else:
            if getattr(exc, "status_code", None) != 500:
                return False
            body = getattr(exc, "body", None)
        if not isinstance(body, dict) or body.get("message") != f"model name={model} failed to load":
            return False
        if not _managed_router(getattr(agent, "base_url", None)):
            return False

        path, start = mark
        with path.open("rb") as log:
            limit = 256 * 1024
            end = log.seek(0, 2)
            log.seek(max(start, end - limit))
            lines = log.read(limit).decode("utf-8", "replace")
        # b12969 tags each child's stderr with its port. Other models may load concurrently.
        _, found, child = lines.rpartition(f"spawning server instance with name={model} on port ")
        port = child.partition("\n")[0].strip()
        if found and port.isdecimal():
            return bool(re.search(rf"^\[ *{port}\] .*cudaMalloc failed: out of memory\b", child, re.M))
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        pass
    return False


def open_local_stream(agent, kwargs, open_stream):
    """A restore failure normally just means reading the prompt again. (Umbrel patch)"""
    model = kwargs.get("model")
    mark = _load_log()
    error = restore_kept_slot(agent, model)
    if error:
        with error:
            if _load_oom(agent, mark, model, error):
                raise LocalModelOutOfMemory() from error
    try:
        return open_stream(kwargs)
    except Exception as exc:
        if _load_oom(agent, mark, model, exc):
            raise LocalModelOutOfMemory() from exc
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
STOP = '''    # Repeating the same load would start a fresh child on every retry. (Umbrel patch)
    from agent.chat_completion_local import LocalModelOutOfMemory
    if isinstance(api_error, LocalModelOutOfMemory):
        message = "There wasn’t enough graphics memory to load this model. Try a smaller model."
        return _verdict("return", {
            "final_response": message, "messages": messages, "api_calls": api_call_count,
            "completed": False, "failed": True, "error": message,
            "failure_reason": "local_model_out_of_memory", "failure_retryable": False,
        })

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
    patch("HERMES_CHAT_LOCAL_PATH", "agent/chat_completion_local.py", NOTICE, CHECK_LOAD + NOTICE)
    patch("HERMES_CHAT_HELPERS_PATH", "agent/chat_completion_helpers.py", OPEN, CHECKED_OPEN)
    patch("HERMES_TURN_API_ERROR_PATH", "agent/turn_api_error.py", RECOVERY, STOP + RECOVERY)
