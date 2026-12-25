"""An agent in a group reads what a file shared there is called, beside where it is.

Runs on the patched image's Python: the real notes on a turn's files, over a file Hermes keeps. A
developer environment without Hermes skips these checks.
"""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERMES = importlib.util.find_spec("hermes_cli") is not None


@unittest.skipUnless(HERMES, "Requires the Hermes image")
class GroupFileNames(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}))

    def kept(self, name):
        """Where Hermes keeps a file sent to an agent, and the short name it gives it."""
        from gateway.session_ingress_media import capture_native_media, short_media_path

        sent = self.home / "cache" / "documents" / name
        sent.parent.mkdir(parents=True, exist_ok=True)
        sent.write_text(f"What {name} says", encoding="utf-8")
        path = capture_native_media([str(sent)])[0]["path"]
        return path, str(short_media_path(Path(path)))

    def told(self, text):
        from agent.image_replay import shorten_attachment_notes

        row = {"role": "user", "content": text}
        shorten_attachment_notes([row])
        return row["content"]

    def test_each_file_in_a_group_is_told_by_its_name(self):
        (one, short_one), (two, short_two) = self.kept("budget 2025.txt"), self.kept("budget 2026.txt")
        self.assertNotIn("budget", short_one + short_two)
        self.assertEqual(
            self.told(f"Compare them\n[Shared attachment] file: {one}\n\n[Shared attachment] file: {two}\n"),
            f"Compare them\n[Shared attachment] file: {short_one} (budget 2025.txt)\n"
            f"\n[Shared attachment] file: {short_two} (budget 2026.txt)\n",
        )

    def test_a_file_in_a_chat_is_told_as_hermes_does(self):
        path, short = self.kept("notes.txt")
        self.assertEqual(
            self.told(f"[The user sent a text document: 'notes.txt'. The file is also saved at: {path}]"),
            f"[The user sent a text document: 'notes.txt'. The file is also saved at: {short}]",
        )


if __name__ == "__main__":
    unittest.main()
