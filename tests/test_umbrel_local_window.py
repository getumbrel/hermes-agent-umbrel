"""The window a local model really runs with, one request at a time on it, and the RAM its parked
chats may take.

Run on the image's Python, like the plugin suite. A developer environment without Hermes skips
these integration checks. The router here answers the way llama.cpp's router (b12144) does. Hermes
reads a router's windows itself since v1.0.1, and the one in llama.cpp's refusal since 1.1.3; those
tests stay to catch it going back.
"""

import importlib.util
import json
import os
import struct
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

if importlib.util.find_spec("hermes_cli") is not None:
    from agent.model_metadata import get_model_context_length, parse_context_limit_from_error
    from hermes_cli.local_runtime.estimator import HardwareBudget
    from hermes_cli.local_runtime.hardware import probe_budget
    from hermes_cli.local_runtime.presets import preset_for_model
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
else:
    get_model_context_length = None

MODEL = "Qwen3.5-9B-Q4_K_M"
TRAINED, RUNS_WITH = 262144, 65536
GIB = 1 << 30


class Server(BaseHTTPRequestHandler):
    """A llama.cpp server. As a router, /props answers for the router itself (n_ctx 0), /models
    lists the model at its trained window with the args it launches with, and /props?model= answers
    only while the model is loaded. As a single server, /props has the model's own n_ctx."""

    router = True
    loaded = False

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
        query = parse_qs(url.query)
        if url.path == "/props" and self.router and "model" in query:
            if not self.loaded:
                return self.send(400, {"error": {"code": 400, "message": "model is not loaded"}})
            return self.send(200, {"model_alias": MODEL, "total_slots": 1,
                                   "default_generation_settings": {"n_ctx": RUNS_WITH}})
        if url.path == "/props" and self.router:
            return self.send(200, {"role": "router", "model_alias": "llama-server", "model_path": "none",
                                   "default_generation_settings": {"params": None, "n_ctx": 0}})
        if url.path in ("/props", "/v1/props") and not self.router:
            return self.send(200, {"model_alias": MODEL, "default_generation_settings": {"n_ctx": RUNS_WITH}})
        if url.path in ("/models", "/v1/models"):
            entry = {"id": MODEL, "object": "model", "owned_by": "llamacpp"}
            if self.router:
                entry.update(context_length=TRAINED, status={
                    "value": "loaded" if self.loaded else "unloaded",
                    "args": ["llama-server", "--host", "127.0.0.1", "--ctx-size", str(RUNS_WITH),
                             "--model", f"/opt/data/models/{MODEL}.gguf", "--parallel", "1"]})
            else:
                entry["meta"] = {"n_ctx_train": TRAINED}
            return self.send(200, {"object": "list", "data": [entry]})
        self.send(404, {"error": {"code": 404, "message": "File Not Found"}})


def serve(**kind):
    handler = type("TestServer", (Server,), kind)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1"


@unittest.skipIf(get_model_context_length is None, "Requires the Hermes image")
class LocalWindow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(self.root))
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def window(self, **kind):
        server, base_url = serve(**kind)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return get_model_context_length(MODEL, base_url=base_url, api_key="key", provider="custom")

    def test_a_routers_model_that_isnt_loaded_runs_with_its_launch_window(self):
        self.assertEqual(self.window(loaded=False), RUNS_WITH)

    def test_a_routers_loaded_model_runs_with_its_own_window(self):
        self.assertEqual(self.window(loaded=True), RUNS_WITH)

    def test_a_single_llama_server_is_read_as_before(self):
        self.assertEqual(self.window(router=False), RUNS_WITH)

    def test_llama_cpp_refusals_name_the_real_window(self):
        refusal = ("request (68920 tokens) exceeds the available context size (65536 tokens), "
                   "try increasing it")
        self.assertEqual(parse_context_limit_from_error(refusal), RUNS_WITH)
        self.assertEqual(parse_context_limit_from_error(
            "This model's maximum context length is 128000 tokens."), 128000)
        self.assertIsNone(parse_context_limit_from_error("model is not loaded"))

    def test_every_model_runs_one_request_at_a_time(self):
        gguf = self.root / "models" / "Tiny-Window-Test.gguf"
        gguf.parent.mkdir()
        write_gguf(gguf)
        entry = preset_for_model(gguf, probe_budget(planning=True), set())
        self.assertIsNone(entry.refusal)
        self.assertEqual(entry.keys["parallel"], "1")

    def test_parked_chats_get_half_the_ram_left_beside_the_model(self):
        gguf = self.root / "models" / "Tiny-Window-Test.gguf"
        gguf.parent.mkdir()
        write_gguf(gguf)

        def cache_mib(free, **budget):
            budget = HardwareBudget(total_device_bytes=16 * GIB, ram_available_bytes=free,
                                    platform="linux", **budget)
            with mock.patch("hermes_cli.local_runtime.hardware._ram_bytes", return_value=(32 * GIB, free)):
                return int(preset_for_model(gguf, budget, set()).keys["cache-ram"])

        # A graphics card holds the whole model, so half of the free RAM.
        card = {"usable_vram_bytes": 8 * GIB, "uma": False}
        self.assertEqual(cache_mib(6 * GIB, **card), 3072)
        # On a CPU the model is in RAM too: half of what it leaves.
        cpu = {"usable_vram_bytes": 12 * GIB, "uma": True}
        self.assertLess(cache_mib(6 * GIB, **cpu), 3072)
        self.assertEqual(cache_mib(6 * GIB, **cpu) - cache_mib(4 * GIB, **cpu), 1024)
        # Never past llama.cpp's own 8 GiB, and never below 1 GiB: room for a chat and its title.
        self.assertEqual(cache_mib(64 * GIB, **cpu), 8192)
        self.assertEqual(cache_mib(256 << 20, **cpu), 1024)


def write_gguf(path, arch="llama", heads=4, head_size=16):
    """A minimal GGUF v3 header: a two-block llama with a 256K trained window."""
    def text(s):
        b = s.encode()
        return struct.pack("<Q", len(b)) + b
    metadata = {"general.architecture": arch, f"{arch}.block_count": 2, f"{arch}.context_length": TRAINED,
                f"{arch}.embedding_length": 64, f"{arch}.attention.head_count": heads,
                f"{arch}.attention.head_count_kv": 4, f"{arch}.attention.key_length": head_size,
                f"{arch}.attention.value_length": head_size}
    tensors = [("token_embd.weight", 64 * 64)] + [
        (f"blk.{i}.{name}.weight", 64 * 64) for i in range(2)
        for name in ("attn_q", "attn_k", "attn_v", "attn_output", "ffn_up", "ffn_down")]
    out = b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(metadata))
    for key, value in metadata.items():
        out += text(key) + (struct.pack("<I", 8) + text(value) if isinstance(value, str)
                            else struct.pack("<II", 4, value))
    for name, elems in tensors:
        out += text(name) + struct.pack("<IQIQ", 1, elems, 0, 0)
    path.write_bytes(out)


if __name__ == "__main__":
    unittest.main()
