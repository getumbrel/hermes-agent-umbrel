"""A local model reuses what it has already read: the tools an agent is offered stay the same
whether or not its model has loaded yet, and what it read survives the model leaving memory.

Run on the image's Python, like the plugin suite. A developer environment without Hermes skips
these integration checks. The router here answers the way llama.cpp's router (b12144) does.
"""

import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

if importlib.util.find_spec("hermes_cli") is not None:
    from agent.chat_completion_local import keep_chat_before_title, restore_kept_slot
    from hermes_cli.local_runtime import capabilities, supervisor
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
else:
    capabilities = None

MODEL = "Qwen3.5-4B-Q4_K_M"


@unittest.skipIf(capabilities is None, "needs Hermes (run on the image's Python)")
class SameToolsBeforeAndAfterLoading(unittest.TestCase):
    def verdict(self, *, staged=True, loaded=None, catalog=None, companions=None):
        with mock.patch("hermes_cli.local_runtime.bootstrap.staged_model_ids",
                        return_value={MODEL} if staged else set()), \
             mock.patch.object(capabilities, "_props_modalities", return_value=loaded), \
             mock.patch("hermes_cli.local_runtime.catalog.entry_for_model", return_value=catalog), \
             mock.patch("hermes_cli.local_runtime.sideload.companions_for_model_id",
                        return_value=companions or {}):
            return capabilities.managed_model_supports_vision(MODEL)

    def test_a_model_from_outside_the_catalog_without_a_projector_never_sees(self):
        # Murmur's picks come from Hugging Face without a projector: before the model loads,
        # the answer is the one llama.cpp gives once it has.
        self.assertIs(self.verdict(loaded=None), False)
        self.assertIs(self.verdict(loaded=False), False)

    def test_one_with_a_projector_beside_it_sees(self):
        # Hermes 1.0.8 attaches a projector declared for a sideloaded model or lying beside it.
        self.assertIs(self.verdict(loaded=None, companions={"mmproj": Path("/m/mmproj-F16.gguf")}), True)

    def test_the_loaded_server_still_has_the_last_word(self):
        self.assertIs(self.verdict(loaded=True), True)

    def test_a_model_hermes_doesnt_serve_is_left_to_the_other_lookups(self):
        self.assertIsNone(self.verdict(staged=False))


