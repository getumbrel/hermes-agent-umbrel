"""patch-umbrel-local-delete.py: a local model that's deleted leaves nothing of itself on disk, and
umbrel-local-models-cont-init.sh clears what earlier deletes left as the container starts. Neither
touches what a model here uses, or what a person put there themselves.

Run on the image's Python, like the plugin suites. A developer environment without Hermes skips them.
"""

import asyncio
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from hermes_cli.local_runtime import bootstrap, catalog, sideload, supervisor
    from hermes_cli.web_routers import local_models
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
else:
    bootstrap = None

START_SCRIPT = Path(__file__).resolve().parent.parent / "umbrel-local-models-cont-init.sh"

MODEL = "Qwen3.5-4B-Q4_K_M"
BIGGER = "Qwen3.5-4B-Q6_K"  # the same model, in another quant
OTHER = "Qwen3.8-27B-Q8_0"


@unittest.skipIf(bootstrap is None, "needs Hermes (run on the image's Python)")
class DeletingALocalModel(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home = root / "data"
        self.home.mkdir()
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(self.home))
        # The start script drops to hermes with s6-setuidgid; here it stays the test's own user.
        shims = root / "bin"
        shims.mkdir()
        (shims / "s6-setuidgid").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (shims / "s6-setuidgid").chmod(0o755)
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home), "HERMES_PYTHON": sys.executable,
                                           "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        refresh = mock.patch.object(local_models, "_refresh_runtime")
        refresh.start()
        self.addCleanup(refresh.stop)
        self.assets = bootstrap.assets_dir()
        self.assets.mkdir(parents=True)
        self.slots = supervisor.slots_dir()
        self.slots.mkdir(parents=True)

    def model(self, model_id, **fetched):
        """A model Hermes downloaded, with the companions it fetched for it."""
        (bootstrap.models_dir() / f"{model_id}.gguf").write_bytes(b"GGUF " + model_id.encode())
        for kind, name in fetched.items():
            self.asset(f"{model_id}.{name}")
            sideload.declare(model_id, kind, f"{model_id}.{name}")

    def asset(self, *names):
        for name in names:
            (self.assets / name).write_bytes(b"GGUF companion")

    def slot(self, model_id, ending=""):
        """What a model has read, kept while it's out of memory."""
        (self.slots / (supervisor.slot_file(model_id) + ending)).write_bytes(b"a chat")

    def delete(self, model_id):
        self.assertEqual(asyncio.run(local_models.local_models_delete(model_id)), {"ok": True})

    def start(self):
        """The container starts. Returns what it says of it."""
        return subprocess.run(["sh", str(START_SCRIPT)], capture_output=True, text=True, check=True, cwd=self.home)

    def on_disk(self):
        folders = (bootstrap.models_dir(), self.assets, self.slots)
        return sorted(path.name for folder in folders for path in folder.iterdir() if not path.is_dir())

    def test_takes_all_that_came_with_it(self):
        self.model(MODEL, mmproj="mmproj-F16.gguf", mtp_head="mtp-Qwen3.5-4B-Q8_0.gguf")
        self.slot(MODEL)
        self.delete(MODEL)
        self.assertEqual(self.on_disk(), [])
        self.assertEqual(sideload.load_declared(), {})

    def test_leaves_the_others_theirs(self):
        self.model(OTHER, mmproj="mmproj-F16.gguf", mtp_head="mtp-Qwen3.8-27B-Q4_0.gguf")
        self.slot(OTHER)
        self.slot(OTHER, ".saving")
        others = self.on_disk()
        self.model(MODEL, mmproj="mmproj-F16.gguf")
        self.slot(MODEL)
        self.delete(MODEL)
        self.assertEqual(self.on_disk(), others)
        self.assertEqual(set(sideload.companions_for_model_id(OTHER)), {"mmproj", "mtp_head"})

    def test_takes_them_for_a_model_named_without_a_quant(self):
        self.model("tiny-vision", mmproj="mmproj-model-f16.gguf")
        self.delete("tiny-vision")
        self.assertEqual(self.on_disk(), [])

    def test_takes_them_for_one_thats_in_the_catalog_too(self):
        # Downloaded by its name on Hugging Face. Hermes keeps such a model's declaration as it's deleted.
        model_id = next(v.model_id for entry in catalog.CATALOG for v in entry.variants)
        self.model(model_id, mmproj="mmproj-F16.gguf")
        self.delete(model_id)
        self.assertEqual(self.on_disk(), [])

    def test_another_size_that_sees_through_its_projector_keeps_it(self):
        # Hermes lends it to one that has none of its own, such as one from before it fetched any.
        self.model(BIGGER)
        self.model(MODEL, mmproj="mmproj-F16.gguf")
        lent = f"{MODEL}.mmproj-F16.gguf"
        self.assertEqual(sideload.companions_for_model_id(BIGGER), {"mmproj": self.assets / lent})
        self.delete(MODEL)
        self.start()
        self.assertEqual(sideload.companions_for_model_id(BIGGER), {"mmproj": self.assets / lent})
        self.delete(BIGGER)
        self.start()
        self.assertEqual(self.on_disk(), [])

    def test_leaves_a_persons_own_files(self):
        own = self.home.parent / "my models"
        own.mkdir()
        for name in ("mine-Q4_K_M.gguf", "mmproj-mine-F16.gguf"):
            (own / name).write_bytes(b"GGUF")
        asyncio.run(local_models.local_models_sideload(local_models.SideloadBody(path=str(own / "mine-Q4_K_M.gguf"))))
        self.assertEqual(set(sideload.load_declared()["mine-Q4_K_M"]), {"mmproj"})
        # Put there by hand, under the names Hugging Face gives them.
        theirs = ["mmproj-F16.gguf", "mmproj-Qwen3-VL-8B-F16.gguf", "Qwen3-VL-8B.mmproj-Q8_0.gguf",
                  "Qwen3.5-4B-mmproj-BF16.gguf", "mtp-Qwen3.5-4B-Q8_0.gguf"]
        self.asset(*theirs)
        self.model(MODEL, mmproj="mmproj-F16.gguf")
        self.model("Qwen3-VL-8B")
        for model_id in ("mine-Q4_K_M", MODEL, "Qwen3-VL-8B"):
            self.delete(model_id)
        self.start()
        self.assertEqual(self.on_disk(), sorted(theirs))
        self.assertEqual(len(list(own.iterdir())), 2)

    def test_one_deleted_while_its_companions_download_leaves_none(self):
        self.model(MODEL)

        def download(job, plan):
            self.delete(MODEL)
            for _, dest, _ in plan:
                dest.write_bytes(b"GGUF companion")

        with mock.patch.object(local_models.hf_browse, "list_repo_tree",
                               return_value=[{"path": f"{MODEL}.gguf"}, {"path": "mmproj-F16.gguf"}]), \
             mock.patch.object(local_models, "_download_optional", side_effect=download) as fetched:
            local_models._fetch_browsed_companions(local_models._job("model-download", MODEL), "unsloth/Qwen3.5-4B-GGUF",
                                                   f"{MODEL}.gguf", MODEL)
        fetched.assert_called_once()
        self.assertEqual(self.on_disk(), [])

    def test_a_file_that_wont_go_fails_nothing(self):
        self.model(MODEL, mmproj="mmproj-F16.gguf")
        self.slot(MODEL)
        with mock.patch.object(sideload, "in_use", side_effect=PermissionError("no")):
            self.delete(MODEL)
        self.assertEqual(self.on_disk(), [f"{MODEL}.mmproj-F16.gguf"])

    def test_a_start_clears_what_earlier_deletes_left(self):
        left = [f"{MODEL}.mmproj-F16.gguf", f"{OTHER}.mtp-Qwen3.8-27B-Q4_0.gguf",
                "Llama-3.2-11B-Vision.Q4_K_M.mmproj-model-f16.gguf", "Qwen3-VL-8B-UD-IQ3_XXS.mmproj-BF16.gguf"]
        self.asset(*left)
        (self.slots / ("0" * 32 + ".slot")).write_bytes(b"a chat")
        (self.slots / ("1" * 32 + ".slot.taken")).write_bytes(b"a chat")
        said = self.start().stderr.splitlines()
        self.assertEqual(self.on_disk(), [])
        self.assertEqual(len(said), 6)
        self.assertIn(f"[umbrel-local-models] deleted {self.assets / left[0]}, left by a model that is gone", said)
        self.assertEqual(self.start().stderr, "")

    def test_a_start_leaves_what_the_models_here_have(self):
        self.model(MODEL, mmproj="mmproj-F16.gguf")
        self.slot(MODEL)
        self.asset(f"{MODEL}.mtp-Qwen3.5-4B-Q8_0.gguf")  # just downloaded, and not declared yet
        # One whose drive isn't plugged in.
        (bootstrap.models_dir() / f"{OTHER}.gguf").symlink_to("/mnt/drive/a-model.gguf")
        self.asset(f"{OTHER}.mmproj-F16.gguf")
        before = self.on_disk()
        started = self.start()
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(started.stdout + started.stderr, "")

    def test_a_start_clears_what_a_replaced_model_had_read(self):
        self.model(MODEL)
        self.slot(MODEL)
        gguf = bootstrap.models_dir() / f"{MODEL}.gguf"
        gguf.write_bytes(b"GGUF, a newer one")
        self.start()
        self.assertEqual(self.on_disk(), [gguf.name])

    def test_a_start_never_takes_the_catalogs_own_files(self):
        # Hermes deletes these itself, along with their model.
        self.asset(*{asset.local_name for entry in catalog.CATALOG
                     for asset in (entry.mmproj, entry.draft, entry.mtp_head) if asset is not None})
        before = self.on_disk()
        self.assertTrue(before)
        self.start()
        self.assertEqual(self.on_disk(), before)

    def test_a_start_with_nothing_there_doesnt_start_python(self):
        with mock.patch.dict(os.environ, {"HERMES_PYTHON": "/no/such/python"}):
            started = self.start()
            self.assertEqual(started.stdout + started.stderr, "")
            self.asset("mmproj-F16.gguf")
            self.assertIn("[umbrel-local-models] Warning", self.start().stdout)


if __name__ == "__main__":
    unittest.main()
