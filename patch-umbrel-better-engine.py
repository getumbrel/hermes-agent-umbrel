"""Count a better llama.cpp build for this machine as an update, so a machine that fell back moves up.

Hermes picks the build to install by asking which ones can run here, best first, and serves models
with the first one installed. Its status (GET /api/local-models/status) sets ``update_available``
only when Hermes has pinned a newer tag of the build that's installed. So a machine that fell back
stayed on its fallback after an image could run the better build: GTX 16 and RTX 20 cards ran on
the integrated graphics (or the CPU) once patch-umbrel-cuda-12.py let them run on CUDA, because
the Vulkan build was what got installed.

hermes_cli/web_routers/local_models.py, _local_models_status: ``update_available`` is also true
when Hermes chooses the build (the backend is "auto") and it would now install another backend's
build than the one serving. Hermes's own app installs it from its update offer, and Murmur
installs it the next time someone chooses a model on this machine. Either way the install job
switches the running server over. Shown whether or not the local runtime is on, since a machine
with a build installed has run local models.

Carried until upstream reports a better build as an update; then drop this file and its COPY and
RUN lines in the Dockerfile. Check on every Hermes bump: a failed apply here ("anchor not found")
means upstream changed this code.
"""

from pathlib import Path
import os


ROUTES_PATH = Path(
    os.environ.get("HERMES_LOCAL_MODELS_PATH", "/opt/hermes/hermes_cli/web_routers/local_models.py")
)

HELPER_ANCHOR = """@router.get("/api/local-models/status")
def local_models_status(profile: Optional[str] = None):
"""
HELPER = '''def _better_engine(section: dict, engine) -> bool:
    """Whether Hermes, choosing the build itself, would now install another backend's build than
    the one serving: a machine that fell back can run a better one. (Umbrel patch; see
    patch-umbrel-better-engine.py)"""
    if engine is None or str(section.get("backend") or "auto") != "auto":
        return False
    return _quiet(lambda: binaries.resolve_backend("auto"), engine.backend,
                  debug="better-engine check failed") != engine.backend


'''

UPDATE = """        "update_available": bool(section.get("enabled") and engine is not None and current is None),
"""
UPDATE_BETTER = """        "update_available": bool(section.get("enabled") and engine is not None and current is None)
        or _better_engine(section, engine),  # (Umbrel patch)
"""


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(
            f"Expected upstream {what} anchor not found exactly once: upstream changed this code. "
            "Check whether it now reports a better build as an update, and drop or update "
            "patch-umbrel-better-engine.py."
        )
    return text.replace(old, new)


def main() -> None:
    text = ROUTES_PATH.read_text(encoding="utf-8")
    text = replace_once(text, HELPER_ANCHOR, HELPER + HELPER_ANCHOR, "better engine helper")
    text = replace_once(text, UPDATE, UPDATE_BETTER, "update available")
    ROUTES_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
