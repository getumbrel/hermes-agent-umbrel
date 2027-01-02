"""Exercise the patched image's real export scrubber after a vault fill.

Run on the image's Python, like the plugin suite. A developer environment without
Hermes skips these integration checks.
"""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

if importlib.util.find_spec("hermes_cli") is not None:
    from agent import redact
    from agent.redact_secret_sources import publish_secret_source_values
    from hermes_cli.profiles import _scrub_export_secrets
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
else:
    redact = None


@unittest.skipIf(redact is None, "Requires the Hermes image")
class ExportAfterVaultFill(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(self.root))
        self.addCleanup(redact.clear_vault_redaction_values)
        for value in ("12", "2030", "Ada"):
            redact.register_vault_redaction_value(value)

    def test_export_preserves_unrelated_values_but_model_output_still_redacts_them(self):
        path = self.root / "agent.json"
        original = '{"name": "Ada", "hue": 120, "notes": "Expires 12/2030"}\n'
        path.write_text(original)
        _scrub_export_secrets(self.root)
        self.assertEqual(path.read_text(), original)
        self.assertEqual(json.loads(path.read_text())["hue"], 120)
        model_output = redact.redact_sensitive_text(original, force=True)
        self.assertIn("«redacted-vault-secret»", model_output)
        self.assertNotIn("Ada", model_output)
        self.assertNotIn("2030", model_output)

    def test_an_agents_settings_keep_their_values_too(self):
        # Hermes scrubs config.yaml field by field, on a path of its own.
        path = self.root / "config.yaml"
        original = "display:\n  hue: 120\n  greeting: Good evening, Ada\nbirthday: 12 May 2030\n"
        path.write_text(original)
        _scrub_export_secrets(self.root)
        self.assertEqual(path.read_text(), original)
        # And what goes to the model is scrubbed again once the export is done.
        self.assertNotIn("Ada", redact.redact_sensitive_text(original, force=True))

    def test_export_still_masks_api_keys_and_secret_envelopes(self):
        key = "sk-" + "aBcDeFgHiJkLmNoPqRsTuVwXyZ" * 2
        path = self.root / "config.json"
        path.write_text(json.dumps({
            "api_key": key,
            "saved": {"encoding": "plain", "value": "opaque-fixture-credential"},
            "hue": 120,
        }))
        _scrub_export_secrets(self.root)
        result = json.loads(path.read_text())
        self.assertNotIn(key, path.read_text())
        self.assertEqual(result["saved"], {"encoding": "plain", "value": "***"})
        self.assertEqual(result["hue"], 120)

    def test_scrubbing_a_staged_symlink_does_not_rewrite_the_source(self):
        source = self.root / "source.json"
        original = '{"saved": {"encoding": "plain", "value": "fixture-credential"}, "hue": 120}'
        source.write_text(original)
        stage = self.root / "staged"
        stage.mkdir()
        link = stage / "config.json"
        link.symlink_to(source)
        _scrub_export_secrets(stage)
        self.assertEqual(source.read_text(), original)
        self.assertFalse(link.is_symlink())
        self.assertEqual(json.loads(link.read_text())["saved"]["value"], "***")

    def test_external_secret_source_values_stay_masked_in_exports_and_model_output(self):
        fixture = "mock-opaque-credential"
        publish_secret_source_values(self.root, {"APP_PASSWORD": fixture})
        self.addCleanup(publish_secret_source_values, self.root, {})
        path = self.root / "notes.txt"
        path.write_text(f"Ada used {fixture}")
        _scrub_export_secrets(self.root)
        self.assertEqual(path.read_text(), "Ada used «redacted:secret-source»")
        self.assertNotIn(fixture, redact.redact_sensitive_text(fixture, force=True))


if __name__ == "__main__":
    unittest.main()
