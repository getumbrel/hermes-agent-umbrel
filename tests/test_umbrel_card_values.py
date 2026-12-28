"""A card the agent's browser filled in hides its number and its code, and no ordinary text.

Runs on the patched image's Python, like the plugin suite: Hermes's own fill, on a checkout that's made
up here, its own scrub of what an agent reads and says, and its own browser for how the page looks. A
developer environment without Hermes skips these checks.
"""

import base64
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from agent import redact
    from agent.redact_phone_policy import redact_assistant_reply
    from agent.redaction.exact_stream import ExactValueStreamScrubber
    from agent.vault_login_classifier import build_fill_js
    from hermes_cli.browser_runtime import chromium_executable
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools import browser_vault_tool
else:
    redact = None

HIDDEN = "«redacted-vault-secret»"
CARD = {
    "card_number": "4242424242424242", "exp_month": "12", "exp_year": "2030", "cvc": "123",
    "cardholder_name": "Ada", "billing_postal_code": "95014",
}
FIELDS = ("cc-name", "cc-number", "cc-exp", "cc-csc", "postal-code")


@unittest.skipIf(redact is None, "Requires the Hermes image")
class CardValues(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(home))
        self.addCleanup(redact.clear_vault_redaction_values)

    def fill(self, secret, kind="payment", fields=FIELDS):
        """What the agent gets back from filling this in."""
        controls = [{"index": i, "type": "password" if field == "current-password" else "text", "autocomplete": field}
                    for i, field in enumerate(fields)]
        backend = SimpleNamespace(name="local", display_name="Local", resolve_secret=lambda _: secret,
                                  resolve_password=lambda _: secret["password"])
        with mock.patch.multiple(
                browser_vault_tool, _typing_channel=lambda _: None,
                _eval_js=lambda *_: {"success": True, "result": json.dumps(controls)},
                _js_write=lambda *_: {"success": True},
                _read_back=lambda _, fills, *__: {"success": True, "landed": len(fills)}):
            return json.loads(browser_vault_tool._fill_bound_page(
                backend, "vault-1", SimpleNamespace(kind=kind, identifier=None, identifier_type=None, has_otp=False),
                "https://shop.example", "task-1", "nonce"))

    def read(self, text):
        return redact.redact_sensitive_text(text, force=True)

    def test_what_an_agent_reads_and_says_after_paying_is_left_as_it_is(self):
        self.assertTrue(self.fill(CARD)["success"])
        for text in (
            "Dinner is at 12:30 on 12 December, 2030 at the latest, says Ada.",
            "Total $1,112.40, was $123.50. Arrives 12/12/2030 at 95014.",
            "Order 114-7123990-1122334, https://shop.example/track/1Z12312E0512345678",
            "MEDIA:/opt/data/my12vf1w/plan.md",
        ):
            with self.subTest(text):
                self.assertEqual(self.read(text), text)
                self.assertEqual(redact_assistant_reply(text), text)

    def test_the_number_is_hidden_however_the_page_shows_it(self):
        self.fill(CARD)
        self.fill({**CARD, "card_number": "3782 822463 10005", "cvc": "7373"})
        for number in ("4242424242424242", "4242 4242 4242 4242", "4242-4242-4242-4242",
                       "378282246310005", "3782 822463 10005", "3782-822463-10005"):
            with self.subTest(number):
                self.assertEqual(self.read(f"Card number: {number}, expires 12/30"),
                                 f"Card number: {HIDDEN}, expires 12/30")

    def test_the_code_is_hidden_on_its_own(self):
        self.fill(CARD)
        for shown in ("CVC 123", "cvc=123&name=Ada", '["Ada", "12/30", "123"]', "12/30,123", r"12/30\n123\n", "It's 123."):
            with self.subTest(shown):
                self.assertEqual(self.read(shown), shown.replace("123", HIDDEN))
        for number in ("11234", "2123", "$123.50", "1.123", "192.168.123.7"):
            with self.subTest(number):
                self.assertEqual(self.read(number), number)

    def test_what_a_command_prints_loses_the_number_and_nothing_else(self):
        self.fill(CARD)
        stream = ExactValueStreamScrubber()
        listing = "-rw-r--r-- 1 hermes hermes 41234 Dec 12 12:30 2030.csv\n"
        printed = stream.feed(listing + "4242 4242") + stream.feed(" 4242 4242\n") + stream.flush()
        self.assertEqual(printed, f"{listing}{HIDDEN}\n")

    def test_the_page_shows_the_number_and_the_code_as_dots(self):
        fills = [{"index": i, "token": field, "value": value} for i, (field, value) in enumerate(
            {"cc-name": "Ada", "cc-number": CARD["card_number"], "cc-exp": "12/30", "cc-csc": CARD["cvc"]}.items())]
        page = f"""{"".join(f"<input data-hermes-vault-slot-one={fill['index']}>" for fill in fills)}<p></p><script>
          {build_fill_js(fills, "null", "one")}
          document.querySelector("p").textContent = [...document.querySelectorAll("input")]
            .map((input) => input.value + " " + getComputedStyle(input).webkitTextSecurity).join(", ")
        </script>"""
        shown = subprocess.run(
            [chromium_executable(), "--headless", "--no-sandbox", "--dump-dom",
             f"data:text/html;base64,{base64.b64encode(page.encode()).decode()}"],
            capture_output=True, text=True, timeout=60, check=True).stdout
        self.assertIn("<p>Ada none, 4242424242424242 disc, 12/30 none, 123 disc</p>", shown)

    def test_a_password_is_still_hidden_wherever_it_is(self):
        self.fill({"password": "correct horse"}, kind="login", fields=("username", "current-password"))
        self.assertEqual(self.read("Signed in with xcorrect horsex"), f"Signed in with x{HIDDEN}x")


if __name__ == "__main__":
    unittest.main()
