"""GTX 16 and RTX 20 cards run local models on CUDA with the driver umbrelOS ships (13.2).

Run on the image's Python, like the plugin suite; on an arm64 build the machine reads as x64 Linux.
A developer environment without Hermes skips these integration checks.
"""

import importlib.util
import unittest
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    import pm
    from hermes_cli.local_runtime import binaries
else:
    pm = None

GTX_1660 = "nvidia NVIDIA GeForce GTX 1660 SUPER"
RTX_3060 = "nvidia NVIDIA GeForce RTX 3060"
RELEASES = "https://github.com/ggml-org/llama.cpp/releases/download/"


@unittest.skipIf(pm is None, "needs Hermes (run on the image's Python)")
class CudaOnEveryDriver(unittest.TestCase):
    def setUp(self):
        # Hermes reads the machine's target in three places; this one is x64 Linux.
        for where in ("pm.current_target", "pm.store.current_target", "pm.packages.current_target"):
            target = mock.patch(where, return_value="linux-x64")
            target.start()
            self.addCleanup(target.stop)
        self.package = pm.get_package("llamacpp-cuda")
        self.lock = pm.Lockfile(pm.paths.lockfile_path())
        self.version = self.lock.version("llamacpp-cuda")

    def backends(self, vendor, driver, capabilities):
        """The order auto tries llama.cpp's builds in, on a machine with this driver and these GPUs."""
        binaries._CUDA_REASONS_LOGGED.clear()
        with mock.patch("hermes_platform.host.cuda_driver.cuda_driver_version", return_value=driver), \
                mock.patch("hermes_platform.host.cuda_driver.cuda_compute_capabilities",
                           return_value=capabilities):
            order = binaries._candidates("auto", vendor, "linux-x64")
            reason = binaries._pinned_cuda_driver_reason()
        return order, reason

    def test_x64_linux_installs_the_cuda_12_8_build(self):
        names = [a["url"].removeprefix(f"{RELEASES}b{self.version}/") for a in
                 self.lock.artifacts("llamacpp-cuda", "linux-x64")]
        self.assertEqual(names[:2], [f"llama-b{self.version}-bin-ubuntu-cuda-12.8-x64.tar.gz",
                                     f"cudart-llama-b{self.version}-bin-ubuntu-cuda-12.8-x64.tar.gz"])
        self.assertTrue(names[2].endswith("libgomp1_12-20220319-1ubuntu1_amd64.deb"), names[2])
        # What PM fetches is what the lock pins.
        self.assertEqual(self.package.fetch_urls(self.version, "linux-x64"),
                         [a["url"] for a in self.lock.artifacts("llamacpp-cuda", "linux-x64")])

    def test_other_targets_keep_upstreams_build(self):
        for target in ("linux-arm64", "win32-x64", "win32-arm64"):
            urls = [a["url"] for a in self.lock.artifacts("llamacpp-cuda", target)]
            self.assertTrue(any("cuda-13.5" in url for url in urls), (target, urls))
            self.assertEqual(self.package.fetch_urls(self.version, target), urls)
            self.assertEqual(self.package.toolkit(self.version, target), (13, 5))

    def test_a_gtx_16_card_on_umbrelos_driver_runs_on_cuda(self):
        # 595.91.07 supports CUDA 13.2; the 13.5 build's PTX needed 13.5 there.
        order, reason = self.backends(GTX_1660, (13, 2), ((7, 5),))
        self.assertIsNone(reason)
        self.assertEqual(order[0], "cuda")
        self.assertEqual(binaries.resolve_backend("auto", gpu_vendor=GTX_1660), "cuda")

    def test_rtx_30_and_newer_stay_on_cuda(self):
        for driver in ((13, 2), (13, 5), (12, 8)):
            self.assertEqual(self.backends(RTX_3060, driver, ((8, 6),)), (("cuda", "vulkan", "cpu"), None))

    def test_an_older_12_driver_runs_the_cards_the_build_has_code_for(self):
        # 12.x drivers load a 12.8 build without its PTX (minor version compatibility); 13.5's
        # build needed a 13.x driver on every card.
        self.assertEqual(self.backends(RTX_3060, (12, 4), ((8, 6),)), (("cuda", "vulkan", "cpu"), None))
        order, reason = self.backends(GTX_1660, (12, 4), ((7, 5),))
        self.assertEqual(order, ("vulkan", "cpu", "cuda"))
        self.assertIn("needs an NVIDIA driver that supports CUDA 12.8 for a GPU of compute capability 7.5",
                      reason)

    def test_a_driver_older_than_cuda_12_falls_back(self):
        order, reason = self.backends(RTX_3060, (11, 8), ((8, 6),))
        self.assertEqual(order, ("vulkan", "cpu", "cuda"))
        self.assertIn("needs an NVIDIA driver that supports CUDA 12,", reason)

    def test_the_build_reaches_back_to_maxwell(self):
        # Its PTX starts at 5.0, so a 13.x driver compiles it for anything it drives.
        self.assertIsNone(self.package.driver_reason(self.version, (12, 4), ((8, 9), (12, 0))))
        self.assertIn("compute capability 6.1",
                      self.package.driver_reason(self.version, (12, 4), ((6, 1),)))
        self.assertIn("no code for a GPU of compute capability 3.7",
                      self.package.driver_reason(self.version, (12, 4), ((3, 7),)))


if __name__ == "__main__":
    unittest.main()