class Router(BaseHTTPRequestHandler):
    """llama.cpp's router with one model: /models lists it, POST /slots/0?action=save|restore is
    proxied to the model (named in the body) and reads or writes the named file in its
    --slot-save-path, and /models/unload unloads it."""

    loaded = True
    fail_save = False
    cant_load = ""
    holds = b"what the model read"  # what its one slot holds
    slot_dir: Path
    calls: list

    def log_message(self, *args):
        pass

    def send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/models":
            status = "loaded" if type(self).loaded else "unloaded"
            return self.send(200, {"data": [{"id": MODEL, "status": {"value": status}}]})
        if url.path in ("/slots", "/metrics"):
            # Idle: no slot busy, nothing processing.
            if url.path == "/slots":
                return self.send(200, [{"id": 0, "is_processing": False}])
            data = b"llamacpp:requests_processing 0\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        self.send(404, {"error": {"code": 404, "message": "File Not Found"}})

    def do_POST(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        cls = type(self)
        if body.get("model") != MODEL:
            return self.send(400, {"error": {"code": 400, "message": "model not found"}})
        if url.path == "/models/unload":
            cls.calls.append(("unload",))
            cls.loaded = False
            return self.send(200, {"success": True})
        if url.path == "/slots/0":
            action, filename = query["action"][0], body["filename"]
            cls.calls.append((action, filename, query.get("autoload", ["true"])[0]))
            if action == "save":
                if not cls.loaded and query.get("autoload") == ["false"]:
                    return self.send(400, {"error": {"code": 400, "message": "model is not loaded"}})
                if cls.fail_save:
                    (cls.slot_dir / filename).write_bytes(b"half")
                    return self.send(500, {"error": {"code": 500, "message": "Unable to save slot"}})
                (cls.slot_dir / filename).write_bytes(cls.holds)
                return self.send(200, {"id_slot": 0, "filename": filename, "n_saved": 13000,
                                       "n_written": 19, "timings": {"save_ms": 1500.0}})
            if action == "restore":
                if cls.cant_load:
                    return self.send(500, {"error": {"code": 500, "message": cls.cant_load}})
                cls.loaded = True
                read = (cls.slot_dir / filename).read_bytes()
                cls.calls.append(("read", read))
                return self.send(200, {"id_slot": 0, "filename": filename, "n_restored": 13000,
                                       "n_read": len(read), "timings": {"restore_ms": 900.0}})
        self.send(404, {"error": {"code": 404, "message": "File Not Found"}})


@unittest.skipIf(capabilities is None, "needs Hermes (run on the image's Python)")
class WhatItReadSurvivesAnUnload(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(self.root))
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.gguf = self.root / "models" / f"{MODEL}.gguf"
        self.gguf.parent.mkdir()
        self.gguf.write_bytes(b"GGUF weights")
        self.slots = supervisor.slots_dir()
        self.slots.mkdir(parents=True)

        self.router = type("TestRouter", (Router,), {"slot_dir": self.slots, "calls": []})
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.router)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.sup = supervisor.LlamaServerSupervisor(Path("/nonexistent/llama-server"),
                                                    self.gguf.parent, port=self.port)

    def kept(self):
        return sorted(p.name for p in self.slots.iterdir())

    def unload_idle(self):
        self.sup.sweep_idle(now=0)
        return self.sup.sweep_idle(now=supervisor.LlamaServerSupervisor.IDLE_UNLOAD_S + 1)

    def ask(self, base=None):
        agent = mock.Mock(base_url=f"{base or self.base}/v1")
        with mock.patch("hermes_cli.local_runtime.endpoint.managed_root",
                        return_value=(self.base, self.sup.api_key)):
            return restore_kept_slot(agent, MODEL)

    def keep_before_title(self):
        with mock.patch("hermes_cli.local_runtime.endpoint.managed_root",
                        return_value=(self.base, self.sup.api_key)):
            keep_chat_before_title({"model": MODEL, "base_url": f"{self.base}/v1"})

    def held(self):
        return (self.slots / supervisor.slot_file(MODEL)).read_bytes()

    def test_a_model_keeps_what_it_read_before_an_idle_unload(self):
        self.assertEqual(self.unload_idle(), [MODEL])
        name = supervisor.slot_file(MODEL)
        # Saved under a temporary name, then renamed: a save cut short is never taken back.
        self.assertEqual(self.router.calls, [("save", name + ".saving", "false"), ("unload",)])
        self.assertEqual(self.kept(), [name])

    def test_its_next_request_takes_it_back_once(self):
        self.unload_idle()
        self.router.calls.clear()
        self.ask()
        name = supervisor.slot_file(MODEL)
        self.assertEqual(self.router.calls, [("restore", name + ".taken", "true"),
                                             ("read", b"what the model read")])
        self.assertEqual(self.kept(), [])
        self.router.calls.clear()
        self.ask()
        self.assertEqual(self.router.calls, [])

    def test_a_model_that_couldnt_load_takes_it_back_once_it_can(self):
        self.unload_idle()
        # Or the router stopped the load, to start it another way.
        for why in (f"model name={MODEL} failed to load", f"model name={MODEL} is not running"):
            self.router.cant_load = why
            self.assertEqual(self.ask(), why)
            self.assertEqual(self.kept(), [supervisor.slot_file(MODEL)])
        self.router.cant_load = ""
        self.assertIsNone(self.ask())
        self.assertEqual(self.router.calls[-1], ("read", b"what the model read"))

    def test_a_replaced_model_file_never_starts_from_what_the_old_one_read(self):
        self.unload_idle()
        self.router.calls.clear()
        stat = self.gguf.stat()
        os.utime(self.gguf, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        self.ask()
        self.assertEqual(self.router.calls, [])

    def test_a_failed_save_leaves_nothing_to_take_back_and_still_unloads(self):
        self.router.fail_save = True
        self.assertEqual(self.unload_idle(), [MODEL])
        self.assertEqual(self.kept(), [])
        self.router.calls.clear()
        self.ask()
        self.assertEqual(self.router.calls, [])

    def test_a_server_hermes_doesnt_run_is_left_alone(self):
        self.unload_idle()
        self.router.calls.clear()
        self.ask(base="http://192.168.1.20:8080")
        self.assertEqual(self.router.calls, [])
        self.assertEqual(len(self.kept()), 1)

    def test_a_model_that_isnt_loaded_has_nothing_to_keep(self):
        self.router.loaded = False
        self.sup.keep_slot(MODEL)
        self.assertEqual(self.kept(), [])

    def test_the_chat_is_kept_before_hermes_asks_for_its_title(self):
        from agent import title_generator

        def title(**kwargs):
            # By now the chat is kept; the title is about to take its place in the slot.
            self.assertEqual(self.held(), b"a new chat")
            self.router.holds = b"title"
            return mock.Mock(choices=[mock.Mock(message=mock.Mock(content='{"title": "Saying hello"}'))])

        self.router.holds = b"a new chat"
        runtime = {"model": MODEL, "provider": "llamacpp", "base_url": f"{self.base}/v1", "api_key": "k"}
        with mock.patch("hermes_cli.local_runtime.endpoint.managed_root",
                        return_value=(self.base, self.sup.api_key)), \
             mock.patch.object(title_generator, "call_llm", side_effect=title) as call:
            self.assertEqual(title_generator.generate_title("Say hi", main_runtime=runtime), "Saying hello")
        call.assert_called_once()

    def test_a_side_request_never_replaces_the_chat_kept_before_it(self):
        self.router.holds = b"a new chat"
        self.keep_before_title()
        self.router.holds = b"title"
        self.assertEqual(self.unload_idle(), [MODEL])
        self.assertEqual(self.held(), b"a new chat")
        self.assertEqual(self.kept(), [supervisor.slot_file(MODEL)])

        # A chat that has grown since replaces it.
        self.router.loaded = True
        self.router.holds = b"a new chat, and its reply"
        self.unload_idle()
        self.assertEqual(self.held(), b"a new chat, and its reply")

    def test_hosted_titles_keep_nothing(self):
        with mock.patch("hermes_cli.local_runtime.endpoint.managed_root",
                        return_value=(self.base, self.sup.api_key)):
            keep_chat_before_title({"model": MODEL, "base_url": "https://openrouter.ai/api/v1"})
            keep_chat_before_title(None)
        self.assertEqual(self.router.calls, [])

    def test_every_model_launches_able_to_save_what_it_read(self):
        from hermes_cli.local_runtime.hardware import probe_budget
        from hermes_cli.local_runtime.presets import preset_for_model
        from test_umbrel_local_window import write_gguf

        self.slots.rmdir()
        gguf = self.gguf.parent / "Tiny-Window-Test.gguf"
        write_gguf(gguf)
        entry = preset_for_model(gguf, probe_budget(planning=True), set())
        # llama.cpp refuses to start with a folder that isn't there.
        self.assertEqual(entry.keys["slot-save-path"], str(self.slots))
        self.assertTrue(self.slots.is_dir())

    def test_stopping_hermes_keeps_what_loaded_models_read(self):
        self.sup.proc = mock.Mock(poll=mock.Mock(return_value=None), pid=0)
        with mock.patch.object(self.sup, "_terminate_tree") as terminate, \
             mock.patch.object(supervisor, "stop_owned_group_survivors"):
            self.sup.stop()
        terminate.assert_called_once()
        self.assertEqual(self.kept(), [supervisor.slot_file(MODEL)])


if __name__ == "__main__":
    unittest.main()
