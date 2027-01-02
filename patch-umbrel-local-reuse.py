"""Let a local model reuse what it has already read.

llama.cpp keeps what a model has read (the agent's tools and instructions, then the chat) and only
reads what's new on the next request, as long as the request starts the same way. On a CPU or
integrated graphics, reading is slow: on an Intel N150, Qwen3.5 4B reads about 20 tokens a second,
so the ~13K tokens every chat starts with take ten minutes whenever they can't be reused.

1. hermes_cli/local_runtime/capabilities.py: a managed model from outside Hermes's catalog can't
   see images, loaded or not. Upstream answers that only while the model is loaded (llama.cpp's
   /props); before that it says "don't know", and the models.dev catalog answers instead, which
   says Qwen3.5 sees. So the first turn after Hermes starts offered vision_analyze (and browser
   tools that mention it), and every later turn didn't. Qwen3.5's chat template puts the tools
   first, so the first and second chats shared only their first ~300 tokens, and the second read
   all 13K again. From Hermes 1.0.8 a model from outside the catalog sees when a projector is
   declared for it or lies beside it (sideload.py), and upstream answers yes then; otherwise it
   still says "don't know", so that is answered no here. Hermes can also fetch a projector for
   a model Murmur picks from Hugging Face.

2. Hermes unloads a model after 15 idle minutes, and stops it with Hermes, and everything the model
   had read went with it: the next message, even in the same chat, read all ~13K tokens again.
   Now the model saves its slot to disk first (supervisor.py: before the idle unload and before
   the server stops), every model is launched able to (presets.py), and the slot is loaded back
   before the model's next request (chat_completion_local.py, called from
   chat_completion_helpers.py). Saving and loading a few hundred MB takes seconds. The file is
   named after the model file's size and time, and used once.

   After a new chat's first reply, Hermes asks the same model for the chat's title, and on a
   one-slot server that request takes the chat's place in the slot. So the chat is kept just
   before (title_generator.py), and a later save that holds less (the title, a few hundred
   tokens) never replaces it.

Carried until upstream Hermes ships its own fix; then drop this file and its COPY and RUN lines in
the Dockerfile. Check on every Hermes bump: a failed apply here ("anchor not found") means upstream
changed this code, maybe to fix it.
"""

from pathlib import Path
import os


def _hermes_file(env: str, relative: str) -> Path:
    return Path(os.environ.get(env, f"/opt/hermes/{relative}"))


CAPABILITIES_PATH = _hermes_file("HERMES_CAPABILITIES_PATH", "hermes_cli/local_runtime/capabilities.py")
SUPERVISOR_PATH = _hermes_file("HERMES_SUPERVISOR_PATH", "hermes_cli/local_runtime/supervisor.py")
PRESETS_PATH = _hermes_file("HERMES_PRESETS_PATH", "hermes_cli/local_runtime/presets.py")
LOCAL_PATH = _hermes_file("HERMES_CHAT_LOCAL_PATH", "agent/chat_completion_local.py")
HELPERS_PATH = _hermes_file("HERMES_CHAT_HELPERS_PATH", "agent/chat_completion_helpers.py")
TITLE_PATH = _hermes_file("HERMES_TITLE_GENERATOR_PATH", "agent/title_generator.py")

# 1. A staged model from outside the catalog never sees.
VISION_UNKNOWN = """            return True if "mmproj" in companions_for_model_id(model_id) else None
"""
VISION_NOT_CATALOG = """            # Without a projector beside it or declared for it, Hermes loads none, so the model can't
            # see, loaded or not. Answering here rather than leaving it to cloud catalogs keeps the
            # tools the same before and after the model loads. (Umbrel patch)
            return "mmproj" in companions_for_model_id(model_id)
"""

