"""Each GPU job stays short enough for its driver: 20 s on Intel's integrated graphics, and 2 s on
AMD since Linux 6.19.

Run on the image's Python, like the plugin suite. A developer environment without Hermes skips
these integration checks. The chips here are described the way the kernel does (/sys/class/kfd).
"""

import importlib.util
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from hermes_cli.local_runtime import presets
    from hermes_cli.local_runtime.estimator import HardwareBudget
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from test_umbrel_local_window import write_gguf
else:
    presets = None

GIB = 1 << 30
UMBRELOS = "7.3.4"  # umbrelOS 2.1's Linux
A_MINUTE = "10000,60000,10000,10000"


class Chip(NamedTuple):
    integrated: bool
    units: int
    simds: int  # in one unit
    mhz: int
    version: int


VEGA_8 = Chip(True, 8, 4, 2000, 90012)
RADEON_780M = Chip(True, 12, 2, 2700, 110003)
RADEON_8060S = Chip(True, 40, 2, 2900, 110501)
RX_580 = Chip(False, 36, 4, 1340, 80003)
RX_6800 = Chip(False, 60, 2, 2105, 100300)
RX_7900_XTX = Chip(False, 96, 2, 2500, 110000)

# A model's architecture, its attention heads and their size.
QWEN_4B = ("qwen35", 16, 256)
QWEN_27B = ("qwen35", 24, 256)
GEMMA_12B = ("gemma4", 16, 512)
LLAMA_8B = ("llama", 32, 128)


