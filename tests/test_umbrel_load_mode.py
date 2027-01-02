"""The Vulkan engine loads models through mmap; the others keep Hermes's direct I/O.

Run on the image's Python, like the plugin suite. A developer environment without Hermes skips
these integration checks.
"""

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from hermes_cli.local_runtime import supervisor
else:
    supervisor = None

CURRENT = "-lm, --load-mode MODE\n  - mmap: memory-map model\n  - dio: use DirectIO if available"
OLDER = "-dio, --direct-io  use DirectIO if available"


@unittest.skipIf(supervisor is None, "needs Hermes (run on the image's Python)")
class LoadMode(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for cached in (supervisor._engine_help, supervisor._direct_io_args):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)

    def launch(self, library, help_text):
        """The command Hermes starts an engine with, given the library beside it and its --help."""
        engine = self.root / (library or "cpu")
        engine.mkdir()
        if library:
            (engine / f"lib{library}.so").touch()
        commands = []

        def spawn(argv, **_kwargs):
            commands.append(argv)
            return SimpleNamespace(pid=123, poll=lambda: 0), None

        with mock.patch.object(supervisor, "runtimes_root", return_value=self.root / "runtime"), \
                mock.patch.object(supervisor, "spawn_server", spawn), \
                mock.patch.object(supervisor.subprocess, "run",
                                  lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, help_text, "")):
            sup = supervisor.LlamaServerSupervisor(engine / "llama-server", self.root / "models", port=19001)
            with mock.patch.object(sup, "_write_state"):
                sup._spawn()
                sup.stop()
        return commands[0]

    def mode(self, command):
        return command[command.index("--load-mode") + 1]

    def test_vulkan_maps_the_model(self):
        command = self.launch("ggml-vulkan", CURRENT)
        self.assertEqual(self.mode(command), "mmap")
        self.assertEqual(command.count("--load-mode"), 1)

    def test_other_engines_keep_direct_io(self):
        self.assertEqual(self.mode(self.launch("ggml-cuda", CURRENT)), "dio")
        self.assertEqual(self.mode(self.launch(None, CURRENT)), "dio")

    def test_an_older_engine(self):
        # Before --load-mode, an engine used direct I/O only when told to.
        vulkan, cuda = self.launch("ggml-vulkan", OLDER), self.launch("ggml-cuda", OLDER)
        self.assertNotIn("-dio", vulkan)
        self.assertNotIn("--load-mode", vulkan)
        self.assertIn("-dio", cuda)


if __name__ == "__main__":
    unittest.main()