# 2. Keep what a model has read across an unload or a restart.
SUPERVISOR_CLASS = """class LlamaServerSupervisor:
"""
SLOT_HELPERS = r'''def slots_dir() -> Path:
    """Where what a model has read waits while the model is out of memory. (Umbrel patch)"""
    return runtimes_root() / "slots"


def slot_file(model_id: str) -> str | None:
    """The name what ``model_id`` has read is kept under, or None when the model isn't staged.
    Tied to the model file's size and time, so a replaced model never starts from what another
    read. (Umbrel patch)"""
    import hashlib

    from hermes_cli.local_runtime.bootstrap import staged_models
    from hermes_cli.local_runtime.gguf import model_id_from_stem

    for gguf in staged_models():
        if model_id_from_stem(gguf.stem) == model_id:
            st = gguf.stat()
            key = f"{model_id}\0{st.st_size}\0{st.st_mtime_ns}"
            return hashlib.sha256(key.encode()).hexdigest()[:32] + ".slot"
    return None


def _slot_post(base: str, api_key: str):
    """A ``(route, body, timeout_s)`` POST to the managed router, as the supervisor's own requests
    take. (Umbrel patch)"""
    def post(route: str, body: dict, timeout_s: int) -> dict:
        req = urllib.request.Request(
            f"{base}{route}", data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            return json.loads(r.read() or b"{}")
    return post


def keep_slot(post, model_id: str, *, holds_chat: bool, timeout_s: int = 120) -> None:
    """Save what a loaded model has read, so its first request after it leaves memory needn't read
    it all again: on a slow machine reading takes minutes, saving and loading seconds. Unless the
    caller knows the slot holds a chat (``holds_chat``), a save smaller than what is already kept
    doesn't replace it: that is a side request, like the title Hermes asks for after a chat's
    first reply, and the chat was kept just before it. Best effort, and never loads a model.
    (Umbrel patch)"""
    name = slot_file(model_id)
    if name is None:
        return
    slots = slots_dir()
    kept, saving = slots / name, slots / (name + ".saving")
    try:
        slots.mkdir(parents=True, exist_ok=True)
        result = post("/slots/0?action=save&autoload=false",
                      {"model": model_id, "filename": saving.name}, timeout_s)
        if not holds_chat and kept.exists() and saving.stat().st_size < kept.stat().st_size:
            saving.unlink()
            logger.info("%s holds a side request now (%s tokens); the chat it read before stays kept",
                        model_id, result.get("n_saved"))
            return
        os.replace(saving, kept)
        logger.info("kept the %s tokens %s had read (%.1fs)", result.get("n_saved"), model_id,
                    (result.get("timings") or {}).get("save_ms", 0) / 1000)
    except Exception as exc:
        logger.info("couldn't keep what %s had read: %s", model_id, exc)
        with suppress(OSError):
            saving.unlink()


def _router_error(exc: Exception) -> str:
    """What the router said went wrong, in its own words. (Umbrel patch)"""
    try:
        with exc:
            return json.loads(exc.read(8192))["error"]["message"]
    except Exception:
        return str(exc)


def restore_slot(base: str, api_key: str, model_id: str, timeout_s: int = 600) -> str | None:
    """Before a model's first request since it left memory, give it back what it had read, so the
    request reads only what's new. Taken once: the next request finds nothing. The router loads
    the model for this, as it would for the request, and its error is returned if it can't.
    (Umbrel patch)"""
    name = slot_file(model_id)
    if name is None:
        return None
    kept = slots_dir() / name
    taken = kept.with_name(kept.name + ".taken")
    try:
        os.replace(kept, taken)
    except OSError:
        return None  # nothing kept, or another request took it
    try:
        result = _slot_post(base, api_key)(
            "/slots/0?action=restore", {"model": model_id, "filename": taken.name}, timeout_s)
        logger.info("%s took back the %s tokens it had read (%.1fs)", model_id,
                    result.get("n_restored"), (result.get("timings") or {}).get("restore_ms", 0) / 1000)
        return None
    except Exception as exc:
        error = _router_error(exc)
        logger.info("%s couldn't restore its slot: %s", model_id, error)
        if error in (f"model name={model_id} failed to load", f"model name={model_id} is not running"):
            # Nothing read it, so it's still good once the model loads.
            with suppress(OSError):
                os.replace(taken, kept)
        return error
    finally:
        with suppress(OSError):
            taken.unlink()


'''

SWEEP_ANCHOR = """    def sweep_idle(self, now: float | None = None) -> list[str]:
"""
KEEP_METHODS = '''    def keep_slot(self, model_id: str, timeout_s: int = 120) -> None:
        """Before a model leaves memory, keep what it has read (the module's keep_slot). What its
        one slot holds then may be a side request. (Umbrel patch)"""
        keep_slot(self._request, model_id, holds_chat=False, timeout_s=timeout_s)

    def _keep_loaded_slots(self) -> None:
        """Before the server stops, keep what each loaded model has read. (Umbrel patch)"""
        with suppress(Exception):
            for model_id, status in self.models(timeout_s=5).items():
                if status in _RESIDENT:
                    self.keep_slot(model_id, timeout_s=30)

'''

SWEEP_UNLOAD = """            try:
                self.unload_model(model_id)
                self._idle_since.pop(model_id, None)
"""
SWEEP_KEEP_UNLOAD = """            try:
                self.keep_slot(model_id)  # (Umbrel patch)
                self.unload_model(model_id)
                self._idle_since.pop(model_id, None)
"""

STOP_TERMINATE = """                if self.proc and self.proc.poll() is None:
                    self._terminate_tree(self.proc)
"""
STOP_KEEP_TERMINATE = """                if self.proc and self.proc.poll() is None:
                    self._keep_loaded_slots()  # (Umbrel patch)
                    self._terminate_tree(self.proc)
"""

PRESET_LAZY = """    if profile.lazy_bytes:
        # The price above leaves these tensors on disk;"""
