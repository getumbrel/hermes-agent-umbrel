#!/usr/bin/env python3
"""Keep an agent's export as it is after its browser filled a saved card.

A vault fill registers the item's values so they never go back to the model
(agent/redact_vault_values.py, redact_registered_vault_values), and they stay registered until Hermes
restarts. Profile export force-redacts every text file it stages through the same
redact_sensitive_text, so the scrub meant for model egress ran over the agent's own files too. A
card's values include short, common ones (its expiry month, "12"; its holder's name), so after any
card fill an export came back with `"hue": 120` as `"hue": «redacted-vault-secret»0`, and its name and
notes rewritten. patch-umbrel-card-values.py leaves only the number and the code registered, and a
code can still turn up on its own in someone's files.

Two changes:

1. agent/redact_vault_values.py: redact_registered_vault_values leaves the text alone while OWN_FILES
   is set, which only an export does, for itself. What goes to a model meanwhile keeps the scrub.
2. hermes_cli/profiles_export_scrub.py: scrub_export_secrets sets it, over every pass it makes.
   Secret-shaped strings (keys, tokens) and stored secret envelopes are still scrubbed from the export.

Carried until upstream Hermes ships its own fix; then drop this file and its COPY and RUN lines in
the Dockerfile. Upstream issue: https://github.com/NousResearch/hermes-agent/issues/149596
On a Hermes bump, a failed apply here ("anchor not found") is the signal to check whether upstream
changed or fixed this. Check its release notes even when this applies cleanly: a fix made elsewhere
could leave these lines as they are.
"""

from pathlib import Path
import os


VAULT_VALUES_PATH = Path(os.environ.get("HERMES_VAULT_VALUES_PATH", "/opt/hermes/agent/redact_vault_values.py"))
EXPORT_SCRUB_PATH = Path(os.environ.get(
    "HERMES_EXPORT_SCRUB_PATH", "/opt/hermes/hermes_cli/profiles_export_scrub.py"
))

# 1. The switch, and the scrub it turns off.
IMPORTS = "import threading\n"
IMPORTS_CONTEXT = "import threading\nfrom contextvars import ContextVar\n"
LOCK = "_VAULT_REDACTION_LOCK = threading.Lock()\n"
LOCK_AND_SWITCH = LOCK + """# Set while a profile's own files are scrubbed for an export. The values guard what goes back to the
# model, and they include short ones (a card's code), so over the files they'd rewrite unrelated text
# (umbrel: patch-umbrel-export-vault-values).
OWN_FILES: ContextVar[bool] = ContextVar("vault_redaction_own_files", default=False)
"""
SCRUB = """    if not _VAULT_REDACTION_VALUES or not isinstance(text, str) or not text:
        return text
"""
SCRUB_UNLESS = """    if OWN_FILES.get() or not _VAULT_REDACTION_VALUES or not isinstance(text, str) or not text:
        return text
"""

# 2. The export sets it.
EXPORT_SCRUB = "def scrub_export_secrets(staged: Path) -> None:\n"
EXPORT_SCRUB_KEEPS = '''def scrub_export_secrets(staged: Path) -> None:
    """``_scrub_staged``, without the vault values a browser fill registered: they guard model egress, and
    a short one (a card's code) would rewrite unrelated text across the whole profile (umbrel:
    patch-umbrel-export-vault-values)."""
    from agent.redact_vault_values import OWN_FILES
    own_files = OWN_FILES.set(True)
    try:
        _scrub_staged(staged)
    finally:
        OWN_FILES.reset(own_files)


def _scrub_staged(staged: Path) -> None:
'''


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(f"Expected upstream {what} anchor not found exactly once")
    return text.replace(old, new)


def main() -> None:
    text = VAULT_VALUES_PATH.read_text(encoding="utf-8")
    text = replace_once(text, IMPORTS, IMPORTS_CONTEXT, "vault values imports")
    text = replace_once(text, LOCK, LOCK_AND_SWITCH, "vault values lock")
    text = replace_once(text, SCRUB, SCRUB_UNLESS, "vault value scrub")
    VAULT_VALUES_PATH.write_text(text, encoding="utf-8")

    text = EXPORT_SCRUB_PATH.read_text(encoding="utf-8")
    text = replace_once(text, EXPORT_SCRUB, EXPORT_SCRUB_KEEPS, "profile export scrub")
    EXPORT_SCRUB_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
