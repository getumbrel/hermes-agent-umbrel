#!/usr/bin/env python3
"""Hide a saved card's number and code from an agent, and nothing else.

What Hermes fills in for an agent, the agent never sees: Hermes remembers the values, and blanks them
out of all the agent reads and says until Hermes restarts (agent/redact_vault_values.py). Of a card it
remembered every value, and most of those are in ordinary text. Once an agent had paid with a card that
expires in December 2030, its "Dinner is at 12:30" was kept as "Dinner is at «redacted-vault-secret»:30",
the prices and dates on the pages it read were missing digits, and a file it made in a folder with "12"
in its name was never found.

Three changes:

1. tools/browser_vault_tool.py: what's remembered of a card is its number, also in the groups a checkout
   shows it in, and its code. Its month, year, name and postal code aren't secrets.
2. agent/redact_vault_values.py: a code, or any number that short, is blanked out only on its own, so
   the code 123 leaves 11234 and $123.50 as they are.
3. agent/vault_login_classifier.py: the page shows the number and the code as dots, the way it shows a
   password.

Carried until upstream Hermes ships its own fix; then drop this file, its COPY and RUN lines in the
Dockerfile, and tests/test_umbrel_card_values.py.
Upstream issue: https://github.com/NousResearch/hermes-agent/issues/120655
On a Hermes bump, a failed apply here ("anchor not found") is the signal to check whether upstream
changed or fixed this. Check its release notes even when this applies cleanly: a fix made elsewhere
could leave these lines as they are.
"""

from pathlib import Path
import os


VAULT_TOOL_PATH = Path(os.environ.get("HERMES_BROWSER_VAULT_TOOL_PATH", "/opt/hermes/tools/browser_vault_tool.py"))
VAULT_VALUES_PATH = Path(os.environ.get("HERMES_VAULT_VALUES_PATH", "/opt/hermes/agent/redact_vault_values.py"))
VAULT_PAGE_PATH = Path(os.environ.get("HERMES_VAULT_PAGE_PATH", "/opt/hermes/agent/vault_login_classifier.py"))

# 1. What's remembered of a card.
FILL = "def _fill_bound_page(backend: Any, handle: str, meta: Any, page_origin: str, effective_task_id: str,\n"
CARD_SECRETS = r'''def _card_secrets(secret: dict[str, Any]) -> list[str]:
    """What's secret of a card: its number, as saved and in the groups a checkout shows it in, and its
    code (umbrel: patch-umbrel-card-values)."""
    number = str(secret.get("card_number") or "")
    digits = re.sub(r"\D", "", number)
    # American Express and Diners Club group theirs 4-6-5 and 4-6-4, every other card by four.
    groups = [digits[:4], digits[4:10], digits[10:]] if len(digits) in (14, 15) else re.findall(r"\d{1,4}", digits)
    return [number, digits, " ".join(groups), "-".join(groups), str(secret.get("cvc") or "")]


'''
REGISTER = '''    # Address values are not secrets but the card fields are: register every payment value.
    for value in (secret.values() if meta.kind == "payment" else [secret.get("password", "")]):
'''
REGISTER_SECRETS = '''    # Address values are not secrets, and neither are a card's month, year, name and postal code.
    for value in (_card_secrets(secret) if meta.kind == "payment" else [secret.get("password", "")]):
'''

# 2. Where a code counts.
IMPORTS = "import threading\n"
IMPORTS_RE = "import re\nimport threading\n"
VALUES = '''def vault_values(scope: str) -> tuple[str, ...]:
    """The vault values registered for the profile home *scope*, longest first (a substring never
    shadows its superstring)."""
    with _VAULT_REDACTION_LOCK:
        bucket = _VAULT_REDACTION_VALUES.get(scope)
        return tuple(sorted(bucket, key=len, reverse=True)) if bucket else ()
'''
VALUES_AND_CODES = '''def vault_values(scope: str, *, codes: bool = False) -> tuple[str, ...]:
    """The vault values registered for the profile home *scope*, longest first (a substring never
    shadows its superstring). Without the codes, like a card's: numbers that short are in other
    numbers too, so they count only on their own. ``codes=True`` gives those (umbrel:
    patch-umbrel-card-values)."""
    with _VAULT_REDACTION_LOCK:
        values = [v for v in _VAULT_REDACTION_VALUES.get(scope, ()) if (v.isdigit() and len(v) < 6) is codes]
    return tuple(sorted(values, key=len, reverse=True))
'''
SCRUB = '''            text = text.replace(value, REDACTED_VAULT_VALUE)
    return text
'''
SCRUB_CODES = r'''            text = text.replace(value, REDACTED_VAULT_VALUE)
    for code in vault_values(vault_scope(), codes=True):
        if code in text:  # 123, not the 123 in 11234 or $123.50
            text = re.sub(rf"(?<!\d)(?<!\d\.){code}(?!\d|\.\d)", REDACTED_VAULT_VALUE, text)
    return text
'''

# 3. How the page shows them.
WRITE = '''      el.focus();
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
'''
WRITE_AS_DOTS = '''      el.focus();
      // A card's number and code show as dots, the way a password does (umbrel: patch-umbrel-card-values).
      if (f.token === "cc-number" || f.token === "cc-csc") el.style.webkitTextSecurity = "disc";
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
'''


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(f"Expected upstream {what} anchor not found exactly once")
    return text.replace(old, new)


def main() -> None:
    text = VAULT_TOOL_PATH.read_text(encoding="utf-8")
    text = replace_once(text, FILL, CARD_SECRETS + FILL, "vault fill")
    text = replace_once(text, REGISTER, REGISTER_SECRETS, "vault fill registration")
    VAULT_TOOL_PATH.write_text(text, encoding="utf-8")

    text = VAULT_VALUES_PATH.read_text(encoding="utf-8")
    text = replace_once(text, IMPORTS, IMPORTS_RE, "vault values imports")
    text = replace_once(text, VALUES, VALUES_AND_CODES, "vault values reader")
    text = replace_once(text, SCRUB, SCRUB_CODES, "vault value scrub")
    VAULT_VALUES_PATH.write_text(text, encoding="utf-8")

    text = VAULT_PAGE_PATH.read_text(encoding="utf-8")
    text = replace_once(text, WRITE, WRITE_AS_DOTS, "vault fill script")
    VAULT_PAGE_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