PRESET_SLOTS_LAZY = """    # Where the model saves what it has read before it leaves memory (supervisor.keep_slot). The
    # folder must exist: llama.cpp refuses to start without it. (Umbrel patch)
    from hermes_cli.local_runtime.supervisor import slots_dir
    slots_dir().mkdir(parents=True, exist_ok=True)
    keys["slot-save-path"] = str(slots_dir())
    if profile.lazy_bytes:
        # The price above leaves these tensors on disk;"""

LOCAL_NOTICE = """def _managed_local_load_notice(agent, api_kwargs: dict) -> Optional[str]:
"""
LOCAL_RESTORE = '''def _managed_router(base_url: object) -> tuple[str, str] | None:
    """(base, api_key) of Hermes's own llama.cpp router when ``base_url`` is it, else None."""
    from hermes_cli.local_runtime.endpoint import managed_root

    root = managed_root()
    base = str(base_url or "")
    if not root or not base or urlparse(base).netloc.lower() != urlparse(root[0]).netloc.lower():
        return None
    return root


def restore_kept_slot(agent, model: object) -> str | None:
    """Before a request to the managed server, give its model back what it had read before it
    was last unloaded or stopped (supervisor.restore_slot). Never breaks the request: what went
    wrong is returned. (Umbrel patch)"""
    try:
        from hermes_cli.local_runtime.supervisor import restore_slot

        root = _managed_router(getattr(agent, "base_url", None))
        if root and model:
            return restore_slot(root[0], root[1], str(model))
    except Exception:
        logger.debug("kept slot not restored", exc_info=True)


def keep_chat_before_title(main_runtime: dict | None) -> None:
    """Before Hermes asks the managed server's model for a chat's title, keep the chat its one slot
    holds, which the title request is about to replace (supervisor.keep_slot). Never breaks the
    title. (Umbrel patch)"""
    try:
        from hermes_cli.local_runtime.supervisor import _slot_post, keep_slot

        runtime = main_runtime or {}
        root = _managed_router(runtime.get("base_url"))
        if root and runtime.get("model"):
            keep_slot(_slot_post(*root), str(runtime["model"]), holds_chat=True, timeout_s=60)
    except Exception:
        logger.debug("chat not kept before its title", exc_info=True)


'''

HELPERS_OPEN = """            if llamacpp:
                next_api_kwargs = with_prompt_progress(next_api_kwargs)
            return self._open_chat_stream("""
HELPERS_RESTORE_OPEN = """            if llamacpp:
                next_api_kwargs = with_prompt_progress(next_api_kwargs)
                from agent.chat_completion_local import restore_kept_slot  # (Umbrel patch)
                restore_kept_slot(self.agent, next_api_kwargs.get("model"))
            return self._open_chat_stream("""

TITLE_CALL = """    try:
        # Use the provider's default temperature instead of forcing 0.3.
"""
TITLE_KEEP_CALL = """    if title_upgrade_must_wait_for_turn(main_runtime):
        # On a one-slot local server the title takes the chat's place; keep the chat first, so it
        # survives an idle unload or a restart. (Umbrel patch)
        from agent.chat_completion_local import keep_chat_before_title
        keep_chat_before_title(main_runtime)
    try:
        # Use the provider's default temperature instead of forcing 0.3.
"""


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(
            f"Expected upstream {what} anchor not found exactly once: upstream changed this code. "
            "Check whether it now answers this itself, and drop or update patch-umbrel-local-reuse.py."
        )
    return text.replace(old, new)


def patch(path: Path, *edits: tuple[str, str, str]) -> None:
    text = path.read_text(encoding="utf-8")
    for old, new, what in edits:
        text = replace_once(text, old, new, what)
    path.write_text(text, encoding="utf-8")


def main() -> None:
    patch(CAPABILITIES_PATH, (VISION_UNKNOWN, VISION_NOT_CATALOG, "managed model vision"))
    patch(SUPERVISOR_PATH,
          (SUPERVISOR_CLASS, SLOT_HELPERS + SUPERVISOR_CLASS, "slot helpers"),
          (SWEEP_ANCHOR, KEEP_METHODS + SWEEP_ANCHOR, "slot keeping"),
          (SWEEP_UNLOAD, SWEEP_KEEP_UNLOAD, "keep before idle unload"),
          (STOP_TERMINATE, STOP_KEEP_TERMINATE, "keep before stop"))
    patch(PRESETS_PATH, (PRESET_LAZY, PRESET_SLOTS_LAZY, "slot save path"))
    patch(LOCAL_PATH, (LOCAL_NOTICE, LOCAL_RESTORE + LOCAL_NOTICE, "restore kept slot"))
    patch(HELPERS_PATH, (HELPERS_OPEN, HELPERS_RESTORE_OPEN, "restore before request"))
    patch(TITLE_PATH, (TITLE_CALL, TITLE_KEEP_CALL, "keep the chat before its title"))


if __name__ == "__main__":
    main()
