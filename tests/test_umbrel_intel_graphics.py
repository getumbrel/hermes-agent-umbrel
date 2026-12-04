"""On Intel's integrated graphics each GPU job stays short enough for its driver's 20 s cut-off.

Run on the image's Python, like the plugin suite. A developer environment without Hermes skips
these integration checks.
"""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from hermes_cli.local_runtime.estimator import HardwareBudget
    from hermes_cli.local_runtime.presets import preset_for_model
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from test_umbrel_local_window import write_gguf
else:
    preset_for_model = None

GIB = 1 << 30


@unittest.skipIf(preset_for_model is None, "needs Hermes (run on the image's Python)")
class ShortGpuJobsOnIntel(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(root))
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(root)})
        env.start()
        self.addCleanup(env.stop)
        self.gguf = root / "models" / "Tiny-Window-Test.gguf"
        self.gguf.parent.mkdir()
        write_gguf(self.gguf)

    def preset(self, gpu, window=None, *, uma=True):
        budget = HardwareBudget(total_device_bytes=16 * GIB, usable_vram_bytes=12 * GIB,
                                ram_available_bytes=12 * GIB, uma=uma, platform="linux")
        with mock.patch("hermes_platform.host.facts.gpu_class", return_value=gpu):
            return preset_for_model(self.gguf, budget, set(), requested_window=window)

    def ubatch(self, gpu, window, *, uma=True):
        return int(self.preset(gpu, window, uma=uma).keys["ubatch-size"])

    def test_the_jobs_shrink_as_the_window_grows(self):
        from hermes_cli.local_runtime.presets import _intel_igpu_ubatch

        # About 2M token pairs a job at the full window: half of what held on an N150.
        intel = HardwareBudget(total_device_bytes=16 * GIB, usable_vram_bytes=12 * GIB, ram_available_bytes=12 * GIB,
                               uma=True, platform="linux")
        with mock.patch("hermes_platform.host.facts.gpu_class", return_value="intel"):
            self.assertEqual(_intel_igpu_ubatch(intel, 16384, 2048), 128)
            self.assertEqual(_intel_igpu_ubatch(intel, 24576, 2048), 64)
            self.assertIsNone(_intel_igpu_ubatch(intel, 16384, 128))
        # Hermes's smallest window, and never below 32 past it.
        self.assertEqual(self.ubatch("intel", 65536), 32)
        self.assertEqual(self.ubatch("intel", 262144), 32)

    def test_the_window_stops_at_64k(self):
        from hermes_cli.local_runtime.presets import _launch_footprint

        # This model reads 256K and fits it; Intel's integrated graphics get 64K, asked or not.
        for asked in (None, 98304, 262144):
            entry = self.preset("intel", asked)
            self.assertEqual((entry.window, entry.keys["ctx-size"]), (65536, "65536"))
        # Everywhere else it keeps the whole window.
        self.assertEqual(self.preset("amd").window, 262144)
        self.assertEqual(self.preset("intel", uma=False).window, 262144)

        # Memory is priced at the window it gets.
        budget = HardwareBudget(total_device_bytes=16 * GIB, usable_vram_bytes=12 * GIB,
                                ram_available_bytes=12 * GIB, uma=True, platform="linux")
        prices = {}
        for gpu in ("intel", "amd"):
            with mock.patch("hermes_platform.host.facts.gpu_class", return_value=gpu):
                prices[gpu] = _launch_footprint(self.gguf, budget)
        self.assertLess(prices["intel"], prices["amd"])

    def test_other_graphics_keep_hermess_own(self):
        own = self.ubatch("amd", 65536)
        self.assertGreater(own, 128)
        self.assertEqual(self.ubatch("apple_silicon", 65536), own)
        # A discrete Intel card has its own memory, and is far quicker per job.
        self.assertEqual(self.ubatch("intel", 65536, uma=False), own)


if __name__ == "__main__":
    unittest.main()
