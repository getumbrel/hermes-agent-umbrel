"""Delete all of a local model, not only its own file.

Hermes deletes a model's file and leaves what came to the disk with it. Nothing shows that, or
removes it later:

1. Its companions. Since 1.0.8 Hermes also fetches the vision projector or the MTP head of a model
   from outside the catalog, as most of the ones Murmur offers are: 672 MB for Qwen3.5 4B, 1.4 GB
   for Qwen3.8 27B. Upstream leaves them on purpose, since one may be the person's own, "and nothing
   on disk says which" (sideload.py). The names do: Hermes calls a companion that it fetches after
   its model, <model id>.<the file's own name>, and declares it by that name, where one of the
   person's own is declared by its path.

2. What it had read, which patch-umbrel-local-reuse.py keeps while the model is out of memory: some
   hundred MB, with the words of a chat in it.

Both now go with the model, also when it's deleted while its companions still download. A companion
that a model here uses stays: Hermes lets another size of a model see through its projector.
umbrel-local-models-cont-init.sh clears what earlier deletes left.

Apply after patch-umbrel-local-reuse.py. The first part is carried until upstream fixes
https://github.com/NousResearch/hermes-agent/issues/180186, the second for as long as
that patch is. Check on every Hermes bump: a failed apply here ("anchor not found") means upstream
changed this code, maybe to fix it.
"""

from pathlib import Path
import os


def _hermes_file(env: str, relative: str) -> Path:
    return Path(os.environ.get(env, f"/opt/hermes/{relative}"))


SIDELOAD_PATH = _hermes_file("HERMES_SIDELOAD_PATH", "hermes_cli/local_runtime/sideload.py")
SUPERVISOR_PATH = _hermes_file("HERMES_SUPERVISOR_PATH", "hermes_cli/local_runtime/supervisor.py")
BOOTSTRAP_PATH = _hermes_file("HERMES_BOOTSTRAP_PATH", "hermes_cli/local_runtime/bootstrap.py")
ROUTES_PATH = _hermes_file("HERMES_LOCAL_MODELS_PATH", "hermes_cli/web_routers/local_models.py")

ADOPT_BESIDE = """def adopt_beside(src: Path, model_id: str) -> dict[str, Path]:
"""
FETCHED = r'''def fetched_for(model_id: str) -> list[Path]:
    """The companions Hermes fetched for ``model_id`` (local_models._fetch_browsed_companions), and
    none of the person's own. (Umbrel patch)"""
    from hermes_cli.local_runtime.bootstrap import assets_dir

    return [assets_dir() / name for name in load_declared().get(model_id, {}).values()
            if name.startswith(f"{model_id}.")]


# A fetched companion's name once its model is gone: the model's id ends in its quant. (Umbrel patch)
_FETCHED_RE = re.compile(rf"{_QUANT_TOKEN_RE.pattern}\.(.+)$", re.IGNORECASE)


def fetched_for_gone_models() -> list[Path]:
    """The companions Hermes fetched for models that aren't here any more. (Umbrel patch)"""
    from hermes_cli.local_runtime.bootstrap import assets_dir, models_dir
    from hermes_cli.local_runtime.gguf import model_id_from_stem

    # Every name counts, also one whose drive isn't plugged in, or whose parts aren't all here.
    here = tuple(f"{model_id_from_stem(path.stem)}." for path in models_dir().glob("*.gguf"))
    return [path for path in assets_dir().glob("*.gguf") if not path.name.startswith(here)
            and (fetched := _FETCHED_RE.search(path.name)) and companion_kind(fetched[1])]


def in_use(companion: Path) -> bool:
    """Whether a model here loads ``companion``. (Umbrel patch)"""
    from hermes_cli.local_runtime.bootstrap import staged_models

    return any(companion.samefile(used) for gguf in staged_models() for used in companions_for(gguf).values())


'''

KEEP_SLOT = """def keep_slot(post, model_id: str, *, holds_chat: bool, timeout_s: int = 120) -> None:
"""
SLOTS_OF_GONE_MODELS = '''def slots_of_gone_models() -> list[Path]:
    """What models that are gone, or were replaced, had read. (Umbrel patch)"""
    from hermes_cli.local_runtime.bootstrap import staged_model_ids

    here = {slot_file(model_id) for model_id in staged_model_ids()}
    # Also one that was being saved or taken back (<name>.saving, <name>.taken).
    return [path for path in slots_dir().glob("*.slot*") if f"{path.name.partition('.')[0]}.slot" not in here]


'''

PRESETS_STALE = """def _presets_stale() -> bool:
"""
CLEAR_LEFTOVERS = '''def clear_leftovers(companions: list[Path] | None = None) -> None:
    """Delete what a model that is gone left on disk: ``companions``, which Hermes fetched for it, and
    what it had read. Without ``companions``, those of every model that is gone. Best effort. (Umbrel patch)"""
    from hermes_cli.local_runtime import sideload, supervisor

    def unused_companions() -> list[Path]:
        fetched = sideload.fetched_for_gone_models() if companions is None else companions
        return [path for path in fetched if path.is_file() and not sideload.in_use(path)]

    for find in (unused_companions, supervisor.slots_of_gone_models):
        try:
            for path in find():
                path.unlink(missing_ok=True)
                logger.info("deleted %s, left by a model that is gone", path)
        except Exception as exc:
            logger.warning("what a model that is gone left was not deleted: %s", exc)


'''

FORGET = """    if catalog.find_entry_for_model(model_id) is None:
        sideload.forget(model_id)
    for path in files:
        path.unlink(missing_ok=True)
"""
FORGET_CLEAR = """    fetched = sideload.fetched_for(model_id)  # these go too (Umbrel patch)
""" + FORGET + """    await run_in_threadpool(bootstrap.clear_leftovers, fetched)
"""

DELETED_MEANWHILE = """        return  # deleted while its companions downloaded: declare nothing for a model that is gone
"""
DELETED_MEANWHILE_CLEAR = """        bootstrap.clear_leftovers([dest for _, dest, _ in rows.values()])  # (Umbrel patch)
""" + DELETED_MEANWHILE


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(
            f"Expected upstream {what} anchor not found exactly once: upstream changed this code. "
            "Check whether it now deletes what it fetched with a model, and drop or update patch-umbrel-local-delete.py."
        )
    return text.replace(old, new)


def patch(path: Path, *edits: tuple[str, str, str]) -> None:
    text = path.read_text(encoding="utf-8")
    for old, new, what in edits:
        text = replace_once(text, old, new, what)
    path.write_text(text, encoding="utf-8")


def main() -> None:
    patch(SIDELOAD_PATH, (ADOPT_BESIDE, FETCHED + ADOPT_BESIDE, "fetched companions"))
    patch(SUPERVISOR_PATH, (KEEP_SLOT, SLOTS_OF_GONE_MODELS + KEEP_SLOT, "leftover slots"))
    patch(BOOTSTRAP_PATH, (PRESETS_STALE, CLEAR_LEFTOVERS + PRESETS_STALE, "clearing leftovers"))
    patch(ROUTES_PATH,
          (FORGET, FORGET_CLEAR, "clear with a delete"),
          (DELETED_MEANWHILE, DELETED_MEANWHILE_CLEAR, "clear what a deleted model was downloading"))


if __name__ == "__main__":
    main()
