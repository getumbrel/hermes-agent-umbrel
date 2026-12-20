"""patch-umbrel-better-engine.py: a machine that fell back to a lesser llama.cpp build is told a
better one runs here now, so choosing a model again moves it up.

Run on the image's Python, like the plugin suites; on an arm64 build the machine reads as x64 Linux.
A developer environment without Hermes skips them.
"""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    import pm
    from hermes_cli.local_runtime import binaries
    from hermes_cli.web_routers import local_models
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
else:
    pm = None

GTX_1660 = "nvidia NVIDIA GeForce GTX 1660 SUPER"
TURING = ((7, 5),)
UMBREL_DRIVER = (13, 2)  # NVIDIA 595.91.07, what umbrelOS ships


@unittest.skipIf(pm is None, "needs Hermes (run on the image's Python)")
class BetterEngine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(Path(tmp.name) / "home"))
        binaries._CUDA_REASONS_LOGGED.clear()
        for where in ("pm.current_target", "pm.store.current_target", "pm.packages.current_target"):
            self.patch(where, return_value="linux-x64")
        self.patch("hermes_cli.web_routers.local_models._state_endpoint", return_value=None)

    def patch(self, where, **kwargs):
        patcher = mock.patch(where, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def status(self, *installed, vendor=GTX_1660, driver=UMBREL_DRIVER, gpus=TURING, section=None):
        """Hermes's status on a machine with these llama.cpp builds installed."""
        names = {binaries.BACKEND_PACKAGES[backend] for backend in installed}

        def found(name, allow_outdated=False):
            if name in names:
                return SimpleNamespace(version="12969", binary=Path(f"/opt/data/tools/{name}/llama-server"))
            return None

        self.patch("pm.installed_package", side_effect=found)
        self.patch("hermes_cli.local_runtime.bootstrap._detect_gpu_vendor", return_value=vendor)
        self.patch("hermes_platform.host.cuda_driver.cuda_driver_version", return_value=driver)
        self.patch("hermes_platform.host.cuda_driver.cuda_compute_capabilities", return_value=gpus)
        self.patch("hermes_cli.web_routers.local_models._runtime_section",
                   return_value={"enabled": True, "backend": "auto"} if section is None else section)
        shown = local_models.local_models_status()
        return shown["runtime_backend"], shown["update_available"]

    def test_a_gtx_16_card_on_the_vulkan_build_is_offered_cuda(self):
        # The machine in the report: it fell back to Vulkan before this image could run CUDA on it.
        self.assertEqual(self.status("vulkan"), ("vulkan", True))

    def test_the_cuda_build_installed_is_the_end_of_it(self):
        self.assertEqual(self.status("vulkan", "cuda"), ("cuda", False))
        self.assertEqual(self.status("cuda"), ("cuda", False))

    def test_an_older_driver_keeps_the_vulkan_build(self):
        # 12.4 can't compile the 12.8 build's kernels for Turing: Vulkan is the best that runs.
        self.assertEqual(self.status("vulkan", driver=(12, 4)), ("vulkan", False))

    def test_a_build_chosen_in_settings_stays(self):
        self.assertEqual(self.status("vulkan", section={"enabled": True, "backend": "vulkan"}),
                         ("vulkan", False))

    def test_integrated_graphics_on_vulkan_has_nothing_better(self):
        self.assertEqual(self.status("vulkan", vendor="intel", driver=None, gpus=()), ("vulkan", False))

    def test_the_cpu_build_on_a_graphics_card_is_offered_more(self):
        self.assertEqual(self.status("cpu", vendor="intel", driver=None, gpus=()), ("cpu", True))

    def test_shown_while_local_models_are_off(self):
        # Choosing a model turns them back on, and should land on the better build.
        self.assertEqual(self.status("vulkan", section={"enabled": False}), ("vulkan", True))

    def test_nothing_installed_is_not_an_update(self):
        self.assertEqual(self.status(), (None, False))

    def test_a_failed_check_is_not_an_update(self):
        self.patch("hermes_cli.local_runtime.binaries.resolve_backend",
                   side_effect=binaries.BinaryResolutionError("nothing pinned"))
        self.assertEqual(self.status("vulkan"), ("vulkan", False))

    def test_a_newer_pin_of_the_same_build_is_still_an_update(self):
        # Upstream's own case, untouched: the engine installed isn't the pinned one.
        names = {"llamacpp-vulkan"}
        self.patch("pm.installed_package", side_effect=lambda name, allow_outdated=False: (
            SimpleNamespace(version="12000", binary=Path("/x/llama-server"))
            if name in names and allow_outdated else None))
        self.patch("hermes_cli.local_runtime.bootstrap._detect_gpu_vendor", return_value="intel")
        self.patch("hermes_cli.web_routers.local_models._runtime_section",
                   return_value={"enabled": True, "backend": "auto"})
        shown = local_models.local_models_status()
        self.assertEqual((shown["runtime_backend"], shown["update_available"]), ("vulkan", True))


if __name__ == "__main__":
    unittest.main()
