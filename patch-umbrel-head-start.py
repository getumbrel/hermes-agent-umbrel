"""Have every new chat go on from a start the model has already read.

A chat starts with about 9,000 tokens the person never sees: the agent's tools and instructions. On a
CPU or integrated graphics a local model reads them for minutes (Qwen3.5 4B on an Intel N150: 20 tokens
a second, so eight minutes), and it did so again for a new chat on a new day, once the agent had
remembered something, and after a restart.

hermes_cli/local_runtime/head_start.py (umbrel-head-start.py here) reads that start once and keeps it
in a file. This patch has Hermes use it:

- agent/chat_completion_local.py and agent/chat_completion_helpers.py: before a new chat's first
  request, the model is given the start back, and reads what's missing of it, with the same progress
  and the same Stop as the request itself. Requests take turns with that: none gives the model anything
  back, or has it read, while another is being prepared. Reading ahead makes way for all of them.
- hermes_cli/local_runtime/presets.py: a model says how far it has read, and can stop, only between
  batches. Hermes's batches are 2048 tokens, which is 100 seconds at 20 tokens a second. On a CPU, and
  on graphics that read in small steps anyway (patch-umbrel-gpu-jobs.py), they're 128. That reads
  about as fast: on the N150, Qwen3.5 4B read 21.7 tokens a second on the graphics (21.9 with 2048) and
  16.1 on the CPU (16.2), and LFM2.5 8B, a mixture of experts, 33.6 on the CPU (35.5). A Gemma that sees
  takes each picture in one step, so it gets 512.

The umbrel-head-start plugin does the same reading while nobody is waiting.

Apply after patch-umbrel-local-load.py, which opens the request, and after the patches that set a
micro-batch. Carried until Hermes or llama.cpp keeps what chats start with; then drop this file,
umbrel-head-start.py, the plugin, and their lines in the Dockerfile. Check on every Hermes bump: a
failed apply here ("anchor not found") means this code changed, and head_start.py looks for
"</available_skills>" and "Conversation started: " in the agent's instructions.
"""

from pathlib import Path
import os


ROOT = Path(os.environ.get("HERMES_ROOT", "/opt/hermes"))

OPEN = '''def _open_or_say_why(agent, kwargs, open_stream):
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
OPEN_READY = '''def load_anywhere(agent, model, use):
    """``use(check)``, which can be what loads the model: ``check`` takes what the router said went wrong
    and raises if that's why. A model that couldn't load gets one more try, on the processor.
    (Umbrel patch)"""
    def attempt():
        mark = _load_log()

        def check(error, cause=None):
            failure = _load_failure(agent, mark, model, error)
            if failure:
                raise failure from cause

        return use(check)

    try:
        return attempt()
    except LocalModelOutOfMemory:
        raise
    except LocalModelLoadFailed as failure:
        if not failure.stopped:
            _run_on(agent, model, chip=False)
    try:
        return attempt()
    except LocalModelLoadFailed as failure:
        if not failure.stopped:
            _run_on(agent, model, chip=True)  # Nothing can load it, so the chip isn't why.
        raise


def open_local_stream(agent, kwargs, open_stream, seen=lambda progress: None, stopped=lambda: False):
    """Open a stream from the managed server once the model holds what it had read before: this chat,
    or what every new chat starts with. ``seen`` hears how far it is with reading that. (Umbrel patch)"""
    from hermes_cli.local_runtime import head_start

    model = kwargs.get("model")

    def open_once_ready(check):
        with head_start.turn(agent, kwargs, seen, stopped) as start:
            # Any failure but the model's loading just means reading the prompt again.
            check(restore_kept_slot(agent, model))
            check(head_start.get_ready(start, seen, stopped))
            try:
                return open_stream(kwargs)
            except Exception as exc:
                body = getattr(exc, "body", None)
                check(body.get("message") if isinstance(body, dict) else None, exc)
                raise

    return load_anywhere(agent, model, open_once_ready)
'''

CALL = '''                return open_local_stream(self.agent, with_prompt_progress(kwargs), self._open_chat_stream)
'''
CALL_READY = '''                return open_local_stream(self.agent, with_prompt_progress(kwargs), self._open_chat_stream,
                                         self._note_prompt_progress, self._is_stopped)
'''

TAKE_CHUNK = '''    def _take_chunk(self, diag, chunk, llamacpp: bool) -> bool:
'''
NOTE_PROGRESS = '''    def _note_prompt_progress(self, progress: dict) -> None:
        """The model is reading the prompt: liveness, and how far it is. (Umbrel patch)"""
        self.last_chunk_time["t"] = now = time.time()
        self.prompt_progress["progress"], self.prompt_progress["t"] = progress, now
        self.agent._touch_activity("model reading the prompt")

    def _is_stopped(self) -> bool:
        """Whether nobody waits for this request any more. (Umbrel patch)"""
        return bool(self._request_cancelled["value"] or self.agent._interrupt_requested)

'''
PROGRESS = '''        self.last_chunk_time["t"] = now = time.time()
        self.prompt_progress["progress"], self.prompt_progress["t"] = progress, now
        self.agent._touch_activity("model reading the prompt")
        return True
'''
PROGRESS_NOTED = '''        self._note_prompt_progress(progress)
        return True
'''

LAZY = '''    if profile.lazy_bytes:
        # The price above leaves these tensors on disk;'''
SHORT_BATCHES = '''    # A model says how far it has read, and can stop, only between batches: Hermes's 2048 tokens are
    # 100 s at 20 tokens a second. A CPU, and graphics held to small steps anyway, read short ones as
    # fast. (Umbrel patch; see patch-umbrel-head-start.py)
    if budget.cpu_engine or int(keys.get("ubatch-size", 512)) <= 128:
        # A Gemma takes a whole picture in one batch.
        batch = 512 if companions.mmproj is not None and profile.architecture.startswith("gemma") else 128
        keys["batch-size"] = str(batch)
        keys["ubatch-size"] = str(min(batch, int(keys.get("ubatch-size", batch))))
'''


def patch(relative: str, *edits: tuple[str, str]) -> None:
    path = ROOT / relative
    text = path.read_text(encoding="utf-8")
    for old, new in edits:
        if text.count(old) != 1 or new in text:
            raise RuntimeError(f"Expected anchor not found exactly once in {relative}: this code changed. "
                               "Drop or update patch-umbrel-head-start.py.")
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")


def main() -> None:
    patch("agent/chat_completion_local.py", (OPEN, OPEN_READY))
    patch("agent/chat_completion_helpers.py",
          (CALL, CALL_READY), (PROGRESS, PROGRESS_NOTED), (TAKE_CHUNK, NOTE_PROGRESS + TAKE_CHUNK))
    patch("hermes_cli/local_runtime/presets.py", (LAZY, SHORT_BATCHES + LAZY))


if __name__ == "__main__":
    main()
