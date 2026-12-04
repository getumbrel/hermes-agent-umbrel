import os
from pathlib import Path
import re

CONTEXT_FILE = Path(__file__).resolve().with_name("RUNTIME_CONTEXT.md")
DEFAULT_APP_NAME = "Hermes Agent"


def _app_name():
    name = " ".join(os.environ.get("UMBREL_APP_NAME", "").split())
    return name or DEFAULT_APP_NAME


def _load_runtime_context():
    text = CONTEXT_FILE.read_text(encoding="utf-8").strip()
    if not text:
        raise RuntimeError(f"{CONTEXT_FILE} is empty")
    return _format_context(text.replace("{{UMBREL_APP_NAME}}", _app_name()))


def _format_context(text):
    lines = text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and re.match(r"^#\s+", lines[0]):
        lines[0] = re.sub(r"^#\s+", "", lines[0]).rstrip(":")
        while len(lines) > 1 and not lines[1].strip():
            lines.pop(1)
    if lines:
        lines[0] = lines[0].rstrip(":") + ":"
    return "\n".join(lines).strip()


def register(ctx):
    # Once per chat, in the system prompt, rather than on every message: the context doesn't
    # change, and a copy on each message grew every chat by ~500 tokens a turn and kept local
    # models from reusing what they had already read.
    ctx.register_system_prompt_section("umbrel-runtime", _load_runtime_context())
