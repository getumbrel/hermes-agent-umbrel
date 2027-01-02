"""Local vision placement, and models that can't load. Run on the image's Python."""

import importlib.util
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from agent.chat_completion_local import LocalModelLoadFailed, LocalModelOutOfMemory, open_local_stream
    from agent.error_surface import build_error_surface_from_result
    from agent.turn_api_error import handle_api_error
    from hermes_cli.local_runtime import bootstrap, presets, supervisor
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
# An Intel HD Graphics 4000, in llama.cpp b12969's words.
OLD_CHIP = """[30123] 0.00.000.766 I srv    load_model: loading model
[30123] ggml_vulkan: device Vulkan0 does not support 16-bit storage.
[30123] 0.00.723.757 E llama_model_load: error loading model: Unsupported device
"""
# A driver that gives up, with the warning that opens every log and llama.cpp's stack trace.
CRASH = """[30123] 0.00.016.967 W srv  server_setup: security: no API key is set and CORS allows all origins
[30123] ggml-backend.cpp:1372: pre-allocated tensor in a buffer (Vulkan0) that cannot run the operation (SET_ROWS)
""" + "[30123] /opt/llama.cpp/libggml-base.so.1(ggml_abort+0x13c) [0xffff7ec13adc]\n" * 30
FAILED = f"model name={MODEL} failed to load"


class FailedLoad(Exception):
    status_code = 500
    body = {"message": FAILED, "type": "server_error"}