@unittest.skipIf(presets is None, "needs Hermes (run on the image's Python)")
class GpuJobs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(self.root))
        self.patch(mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root)}))
        # The cache for parked chats is sized from what's free just then.
        self.patch(mock.patch("hermes_cli.local_runtime.hardware._ram_bytes", return_value=(64 * GIB, 48 * GIB)))
        self.gguf = self.root / "models" / "Tiny-Window-Test.gguf"
        self.gguf.parent.mkdir()
        self.machines = 0

    def patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def machine(self, gpu, *chips, linux=UMBRELOS, lockup_timeout=None):
        """A machine with this graphics maker and these AMD chips. Returns what it has for models."""
        self.machines += 1
        sys_ = self.root / f"sys{self.machines}"
        # The processor comes first, without units.
        for i, chip in enumerate([Chip(True, 0, 0, 0, 0), *chips]):
            node = sys_ / f"class/kfd/kfd/topology/nodes/{i}"
            node.mkdir(parents=True)
            (node / "properties").write_text(
                f"cpu_cores_count 0\nsimd_count {chip.units * chip.simds}\nsimd_per_cu {chip.simds}\n"
                f"gfx_target_version {chip.version}\nmax_engine_clk_fcompute {chip.mhz}\n")
        if lockup_timeout is not None:
            option = sys_ / "module/amdgpu/parameters/lockup_timeout"
            option.parent.mkdir(parents=True)
            option.write_text(f"{lockup_timeout}\n")
        self.patch(mock.patch.object(presets, "_SYS", sys_))
        self.patch(mock.patch("os.uname", return_value=os.uname_result(
            ("Linux", "umbrel", linux, "#1 SMP", "x86_64"))))
        self.patch(mock.patch("hermes_platform.host.facts.gpu_class", return_value=gpu))
        integrated = all(chip.integrated for chip in chips)
        return HardwareBudget(
            total_device_bytes=64 * GIB, usable_vram_bytes=48 * GIB, ram_available_bytes=48 * GIB,
            uma=integrated, platform="linux", gpu_name="" if integrated else "AMD Radeon RX 6800 (RADV NAVI21)")

    def preset(self, budget, model=QWEN_4B, *, window=None, sees=False):
        write_gguf(self.gguf, *model)
        projector = self.gguf.with_name("mmproj-Tiny-Window-Test-F16.gguf")
        projector.write_bytes(b"GGUF") if sees else projector.unlink(missing_ok=True)
        entry = presets.preset_for_model(self.gguf, budget, set(), requested_window=window)
        self.assertEqual("mmproj" in entry.keys, sees)
        return entry

    def reads(self, budget, model=QWEN_4B, **kw):
        """The window a model gets, and how much of it the model reads at once."""
        entry = self.preset(budget, model, **kw)
        self.assertEqual(entry.keys["ctx-size"], str(entry.window))
        return entry.window, int(entry.keys["ubatch-size"])

    def test_the_time_amds_driver_gives_a_job(self):
        for linux, option, seconds in (
            # The kernel's own, as the option is empty or not there.
            ("6.12.48-umbrel", "", 60), ("6.16.9", None, 60), ("6.17.0-rc1", "", 10), ("6.18.2+deb14", "", 10),
            ("6.19.0", "", 2), (UMBRELOS, "", 2), (UMBRELOS, None, 2), ("10.0.1", "", 2),
            # The second time is the one for compute, which llama.cpp's jobs are.
            (UMBRELOS, A_MINUTE, 60), (UMBRELOS, "10000,500", 0.5), ("6.12.48", "10000,30000", 30),
            # One time alone is for compute too since 6.19.
            (UMBRELOS, "10000", 10), ("6.18.2", "5000", 10), ("6.12.48", "5000", 60),
            # 0 is the kernel's own, and a negative time is no limit at all.
            (UMBRELOS, "0", 2), (UMBRELOS, "10000,0", 2), (UMBRELOS, "-1", None), (UMBRELOS, "10000,-1,10000", None),
            (UMBRELOS, "what", 2),
        ):
            with self.subTest(linux=linux, option=option):
                self.machine("amd", VEGA_8, linux=linux, lockup_timeout=option)
                self.assertEqual(presets._amd_job_seconds(), seconds)

    def test_an_amd_chip_reads_as_much_at_once_as_it_can_in_time(self):
        for chip, model, expected in (
            (VEGA_8, QWEN_4B, (65536, 128)), (VEGA_8, QWEN_27B, (65536, 64)), (VEGA_8, GEMMA_12B, (65536, 32)),
            (RADEON_780M, QWEN_4B, (262144, 256)), (RADEON_8060S, QWEN_4B, (262144, 1024)),
            (RADEON_8060S, GEMMA_12B, (262144, 256)), (RX_580, QWEN_4B, (221184, 128)),
            (RX_6800, GEMMA_12B, (65536, 128)), (RX_7900_XTX, QWEN_27B, (262144, 256)),
        ):
            with self.subTest(chip=chip, model=model):
                self.assertEqual(self.reads(self.machine("amd", chip), model), expected)

    def test_jobs_are_well_short_of_those_that_hung(self):
        # Tokens read at once, and the tokens they were compared with, when the driver cut in.
        for chip, model, at_once, tokens in (
            (VEGA_8, QWEN_27B, 512, 51_000),  # ggml-org/llama.cpp#26447
            (RX_7900_XTX, QWEN_27B, 2048, 104_000),  # ggml-org/llama.cpp#30010
            (RX_6800, GEMMA_12B, 2048, 16_384),  # NousResearch/hermes-agent#160345
        ):
            with self.subTest(chip=chip):
                window, ubatch = self.reads(self.machine("amd", chip), model)
                self.assertLess(window * ubatch, at_once * tokens / 3)

    def test_a_minute_gives_it_back(self):
        upstream = self.preset(self.machine("nvidia", RADEON_780M), sees=True).keys
        self.assertEqual(upstream["ubatch-size"], "2048")
        limited = self.preset(self.machine("amd", RADEON_780M), sees=True).keys
        self.assertNotEqual(limited, upstream)
        for allowed in (A_MINUTE, "-1"):
            self.assertEqual(
                self.preset(self.machine("amd", RADEON_780M, lockup_timeout=allowed), sees=True).keys, upstream)

    def test_a_short_window_is_read_faster(self):
        vega = self.machine("amd", VEGA_8)
        self.assertEqual(self.reads(vega, LLAMA_8B, window=65536), (65536, 128))
        self.assertEqual(presets._job_ubatch(10_000_000, 16384, 2048), 512)
        self.assertEqual(presets._job_ubatch(10_000_000, 16384, 256), 256)
        self.assertEqual(presets._job_ubatch(1, 262144, 2048), 32)

    def test_a_model_is_priced_at_the_window_it_gets(self):
        write_gguf(self.gguf, *QWEN_4B)
        prices = [presets._launch_footprint(self.gguf, self.machine(gpu, VEGA_8)) for gpu in ("amd", "intel", "nvidia")]
        self.assertEqual(prices[0], prices[1])
        self.assertLess(prices[0], prices[2])

    def test_two_chips(self):
        # A Ryzen's own graphics beside a card: each reads as if it were alone.
        for first, second in ((VEGA_8, RX_6800), (RX_6800, VEGA_8)):
            both = self.machine("amd", first, second)
            self.assertEqual(self.reads(both), self.reads(self.machine("amd", RX_6800)))
            both = self.machine("amd", first, second)
            on_ryzen = replace(both, uma=True, gpu_name="")
            self.assertEqual(self.reads(on_ryzen), (65536, 128))

    def test_an_unknown_chip_is_taken_for_a_slow_one(self):
        unknown = self.machine("amd")
        self.assertEqual(self.reads(unknown), (65536, 128))
        # One whose description can't be read, as a container isn't given it.
        with mock.patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertEqual(presets._amd_chip(True), (2e12, False))

    def test_a_large_picture_is_made_smaller_where_it_takes_too_long(self):
        def largest(chip, model, **kw):
            return self.preset(self.machine("amd", chip, **kw), model, sees=True).keys.get("image-max-tokens")

        self.assertEqual(largest(VEGA_8, QWEN_4B), "1490")
        self.assertEqual(largest(VEGA_8, GEMMA_12B), "662")
        # The chip reads the largest picture there is.
        self.assertIsNone(largest(RADEON_780M, QWEN_4B))
        self.assertIsNone(largest(RX_6800, GEMMA_12B))
        self.assertIsNone(largest(VEGA_8, QWEN_4B, lockup_timeout=A_MINUTE))
        # Other models have sizes of their own.
        self.assertIsNone(largest(VEGA_8, LLAMA_8B))

    def test_pictures_sent_together_take_no_longer_than_a_large_one(self):
        # Gemma 4 reads those of one size in one job, up to 1024 tokens of them.
        keys = self.preset(self.machine("amd", VEGA_8), GEMMA_12B, sees=True).keys
        self.assertEqual(keys["mtmd-batch-max-tokens"], keys["image-max-tokens"])
        self.assertNotIn(
            "mtmd-batch-max-tokens", self.preset(self.machine("amd", RX_6800), GEMMA_12B, sees=True).keys)

    def test_a_small_picture_fits_what_gemma_reads_at_once(self):
        # Gemma 4 makes one 70 tokens, and some of its sizes read a picture in one go.
        for gpu, chip in (("amd", VEGA_8), ("intel", VEGA_8)):
            keys = self.preset(self.machine(gpu, chip), GEMMA_12B, sees=True).keys
            self.assertEqual((keys["ubatch-size"], keys["image-min-tokens"]), ("32", "16"))
        self.assertNotIn("image-min-tokens", self.preset(self.machine("amd", RX_6800), GEMMA_12B, sees=True).keys)
        self.assertNotIn("image-min-tokens", self.preset(self.machine("amd", VEGA_8), QWEN_27B, sees=True).keys)
        self.assertNotIn("image-min-tokens", self.preset(self.machine("amd", VEGA_8), GEMMA_12B).keys)

    def test_intels_integrated_graphics(self):
        # About 2M pairs a job at the full window, half of what held on an N150, whatever the model.
        pairs = presets._INTEL_IGPU_JOB_PAIRS
        self.assertEqual(presets._job_ubatch(pairs, 16384, 2048), 128)
        self.assertEqual(presets._job_ubatch(pairs, 24576, 2048), 64)
        intel = self.machine("intel")
        for model in (LLAMA_8B, QWEN_4B, GEMMA_12B):
            for asked in (None, 98304, 262144):
                self.assertEqual(self.reads(intel, model, window=asked), (65536, 32))

    def test_other_graphics_keep_upstreams_own(self):
        for gpu, changes in (("nvidia", {}), ("apple_silicon", {}), ("none", {}),
                             # A discrete Intel card has its own memory, and is far quicker per job.
                             ("intel", {"uma": False, "gpu_name": "Intel(R) Arc(tm) B580 Graphics"}),
                             ("nvidia", {"uma": False, "gpu_name": "NVIDIA GeForce RTX 4070"})):
            with self.subTest(gpu=gpu, **changes):
                self.assertEqual(self.reads(replace(self.machine(gpu, VEGA_8), **changes)), (262144, 2048))

    def test_a_model_on_the_processor_keeps_its_window(self):
        for gpu in ("amd", "intel"):
            # It reads 128 tokens at once for another reason: see patch-umbrel-head-start.py.
            self.assertEqual(self.reads(replace(self.machine(gpu, VEGA_8), cpu_engine=True)), (262144, 128))

    def test_the_engine_packs_few_operations_into_a_job(self):
        from hermes_cli.local_runtime.processes import server_child_env

        self.assertEqual(server_child_env(os.environ).get("GGML_VK_MAX_NODES_PER_SUBMIT"), "16")


if __name__ == "__main__":
    unittest.main()
