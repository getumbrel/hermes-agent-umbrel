"""Local vision placement and failed loads. Run on the image's Python."""

import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from agent.chat_completion_local import LocalModelOutOfMemory, open_local_stream
    from agent.error_surface import build_error_surface_from_result
    from agent.turn_api_error import handle_api_error
    from hermes_cli.local_runtime import presets, supervisor
    from hermes_cli.local_runtime.estimator import HardwareBudget, LayerKind, ModelProfile
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from test_umbrel_local_window import write_gguf
else:
    presets = None

GIB = 1 << 30
MODEL = "Hybrid-Q4"
BASE = "http://127.0.0.1:18434"
SPAWN = f"srv load: spawning server instance with name={MODEL} on port 30123\n"
OOM = "[30123] ggml_backend_cuda_buffer_type_alloc_buffer: cudaMalloc failed: out of memory\n"
FAILED = f"model name={MODEL} failed to load"


class FailedLoad(Exception):
    status_code = 500
    body = {"message": FAILED, "type": "server_error"}


@unittest.skipIf(presets is None, "needs Hermes (run on the image's Python)")
class LocalLoad(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(root))
        self.enterContext(mock.patch.dict(os.environ, {"HERMES_HOME": str(root)}))
        self.gguf = root / "models" / f"{MODEL}.gguf"
        self.gguf.parent.mkdir()
        write_gguf(self.gguf)
        self.log = root / "logs" / "llama-server.log"
        self.log.parent.mkdir()
        self.log.touch()
        self.agent = SimpleNamespace(base_url=BASE + "/v1", thinking_callback=None)
        self.enterContext(mock.patch("hermes_cli.local_runtime.endpoint.managed_root",
                                     return_value=(BASE, "test")))

    def preset(self, usable=4, uma=False):
        budget = HardwareBudget(usable * GIB, (usable + 2) * GIB, 16 * GIB, uma=uma, platform="linux")
        profile = ModelProfile(MODEL, 5 * GIB, 0, 65536, [(LayerKind.RECURRENT, 0), (LayerKind.FULL, 4096)])
        with mock.patch.object(presets, "profile_from_gguf", return_value=profile):
            return presets.preset_for_model(self.gguf, budget, set())

    def test_spill_keeps_the_planned_tensors_and_runs_the_projector_on_cpu(self):
        text = self.preset()
        self.assertIn("override-tensor", text.keys)
        self.assertNotIn("mmproj-offload", text.keys)

        # An empty companion adds no bytes, so Hermes plans the same tensor placement.
        projector = self.gguf.with_name("mmproj-F16.gguf")
        projector.touch()
        entry = self.preset()
        self.assertTrue(entry.spilled)
        self.assertEqual(entry.keys["override-tensor"], text.keys["override-tensor"])
        self.assertEqual(entry.keys["mmproj"], str(projector))
        self.assertEqual(entry.keys["mmproj-offload"], "false")
        self.assertEqual(entry.keys["ctx-size"], "65536")
        self.assertEqual(entry.keys["parallel"], "1")

    def test_projector_without_a_tensor_override_keeps_default_offload(self):
        projector = self.gguf.with_name("mmproj-F16.gguf")
        projector.touch()
        unified = self.preset(4, uma=True)
        self.assertTrue(unified.spilled)
        for other in (self.preset(12), unified):
            self.assertNotIn("override-tensor", other.keys)
            self.assertEqual(other.keys["mmproj"], str(projector))
            self.assertNotIn("mmproj-offload", other.keys)

    def request(self, lines, failure=None):
        def open_stream(kwargs):
            with self.log.open("a") as log:
                log.write(lines)
            raise failure or FailedLoad()

        open_local_stream(self.agent, {"model": MODEL}, open_stream)

    def test_oom_ends_the_turn_before_recovery_and_names_the_reason(self):
        with self.assertRaises(LocalModelOutOfMemory) as seen:
            self.request(SPAWN + OOM)
        verdict = handle_api_error(
            self.agent, api_error=seen.exception, _retry=None, thinking_spinner=None,
            messages=[], api_messages=[], api_kwargs={}, system_message="", active_system_prompt="",
            conversation_history=[], approx_tokens=0, retry_count=0, max_retries=3, compression_attempts=0,
            max_compression_attempts=2, api_call_count=1, api_request_id="", api_start_time=0,
            effective_task_id="", turn_id="")
        self.assertEqual(verdict.action, "return")
        self.assertEqual(verdict.result["failure_attempts"], 1)
        surface = build_error_surface_from_result(verdict.result)
        self.assertEqual(surface["code"], "local_model_out_of_memory")
        self.assertFalse(surface["retryable"])
        self.assertNotIn("cudaMalloc", verdict.result["error"])

    def test_no_guess_from_an_old_load_another_child_or_a_different_error(self):
        self.log.write_text(SPAWN + OOM)
        for lines in ("", SPAWN, SPAWN + OOM.replace("30123", "40234"),
                      SPAWN.replace(MODEL, "Other") + OOM, SPAWN + OOM + SPAWN):
            with self.subTest(lines=lines), self.assertRaises(FailedLoad):
                self.request(lines)
        error = FailedLoad()
        error.body = {"message": "internal error"}
        with self.assertRaises(FailedLoad):
            self.request(SPAWN + OOM, error)
        self.agent.base_url = "http://localhost:8080/v1"
        with self.assertRaises(FailedLoad):
            self.request(SPAWN + OOM)

    def test_a_restore_that_loads_the_model_and_runs_out_of_memory_stops_before_chat(self):
        def restore(*args):
            self.log.write_text(SPAWN + OOM)
            body = json.dumps({"error": {"message": FAILED}}).encode()
            raise urllib.error.HTTPError(BASE, 500, "", {}, io.BytesIO(body))

        supervisor.slots_dir().mkdir(parents=True, exist_ok=True)
        (supervisor.slots_dir() / supervisor.slot_file(MODEL)).touch()
        chat = mock.Mock()
        with mock.patch.object(supervisor, "_slot_post", return_value=restore), self.assertRaises(LocalModelOutOfMemory):
            open_local_stream(self.agent, {"model": MODEL}, chat)
        chat.assert_not_called()
        # The next request gets its own chance.
        self.assertIs(open_local_stream(self.agent, {"model": MODEL}, chat), chat.return_value)

    def test_a_bad_slot_still_falls_back_to_a_fresh_chat(self):
        chat = mock.Mock()
        body = io.BytesIO(b"bad slot")
        error = urllib.error.HTTPError(BASE, 500, "", {}, body)
        with mock.patch("agent.chat_completion_local.restore_kept_slot", return_value=error):
            self.assertIs(open_local_stream(self.agent, {"model": MODEL}, chat), chat.return_value)
        self.assertTrue(body.closed)


if __name__ == "__main__":
    unittest.main()