class NotRunning(Exception):
    """What a chat is told when the router stopped the load it was waiting for."""
    status_code = 400
    body = {"message": f"model name={MODEL} is not running", "type": "invalid_request_error"}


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

    def open(self, *tries):
        """Open a chat's stream from a server that logs each try's lines and then fails it, or
        answers once there are none left. Returns what the chat got and how often it asked."""
        tries, asked = list(tries), []

        def open_stream(kwargs):
            asked.append(kwargs)
            if not tries:
                return "the stream"
            failure = tries.pop(0)
            lines, failure = failure if isinstance(failure, tuple) else (failure, FailedLoad())
            with self.log.open("a") as log:
                log.write(lines)
            raise failure

        try:
            return open_local_stream(self.agent, {"model": MODEL}, open_stream), len(asked)
        except Exception as exc:
            return exc, len(asked)

    def serve(self, *entries, uma=True, free_ram=16):
        """A running router's preset file, on a chip that shares the machine's memory or a card."""
        self.presets = supervisor.runtimes_root() / "presets.ini"
        self.presets.parent.mkdir(parents=True, exist_ok=True)
        presets.write_presets(list(entries) or [self.preset(12, uma=uma)], self.presets)
        budget = HardwareBudget(12 * GIB, 14 * GIB, 16 * GIB, uma=uma, platform="linux")
        hardware = "hermes_cli.local_runtime.hardware."
        self.enterContext(mock.patch(hardware + "probe_budget", return_value=budget))
        self.enterContext(mock.patch(hardware + "_ram_bytes", return_value=(32 * GIB, free_ram * GIB)))
        self.reload = self.enterContext(mock.patch("urllib.request.urlopen", side_effect=lambda *_, **__: io.BytesIO()))

    def launch(self, model=MODEL):
        return presets.read_preset_decisions(self.presets)[model].keys

    def ended(self, error, *messages, backup=False, retry=None):
        """What Hermes's turn does with the error, with or without a backup model."""
        self.saved = []
        self.agent.__dict__.update(
            _try_activate_fallback=lambda **_: backup, _flush_status_buffer=lambda: None, _strip_think_blocks=str,
            _persist_session=lambda messages, _: self.saved.extend(messages),
            _retire_unshown_answer=lambda: None, _dropped_answer_text=str)
        return handle_api_error(
            self.agent, api_error=error, _retry=retry, thinking_spinner=None,
            messages=list(messages), api_messages=[], api_kwargs={}, system_message="", active_system_prompt="",
            conversation_history=[], approx_tokens=0, retry_count=2, max_retries=3, compression_attempts=1,
            max_compression_attempts=2, api_call_count=1, api_request_id="", api_start_time=0,
            effective_task_id="", turn_id="", current_turn_user_idx=0)

    def test_a_model_that_loads_is_left_alone(self):
        self.serve()
        planned = self.presets.read_text()
        self.assertEqual(self.open(), ("the stream", 1))
        self.assertEqual(self.presets.read_text(), planned)
        self.reload.assert_not_called()

    def test_a_model_its_chip_cant_load_runs_on_the_processor(self):
        other = presets.PresetEntry("Other-Q4", 65536, False, keys={"ctx-size": "65536", "ubatch-size": "32"})
        self.serve(self.preset(12, uma=True), other)
        before = self.launch()
        self.assertIn("ubatch-size", before)
        with self.assertLogs("agent.chat_completion_local", "WARNING") as logs:
            self.assertEqual(self.open(SPAWN + OLD_CHIP), ("the stream", 2))

        # Sized for the chip: a processor reads faster with llama.cpp's own.
        expected = {**before, "device": "none"}
        del expected["ubatch-size"]
        self.assertEqual(self.launch(), expected)
        self.assertEqual(self.launch("Other-Q4"), other.keys)
        reload = self.reload.call_args.args[0]
        self.assertEqual(reload.full_url, BASE + "/models?reload=1")
        self.assertEqual(reload.get_header("Authorization"), "Bearer test")
        # What umbrelOS's Troubleshoot shows.
        self.assertEqual([record.getMessage() for record in logs.records], [
            f"llama.cpp couldn't load {MODEL}:\nggml_vulkan: device Vulkan0 does not support 16-bit storage.\n"
            "0.00.723.757 E llama_model_load: error loading model: Unsupported device",
            f"Moved {MODEL} to the processor, until Hermes restarts"])

    def test_the_log_says_why_without_what_buries_it(self):
        self.serve()
        for lines, why in ((CRASH, CRASH.splitlines()[1].removeprefix("[30123] ")), ("", "(it didn't say why)")):
            with self.subTest(why), self.assertLogs("agent.chat_completion_local", "WARNING") as logs:
                self.open(SPAWN + lines)
                self.assertEqual(logs.records[0].getMessage(), f"llama.cpp couldn't load {MODEL}:\n{why}")

    def test_a_model_that_cant_load_ends_the_turn_after_two_tries_with_its_own_reason(self):
        self.serve()
        planned = self.presets.read_text()
        error, asked = self.open(*[SPAWN + OLD_CHIP] * 3)
        self.assertEqual((type(error), asked), (LocalModelLoadFailed, 2))
        verdict = self.ended(error)
        self.assertEqual(verdict.action, "return")
        surface = build_error_surface_from_result(verdict.result)
        self.assertEqual(surface["code"], "local_model_load_failed")
        self.assertFalse(surface["retryable"])
        # The chip wasn't why, so once the model can load, it's on the chip as planned.
        self.assertIn("ubatch-size", planned)
        self.assertEqual(self.presets.read_text(), planned)
        self.assertEqual(self.reload.call_count, 2)

    def test_a_backup_model_takes_over(self):
        self.serve()
        error, _ = self.open(*[SPAWN + OLD_CHIP] * 2)
        retry = SimpleNamespace(restart_with_rebuilt_messages=False, primary_recovery_attempted=True)
        verdict = self.ended(error, backup=True, retry=retry)
        self.assertEqual((verdict.action, verdict.retry_count, verdict.compression_attempts), ("break", 0, 0))
        self.assertEqual(vars(retry), {"restart_with_rebuilt_messages": True, "primary_recovery_attempted": False})

    def test_what_the_reply_had_said_stays_when_its_model_cant_load_again(self):
        """Its server died halfway, and Hermes asked it to go on."""
        question = {"role": "user", "content": "What's for dinner?"}
        began = {"role": "assistant", "content": "How about", "_length_continuation_fragment": True}
        goes_on = {"role": "user", "content": "Continue.", "_length_continuation_nudge": True}
        result = self.ended(LocalModelLoadFailed(), question, began, goes_on).result
        self.assertEqual(result["final_response"], f"How about\n\n{LocalModelLoadFailed.says}")
        self.assertEqual((result["error"], result["partial"]), (LocalModelLoadFailed.says, True))
        self.assertEqual([(m["role"], m["content"]) for m in self.saved],
                         [("user", "What's for dinner?"), ("assistant", "How about")])

    def test_a_load_the_router_stopped_itself_is_tried_again_as_it_was(self):
        """To load the model another way, for another chat. Which error it gives depends on who's first."""
        self.serve()
        before = self.presets.read_text()
        stopped = SPAWN + f"srv unload: model name={MODEL} is still loading, force-killing\n"
        for error in (FailedLoad(), NotRunning()):
            with self.subTest(type(error).__name__), self.assertNoLogs("agent.chat_completion_local", "WARNING"):
                self.assertEqual(self.open((stopped, error)), ("the stream", 2))
        self.assertEqual(self.presets.read_text(), before)
        self.reload.assert_not_called()

    def test_a_chat_that_finds_the_model_moved_waits_until_the_router_knows(self):
        self.serve()
        self.open(SPAWN + OLD_CHIP)
        moved = self.presets.read_text()
        self.reload.reset_mock()
        self.assertEqual(self.open(SPAWN + OLD_CHIP), ("the stream", 2))
        self.reload.assert_called_once()
        self.assertEqual(self.presets.read_text(), moved)

    def test_a_model_stays_on_the_processor_unless_it_failed_there(self):
        self.serve()
        error, asked = self.open(SPAWN + OLD_CHIP, ("", NotRunning()))
        self.assertEqual((type(error), asked), (LocalModelLoadFailed, 2))
        self.assertEqual(self.launch()["device"], "none")

    def test_a_cards_model_moves_only_where_it_fits_in_ram(self):
        for free_ram, device in ((16, "none"), (4, None)):
            with self.subTest(free_ram=free_ram):
                self.serve(uma=False, free_ram=free_ram)
                with mock.patch.object(presets, "resident_footprint", return_value=8 * GIB):
                    self.assertEqual(self.open(SPAWN + OLD_CHIP), ("the stream", 2))
                self.assertEqual(self.launch().get("device"), device)

    def test_planning_again_while_hermes_runs_keeps_it_there_and_a_restart_doesnt(self):
        self.serve()
        fresh = self.preset(12, uma=True)
        self.open(SPAWN + OLD_CHIP)
        router = SimpleNamespace(
            preset_path=self.presets, models=lambda **_: {MODEL: "unloaded"}, models_max=1, _refit_budget=None,
            _lifecycle_lock=threading.RLock(), proc=SimpleNamespace(poll=lambda: None), reload_presets=mock.Mock())
        plan = mock.patch.object(presets, "plan_presets", side_effect=lambda *_, **__: [
            presets.PresetEntry(MODEL, 32768, False, keys={**fresh.keys, "ctx-size": "32768"})])
        live = mock.patch.object(bootstrap, "_launch_budget",
                                 return_value=SimpleNamespace(usable_vram_bytes=GIB, commit_room_bytes=None))
        with plan, live:
            self.assertTrue(bootstrap.refit_idle_presets(router))
            self.assertEqual((self.launch()["ctx-size"], self.launch()["device"]), ("32768", "none"))
            bootstrap._generate_presets(self.gguf.parent, self.presets)
            self.assertNotIn("device", self.launch())

    def test_running_out_of_graphics_memory_ends_the_turn_at_once_and_says_so(self):
        self.serve(uma=False)
        error, asked = self.open(SPAWN + OOM)
        self.assertEqual((type(error), asked), (LocalModelOutOfMemory, 1))
        self.assertNotIn("device", self.launch())
        verdict = self.ended(error)
        self.assertEqual(verdict.action, "return")
        self.assertEqual(verdict.result["failure_attempts"], 1)
        surface = build_error_surface_from_result(verdict.result)
        self.assertEqual(surface["code"], "local_model_out_of_memory")
        self.assertFalse(surface["retryable"])
        self.assertNotIn("cudaMalloc", verdict.result["error"])

    def test_no_guess_from_an_old_load_or_another_child(self):
        self.serve()
        self.log.write_text(SPAWN + OOM)
        for lines in ("", SPAWN, SPAWN + OOM.replace("30123", "40234"),
                      SPAWN.replace(MODEL, "Other") + OOM, SPAWN + OOM + SPAWN):
            with self.subTest(lines=lines):
                self.assertEqual(self.open(lines), ("the stream", 2))

    def test_any_other_error_is_hermes_own_to_handle(self):
        self.serve()
        error = FailedLoad()
        error.body = {"message": "internal error"}
        self.assertEqual(self.open((SPAWN + OOM, error)), (error, 1))
        self.agent.base_url = "http://localhost:8080/v1"
        error, asked = self.open(SPAWN + OOM)
        self.assertEqual((type(error), asked), (FailedLoad, 1))

    def test_taking_back_what_it_had_read_can_be_the_load_that_fails(self):
        self.serve()
        slot = supervisor.slots_dir() / supervisor.slot_file(MODEL)
        slot.parent.mkdir(parents=True, exist_ok=True)
        slot.touch()
        restored = []

        def post(route, body, timeout_s):
            if self.launch().get("device") != "none":
                with self.log.open("a") as log:
                    log.write(SPAWN + OLD_CHIP)
                answer = io.BytesIO(json.dumps({"error": {"message": FAILED}}).encode())
                raise urllib.error.HTTPError(BASE, 500, "", {}, answer)
            restored.append(body["filename"])
            return {"n_restored": 13000}

        with mock.patch.object(supervisor, "_slot_post", return_value=post):
            self.assertEqual(self.open(), ("the stream", 1))
        # It needn't read the chat again, which takes longest where it has to run on the processor.
        self.assertEqual(restored, [slot.name + ".taken"])

    def test_a_bad_slot_still_falls_back_to_a_fresh_chat(self):
        with mock.patch("agent.chat_completion_local.restore_kept_slot", return_value="Unable to restore slot"):
            self.assertEqual(self.open(), ("the stream", 1))


if __name__ == "__main__":
    unittest.main()
