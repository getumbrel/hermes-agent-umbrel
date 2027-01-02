"""Every new chat goes on from a start the model has already read, and nothing that was read is lost.

Run on the image's Python, like the plugin suite. A developer environment without Hermes skips these
integration checks. The server here keeps what its one slot holds the way llama.cpp (b12969) does for a
model like Qwen3.5: it goes on from where an earlier read stopped, or from the end of what it holds, and
from nowhere in between. What the slot is about to lose is parked, and the best of it comes back. A letter
is a token.
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlparse

if importlib.util.find_spec("hermes_cli") is not None:
    from agent import chat_completion_local
    from hermes_cli.local_runtime import head_start, supervisor
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
else:
    head_start = None

MODEL = "Qwen3.5-4B-Q4_K_M"
PLUGIN = Path(os.environ.get("UMBREL_HEAD_START_PLUGIN", "/opt/hermes/plugins/umbrel-head-start"))
TOOLS = [{"type": "function", "function": {"name": "browser", "description": "look " * 400}}]


def instructions(rules="rule ", skills="skill ", memory="Likes tea.", day="Saturday", folder="/opt/data"):
    return (rules * 300 + "<available_skills>" + skills * 300 + "</available_skills>" + memory + " plug" * 300
            + f"\n\nConversation started: {day}\nModel: {MODEL}\n\n# Hermes runtime environment\n\nHost: Linux\n"
            + f"User home directory: /opt/data\nCurrent working directory: {folder}\n\n<!-- End Hermes runtime environment -->")


class Server(ThreadingHTTPServer):
    """llama.cpp's router with one model, which has one slot."""

    daemon_threads = True

    def __init__(self, folder: Path):
        super().__init__(("127.0.0.1", 0), Handler)
        self.folder = folder
        self.status = "loaded"
        self.others = {}  # the other models it has, and how they are
        self.fails_to_load = False
        self.cut_short = 0  # how many of the next loads another chat ends, moving the model to the processor
        self.holds, self.stops = "", []  # what the slot holds, and where reading it stopped
        self.parked = []  # what it held before, in memory
        self.busy = threading.Lock()  # one request at a time has the slot
        self.reads = []  # what each request to read a start went on from, and how much it read
        self.batch, self.token_ms = 500, 50.0
        self.pause_at = None  # once it has read this much, it goes no further for now
        self.paused = threading.Event()
        self.day_on_top = False

    def has_read(self):
        return sum(read for _, read in self.reads)

    def restart(self):
        """A new server remembers nothing."""
        self.status, self.holds, self.stops, self.parked = "unloaded", "", [], []

    def text(self, body):
        system, *rest = body["messages"]
        day = system["content"].partition("Conversation started: ")[2] if self.day_on_top else ""
        return (f"{day}<tools>{json.dumps(body.get('tools'))}</tools><system>{system['content']}</system>"
                + "".join(f"<{m['role']}>{m['content']}" for m in rest))

    def goes_on_from(self, prompt):
        """How much of a prompt needn't be read. Parks what the slot holds and brings back what it parked,
        by the same rules as get_available_slot and find_better in server-slot-sched.cpp."""
        def shared(text):
            return len(os.path.commonprefix([text, prompt]))

        def fit(text):
            return shared(text) / len(text), shared(text) / len(prompt)

        now = fit(self.holds) if self.holds else (-1, 0)
        better, best = None, now
        for kept in self.parked:
            if fit(kept[0])[0] >= 0.25 and all(mine > theirs for mine, theirs in zip(fit(kept[0]), best)):
                better, best = kept, fit(kept[0])
        if better or now[0] < 0.5 or now[1] <= 0.1:
            if self.holds and not any(kept[0].startswith(self.holds) for kept in self.parked):
                self.parked.append((self.holds, self.stops))
            if better:
                self.parked.remove(better)
                self.holds, self.stops = better
        same = shared(self.holds)
        if same == len(self.holds) < len(prompt):
            return same
        return max((stop for stop in self.stops if stop <= same), default=0)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def error(self, code, message):
        self.send(code, {"error": {"code": code, "message": message}})

    def do_GET(self):
        path, server = urlparse(self.path).path, self.server
        if path == "/models":
            states = {MODEL: server.status, **server.others}
            return self.send(200, {"data": [{"id": name, "status": {"value": state}} for name, state in states.items()]})
        if path == "/slots":
            return self.send(200, [{"id": 0, "is_processing": server.busy.locked()}])
        self.error(404, "File Not Found")

    def do_POST(self):
        url, server = urlparse(self.path), self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        action = parse_qs(url.query).get("action", [""])[0]
        if server.status != "loaded":
            if "autoload=false" in url.query:
                return self.error(400, "model is not loaded")
            if server.fails_to_load:
                return self.error(500, f"model name={MODEL} failed to load")
            if server.cut_short:
                server.cut_short -= 1
                return self.error(400, f"model name={MODEL} is not running")
            server.status = "loaded"
        if url.path == "/apply-template":
            return self.send(200, {"prompt": server.text(body)})
        if url.path == "/tokenize":
            return self.send(200, {"tokens": list(range(len(body["content"])))})
        if url.path == "/slots/0":
            path = server.folder / body["filename"]
            with server.busy:
                if action == "save":
                    path.write_text(json.dumps([server.holds, server.stops]))
                    return self.send(200, {"n_saved": len(server.holds), "timings": {"save_ms": 1.0}})
                try:
                    server.holds, server.stops = json.loads(path.read_text())
                except (OSError, ValueError):
                    server.holds, server.stops = "", []
                    return self.error(400, "Unable to restore slot")
                return self.send(200, {"n_restored": len(server.holds), "timings": {"restore_ms": 1.0}})
        if url.path == "/completion":
            with server.busy:
                return self.read(body["prompt"], body.get("stream"))
        self.error(404, "File Not Found")

    def read(self, prompt, stream):
        server = self.server
        cache = done = server.goes_on_from(prompt)
        server.stops = [stop for stop in server.stops if stop <= cache]
        this = [cache, 0]
        if len(prompt) > 1:
            server.reads.append(this)
        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
        try:
            while True:
                server.holds = prompt[:done]
                if stream:
                    self.wfile.write(b"data: " + json.dumps({"prompt_progress": {
                        "total": len(prompt), "cache": cache, "processed": done,
                        "time_ms": (done - cache) * server.token_ms}}).encode() + b"\n\n")
                if done == len(prompt):
                    break
                if server.pause_at is not None and server.has_read() >= server.pause_at:
                    server.paused.set()
                    time.sleep(0.01)
                    continue
                done = min(len(prompt), done + server.batch)
                this[1] = done - cache
        except OSError:
            return  # it hung up: what was read stays
        server.stops.append(done)
        if stream:
            self.wfile.write(b'data: {"content": "", "stop": true}\n\n')
        else:
            self.send(200, {"content": "", "stop": True})


@unittest.skipIf(head_start is None, "needs Hermes (run on the image's Python)")
class HeadStart(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(home))
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(home)})
        env.start()
        self.addCleanup(env.stop)
        gguf = home / "models" / f"{MODEL}.gguf"
        gguf.parent.mkdir()
        gguf.write_bytes(b"GGUF weights")
        self.slots = supervisor.slots_dir()
        self.slots.mkdir(parents=True)
        self.server = Server(self.slots)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.root = (f"http://127.0.0.1:{self.server.server_port}", "key")
        for patch in (mock.patch("hermes_cli.local_runtime.bootstrap.staged_models", return_value=[gguf]),
                      mock.patch("hermes_cli.local_runtime.endpoint.managed_root", return_value=self.root),
                      mock.patch("hermes_cli.local_runtime.recovery.read_state", lambda: {"executable": self.engine}),
                      mock.patch.dict(head_start._models, clear=True),
                      mock.patch.object(head_start, "FREE_DISK", 0),
                      mock.patch.object(head_start, "_needed", 0.0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.engine = "/opt/llama-server"
        self.agent = SimpleNamespace(base_url=self.root[0] + "/v1", platform="desktop", _delegate_depth=0,
                                     skip_context_files=False)
        self.seen = []

    def request(self, text="hi", tools=TOOLS, **parts):
        return {"model": MODEL, "tools": tools, "messages": [
            {"role": "system", "content": instructions(**parts)}, {"role": "user", "content": text}]}

    def start(self, **parts):
        return head_start.start_of(self.agent, self.request(**parts))

    def send(self, request, stopped=lambda: False):
        """Open a request as Hermes does, and give back how much of it the model still had to read."""
        opened = []

        def open_stream(kwargs):
            if stopped():
                raise InterruptedError("Agent interrupted before stream retry")
            prompt = self.server.text(kwargs)
            with self.server.busy:
                cache = self.server.goes_on_from(prompt)
                self.server.holds, self.server.stops = prompt, [*self.server.stops, len(prompt)]
            opened.append(len(prompt) - cache)

        chat_completion_local.open_local_stream(self.agent, request, open_stream, self.seen.append, stopped)
        return opened[0]

    def chat(self, **parts):
        """A new chat's first message: how much its start took to read, and its own request."""
        self.server.reads.clear()
        own = self.send(self.request(**parts))
        return self.server.has_read(), own

    def kept(self):
        return sorted(self.slots.glob("*.start.*"))

    def whole(self, **parts):
        """A start's length."""
        return len(self.server.text(self.request(text="", **parts)))


class ANewChatGoesOn(HeadStart):
    def test_the_first_reads_its_start_and_the_next_ones_dont(self):
        self.assertEqual(self.chat(text="hi"), (self.whole(), len("hi")))
        self.assertEqual(self.chat(text="hello"), (0, len("hello")))

    def test_a_new_day_reads_from_the_day_on(self):
        self.chat()
        (kept,) = self.kept()
        text = self.server.text(self.request(day="Sunday"))
        # That little comes with its message. Nothing new is kept.
        self.assertEqual(self.chat(day="Sunday"), (0, len(text) - text.index("Conversation started: ")))
        self.assertEqual(self.kept(), [kept])
        self.assertEqual(self.chat(day="Saturday"), (0, len("hi")))

    def test_something_remembered_reads_from_there_on(self):
        self.chat()
        start, _ = self.chat(memory="Likes coffee.")
        text = self.server.text(self.request(memory="Likes coffee."))
        self.assertEqual(start, self.whole(memory="Likes coffee.") - text.index("Likes coffee."))

    def test_other_rules_read_from_after_the_tools(self):
        self.chat()
        start, _ = self.chat(rules="other ")
        self.assertEqual(start, self.whole(rules="other ") - self.server.text(self.request()).index("rule "))

    def test_it_goes_on_after_a_restart(self):
        self.chat()
        self.server.restart()
        self.assertEqual(self.chat()[0], 0)

    def test_another_engine_reads_it_all(self):
        self.chat()
        (before,) = self.kept()
        os.utime(before, (1000, 1000))
        self.server.restart()
        self.engine = "/opt/newer/llama-server"
        self.assertEqual(self.chat()[0], self.whole())
        self.assertEqual(len(self.kept()), 1)
        self.assertNotIn(before, self.kept())

    def test_the_chat_from_before_goes_on_too(self):
        self.chat()
        long = self.request(text="tell me " * 200)
        self.send(long)
        self.chat(text="something else", day="Sunday")
        long["messages"] += [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}]
        self.assertLess(self.send(long), 50)

    def test_progress_covers_the_whole_wait(self):
        self.chat()
        percent = [at["processed"] / at["total"] for at in self.seen]
        self.assertEqual(percent, sorted(percent))
        self.assertLess(percent[0], 0.1)
        self.assertGreater(percent[-1], 0.9)
        self.assertLess(percent[-1], 1)

    def test_other_requests_have_no_start(self):
        request = self.request()
        going_on = {**request, "messages": [*request["messages"], {"role": "assistant", "content": "Hi!"}]}
        helper = SimpleNamespace(**{**vars(self.agent), "_delegate_depth": 1})
        side_job = SimpleNamespace(**{**vars(self.agent), "skip_context_files": True})
        elsewhere = SimpleNamespace(**{**vars(self.agent), "base_url": "http://192.168.1.5:8080/v1"})
        self.assertIsNone(head_start.start_of(self.agent, going_on))
        for agent in (helper, side_job, elsewhere):
            self.assertIsNone(head_start.start_of(agent, request))


class NothingGoesWrong(HeadStart):
    def test_a_quick_model_keeps_nothing(self):
        self.server.token_ms = 0.1
        self.chat()
        self.assertEqual(self.kept(), [])
        self.assertTrue(head_start.is_quick(self.start()))
        self.assertEqual(self.chat(day="Sunday")[0], 0)  # its own request reads it all, as ever

    def test_a_full_disk_keeps_nothing(self):
        with mock.patch.object(head_start, "FREE_DISK", 1 << 60):
            self.chat()
        self.assertEqual(self.kept(), [])

    def test_a_broken_file_is_read_again(self):
        self.chat()
        (kept,) = self.kept()
        kept.write_text("half")
        self.server.restart()
        self.assertEqual(self.chat()[0], self.whole())
        self.assertEqual(self.chat()[0], 0)

    def test_a_template_with_the_day_on_top_reads_it_all(self):
        self.server.day_on_top = True
        self.chat()
        self.server.restart()
        self.chat(day="Sunday")
        self.assertEqual(sum(self.server.reads[-1]), self.whole(day="Sunday"))
        self.assertEqual(len(self.kept()), 1)

    def test_a_model_that_doesnt_load_says_so_and_keeps_its_files(self):
        self.chat()
        self.server.status, self.server.fails_to_load = "unloaded", True
        said = head_start.get_ready(self.start(), self.seen.append, lambda: False)
        self.assertEqual(said, f"model name={MODEL} failed to load")
        self.assertEqual(len(self.kept()), 1)

    def test_a_kind_of_chat_has_one(self):
        for memory in ("Likes tea.", "Likes coffee."):
            for day in ("Saturday", "Sunday"):
                self.chat(memory=memory, day=day)
                self.assertEqual(len(self.kept()), 1)
        for platform in ("telegram", "cron", "cli", "matrix"):
            self.agent.platform = platform
            self.chat(rules=f"{platform} ")
        self.assertEqual(len(self.kept()), head_start.KEEP)
        self.assertNotIn("desktop@default", "".join(path.name for path in self.kept()))  # used longest ago

    def test_a_folder_with_rules_of_its_own_has_one_too(self):
        project = {"rules": "rule of the project ", "folder": "/opt/data/projects/garden"}
        self.chat()
        self.assertGreater(self.chat(**project)[0], 1000)
        self.assertEqual(len(self.kept()), 2)
        self.assertEqual(self.chat(), (0, len("hi")))
        self.assertEqual(self.chat(**project), (0, len("hi")))

    def test_what_a_kept_one_takes_a_chat_past(self):
        def holds(*marks):
            return head_start._Kept(Path("a.start"), "desktop@default", "", marks).holds(["a", "b", "c", "d"])

        self.assertEqual(holds("a", "b", "c", "d"), (4, False))
        self.assertEqual(holds("a", "b", "c", "other"), (3, False))
        self.assertEqual(holds("a", "pb"), (1, True))
        self.assertEqual(holds("a", "b", "pother"), (2, False))
        self.assertEqual(holds("other", "b", "c", "d"), (0, False))
        # Too little came between two places for a stop.
        self.assertEqual(holds("a", "b", "0", "d"), (4, False))
        self.assertEqual(holds("a", "b", "0", "other"), (2, False))
        self.assertEqual(holds("0", "0", "0", "other"), (0, False))

    def test_other_tools_get_a_day_to_come_back(self):
        def chat(name):
            self.server.reads.clear()
            self.send(self.request(tools=[{"type": "function", "function": {"name": name, "description": "run " * 400}}]))
            return self.server.has_read()

        whole = chat("terminal")
        (terminal,) = self.kept()
        self.assertEqual(chat("browser"), whole - len("terminal") + len("browser"))
        self.assertEqual(chat("terminal"), 0)
        self.assertEqual(len(self.kept()), 2)
        os.utime(terminal, (1000, 1000))
        chat("files")
        self.assertEqual(len(self.kept()), 2)
        self.assertNotIn(terminal, self.kept())

    def test_an_agent_that_is_gone_takes_them_along(self):
        luna = self.slots.parents[2] / "profiles" / "luna"
        luna.mkdir(parents=True)
        (luna / "config.yaml").touch()
        self.chat()
        with mock.patch.object(head_start, "_home", return_value=luna):
            self.chat(rules="luna ")
        head_start.forget_gone_agents()
        self.assertEqual(len(self.kept()), 2)
        shutil.rmtree(luna)
        head_start.forget_gone_agents()
        self.assertEqual([path.name.split(".")[3] for path in self.kept()], ["desktop@default"])

    def test_a_deleted_model_takes_them_along(self):
        self.chat()
        with mock.patch("hermes_cli.local_runtime.bootstrap.staged_models", return_value=[]):
            self.assertEqual(set(supervisor.slots_of_gone_models()), set(self.kept()))

    def test_their_names_are_ones_llama_cpp_takes(self):
        self.agent.platform = "a very:long/platform*name" * 3
        self.chat()
        (kept,) = self.kept()
        self.assertLess(len(kept.name), 255)
        self.assertRegex(kept.name, r"^[A-Za-z0-9._@-]+$")


class Meanwhile(HeadStart):
    """Reading that takes its time, and what happens in between."""

    def going_on(self, request):
        """The chat's next message."""
        return {**request, "messages": [*request["messages"], {"role": "assistant", "content": "ok"},
                                        {"role": "user", "content": "more"}]}

    def begin(self, what, *args, **kwargs):
        """Run something on its own."""
        result = []
        thread = threading.Thread(target=lambda: result.append(what(*args, **kwargs)), daemon=True)
        thread.start()
        return lambda: (thread.join(10), result[0])[1]

    def begin_reading(self, what, *args, **kwargs):
        """The same, until the model is in the middle of reading for it."""
        self.server.reads.clear()
        self.addCleanup(self.read_on)
        self.server.pause_at = 1000
        result = self.begin(what, *args, **kwargs)
        self.assertTrue(self.server.paused.wait(10))
        return result

    def read_on(self, until=None):
        self.server.paused.clear()
        self.server.pause_at = until
        if until is not None:
            self.assertTrue(self.server.paused.wait(10))

    def until(self, what):
        deadline = time.monotonic() + 10
        while not what():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)


class StopAndOthers(Meanwhile):
    def test_stop_keeps_what_was_read(self):
        stop = threading.Event()

        def new_chat():
            with self.assertRaises(InterruptedError):
                self.send(self.request(), stop.is_set)
            return True

        stopped = self.begin_reading(new_chat)
        stop.set()
        self.assertTrue(stopped())
        self.read_on()
        before = self.server.reads[0][1]
        self.server.restart()
        self.assertEqual(self.chat()[0], self.whole() - before)
        self.assertEqual(len(self.kept()), 1)

    def test_two_new_chats_at_once_read_it_once(self):
        first = self.begin_reading(self.send, self.request())
        second = self.begin(self.send, self.request(text="hello"))
        self.until(lambda: self.seen)
        self.read_on()
        self.assertLess(first(), 100)
        self.assertLess(second(), 100)
        self.assertEqual(self.server.has_read(), self.whole())

    def test_another_chat_waits_its_turn_and_sees_how_far_it_is(self):
        talk = self.request(text="tell me")
        self.send(talk)
        new = self.begin_reading(self.send, self.request(rules="other "))
        self.seen.clear()
        answer = self.begin(self.send, self.going_on(talk))
        self.until(lambda: self.seen)
        self.read_on()
        self.assertLess(new(), 100)
        self.assertLess(answer(), 50)

    def test_stop_while_waiting_for_another(self):
        new = self.begin_reading(self.send, self.request())
        with self.assertRaises(InterruptedError):
            self.send(self.request(text="hello"), lambda: True)
        self.read_on()
        self.assertLess(new(), 100)

    def test_nobody_writes_over_what_is_being_read(self):
        # Before Hermes asks for a chat's title, it keeps what the model holds, and gives it back before the
        # next message. Here that happens while another chat's start is read, one stretch after the other.
        talk = self.request(text="tell me")
        self.send(talk)
        new = self.begin_reading(self.send, self.request(rules="other "))
        keep = self.begin(supervisor.keep_slot, supervisor._slot_post(*self.root), MODEL, holds_chat=True)
        self.read_on(until=4000)  # in the next stretch
        keep()
        self.assertTrue((self.slots / supervisor.slot_file(MODEL)).exists())
        self.seen.clear()
        answer = self.begin(self.send, self.going_on(talk))
        self.until(lambda: self.seen)
        self.read_on()
        self.assertLess(new(), 100)
        self.assertLess(answer(), 50)
        text = self.server.text(self.request(rules="other "))
        self.assertEqual(self.server.has_read(), self.whole(rules="other ") - text.index("other "))


class ReadingAhead(Meanwhile):
    def read_ahead(self, **parts):
        """Once it has been quiet for a while."""
        head_start._needed = 0.0
        return head_start.read_ahead(self.start(**parts))

    def test_then_the_first_chat_doesnt_wait(self):
        self.assertTrue(self.read_ahead())
        self.assertEqual(self.chat(), (0, len("hi")))

    def test_it_reads_a_new_day_too(self):
        self.chat()
        self.server.reads.clear()
        self.assertTrue(self.read_ahead(day="Sunday"))
        text = self.server.text(self.request(text="", day="Sunday"))
        self.assertEqual(self.server.has_read(), len(text) - text.index("Conversation started: "))
        self.assertEqual(len(self.kept()), 1)
        self.assertEqual(self.chat(day="Sunday"), (0, len("hi")))
        self.server.reads.clear()
        self.assertTrue(self.read_ahead(day="Sunday"))
        self.assertEqual(self.server.reads, [])

    def test_it_leaves_the_model_with_the_chat_it_had(self):
        talk = self.request(text="tell me")
        self.send(talk)
        held = self.server.holds
        self.assertTrue(self.read_ahead(memory="Likes coffee."))
        self.assertEqual(self.server.holds, held)
        self.assertEqual([path.name for path in self.slots.glob("*.aside")], [])

    def test_it_makes_way_and_goes_on_later(self):
        talk = self.request(text="tell me")
        self.send(talk)
        ahead = self.begin_reading(self.read_ahead, rules="other ")
        self.assertLess(self.send(self.going_on(talk)), 50)
        self.assertFalse(ahead())
        self.read_on()
        before = self.server.has_read()
        self.server.reads.clear()
        self.assertTrue(self.read_ahead(rules="other "))
        self.assertEqual(self.server.reads[0][0], self.server.text(self.request()).index("rule ") + before)
        self.assertEqual(self.chat(rules="other ")[0], 0)

    def test_a_new_chat_joins_it(self):
        ahead = self.begin_reading(self.read_ahead)
        new = self.begin(self.send, self.request())
        self.until(lambda: self.seen)
        self.read_on()
        self.assertLess(new(), 100)
        self.assertTrue(ahead())
        self.assertEqual(self.server.has_read(), self.whole())

    def test_it_tells_what_it_read_and_when(self):
        ahead = self.begin_reading(self.read_ahead)
        now = head_start.reading(self.start().kind)
        self.read_on(until=4000)  # in the next stretch
        self.until(lambda: now.steps)
        percent, ago = zip(*now.so_far())
        self.assertEqual(percent, tuple(sorted(percent)))
        self.assertEqual(ago, tuple(sorted(ago, reverse=True)))
        self.assertLess(percent[0], 10)
        self.assertLess(percent[-1], 100)
        self.read_on()
        self.assertTrue(ahead())
        self.assertEqual(now.so_far()[-1][0], 100)

    def test_not_while_someone_uses_the_server(self):
        self.server.others["Qwen3.6-35B"] = "loaded"
        self.assertFalse(self.read_ahead())
        self.server.others.clear()
        with self.server.busy:
            self.assertFalse(self.read_ahead())
        self.assertGreater(head_start.last_needed(), 0)
        self.assertEqual(self.kept(), [])

    def test_a_chat_that_used_it_counts_and_reading_ahead_doesnt(self):
        self.chat()
        (kept,) = self.kept()
        os.utime(kept, (1000, 1000))
        self.assertTrue(self.read_ahead(memory="Likes coffee."))
        self.assertEqual(head_start.last_used(self.start().kind), 1000)
        self.chat(memory="Likes coffee.")
        self.assertGreater(head_start.last_used(self.start().kind), 1000)


class AChipThatCantLoadIt(HeadStart):
    """Then the model goes on the processor (patch-umbrel-local-load.py), which reads the slowest."""

    def setUp(self):
        super().setUp()
        self.server.status, self.server.fails_to_load = "unloaded", True
        self.moved_to = []
        move = mock.patch.object(chat_completion_local, "_run_on", self.move)
        move.start()
        self.addCleanup(move.stop)
        self.processor_can = True

    def move(self, agent, model, *, chip):
        self.assertEqual(chat_completion_local._managed_router(agent.base_url), self.root)
        self.moved_to.append("chip" if chip else "processor")
        self.server.fails_to_load = chip or not self.processor_can

    def test_a_new_chat_goes_on_there(self):
        self.assertEqual(self.chat(), (self.whole(), len("hi")))
        self.assertEqual(self.moved_to, ["processor"])
        self.server.restart()
        self.assertEqual(self.chat(), (0, len("hi")))

    def test_reading_ahead_does_too(self):
        self.assertTrue(head_start.read_ahead(self.start()))
        self.assertEqual(self.moved_to, ["processor"])
        self.assertEqual(self.chat(), (0, len("hi")))

    def test_while_another_chat_moves_it_there_nothing_that_was_read_is_lost(self):
        self.server.fails_to_load = False
        self.chat()
        since_the_day = self.whole(day="Sunday") - self.server.text(self.request()).index("Conversation started: ")
        for read, to_read in ((self.chat, 0),
                              (lambda: head_start.read_ahead(self.start(day="Sunday")), since_the_day)):
            head_start._needed = 0.0
            self.server.restart()
            self.server.reads.clear()
            self.server.cut_short = 1
            read()
            self.assertEqual(self.server.has_read(), to_read)
        self.assertEqual(self.moved_to, [])

    def test_nothing_can_load_it(self):
        self.processor_can = False
        for read in (self.chat, lambda: head_start.read_ahead(self.start())):
            self.moved_to.clear()
            head_start._needed = 0.0
            with self.assertRaises(chat_completion_local.LocalModelLoadFailed):
                read()
            self.assertEqual(self.moved_to, ["processor", "chip"])
            self.assertEqual(self.kept(), [])
            self.assertIsNone(head_start.reading(self.start().kind))


@unittest.skipIf(head_start is None or not PLUGIN.is_dir(), "needs Hermes and the plugin")
class ThePlugin(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("umbrel_head_start_plugin", PLUGIN / "__init__.py")
        self.plugin = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.plugin
        self.addCleanup(sys.modules.pop, spec.name)
        spec.loader.exec_module(self.plugin)
        self.now, self.needed, self.used = 10_000.0, 9_000.0, time.time()
        self.does = []  # what each read did: True when it's all read
        for patch in (mock.patch.object(self.plugin, "start_of_a_new_chat", lambda home: self.start),
                      mock.patch.object(self.plugin.time, "monotonic", lambda: self.now),
                      mock.patch.object(head_start, "last_needed", lambda: self.needed),
                      mock.patch.object(head_start, "last_used", lambda kind: self.used),
                      mock.patch.object(head_start, "reading", lambda kind: self.reading),
                      mock.patch.object(head_start, "read_ahead", lambda start: self.does.pop(0))):
            patch.start()
            self.addCleanup(patch.stop)
        self.start, self.reading = object(), None
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.ahead = self.plugin.Ahead(self.home)

    def looks(self):
        """Whether it finds it's time to look, and then does."""
        if not self.ahead._is_time():
            return False
        self.ahead._look()
        return True

    def test_by_itself_once_it_has_been_quiet(self):
        self.does = [True]
        self.assertTrue(self.looks())
        self.assertFalse(self.looks())  # nothing was asked of the model since
        self.needed = 10_100.0
        self.now = 10_200.0
        self.assertFalse(self.looks())  # a chat may go on
        self.now, self.does = 10_300.0, [True]
        self.assertTrue(self.looks())

    def test_not_for_an_agent_nobody_talks_to(self):
        self.used = time.time() - 30 * 24 * 3600
        self.assertFalse(self.looks())

    def test_right_away_when_asked(self):
        self.used, self.needed, self.does = 0.0, self.now - 1, [False, True]
        self.assertEqual(self.ahead.begin(), {"state": "waiting"})
        self.assertTrue(self.looks())
        self.assertEqual(self.ahead.status(), {"state": "waiting"})  # the model wasn't free
        self.assertTrue(self.looks())
        self.assertEqual(self.ahead.status(), {"state": "ready"})

    def test_what_was_asked_waits_for_a_chat_to_end(self):
        self.used, self.does = 0.0, [False, True]
        self.ahead.begin()
        self.assertTrue(self.looks())
        self.needed = self.now = 10_001.0
        self.assertFalse(self.looks())
        self.now = 10_200.0
        self.assertTrue(self.looks())
        self.assertEqual(self.ahead.status(), {"state": "ready"})

    def test_what_is_asked_during_a_look_gets_one_of_its_own(self):
        self.used = 0.0
        self.ahead.begin()

        def read(start):
            self.now += 60
            self.ahead.begin()  # the agent has just got its name
            return True

        self.now += 1
        with mock.patch.object(head_start, "read_ahead", read):
            self.assertTrue(self.looks())
        self.assertEqual(self.ahead.status(), {"state": "waiting"})
        self.now, self.does = self.now + 1, [True]
        self.assertTrue(self.looks())
        self.assertEqual(self.ahead.status(), {"state": "ready"})
        self.assertFalse(self.looks())

    def test_what_was_asked_outlives_a_restart(self):
        self.used = 0.0
        self.ahead.begin()
        self.ahead = self.plugin.Ahead(self.home)  # before it was done
        self.needed, self.does = self.now - 1, [True]
        self.assertTrue(self.looks())
        self.assertEqual(self.ahead.status(), {"state": "ready"})
        self.ahead = self.plugin.Ahead(self.home)
        self.assertEqual(self.ahead.status(), {"state": "off"})
        self.assertFalse(self.looks())

    def test_it_waits_for_hermes_to_start(self):
        chats, self.does, self.needed = [None, None, object()], [True], self.now - 1
        self.ahead.begin()

        def chats_of(home):
            self.assertEqual(self.ahead.status(), {"state": "waiting"})
            return chats.pop(0)

        with mock.patch.multiple(self.plugin, chats_of=chats_of, LOOK_SOON_S=0.01, LOOK_EVERY_S=0.01), \
                mock.patch.object(head_start, "forget_gone_agents"):
            self.ahead.watch(lambda: "gateway" if chats else "")
        self.assertEqual(self.ahead.status(), {"state": "ready"})

    def under_way(self, **parts):
        return SimpleNamespace(**{"so_far": lambda: [[0, 90.2], [45, 1.5]], "ahead": True,
                                  "marks": ["tools", "rules"], "stop": threading.Event(), **parts})

    def test_it_says_how_far_it_is(self):
        self.ahead.begin()
        self.reading = self.under_way(so_far=lambda: [])  # it's still bringing back what was kept
        self.assertEqual(self.ahead.status(), {"state": "waiting"})
        self.reading = self.under_way()
        self.assertEqual(self.ahead.status(), {"state": "reading", "steps": [[0, 90.2], [45, 1.5]]})

    def test_it_stops_reading_how_the_agent_was(self):
        self.reading, self.start = self.under_way(), SimpleNamespace(marks=lambda: ["tools", "rules"])
        self.ahead.begin()
        self.assertFalse(self.reading.stop.is_set())
        self.start = SimpleNamespace(marks=lambda: ["tools", "other rules"])
        self.ahead.begin()
        self.assertTrue(self.reading.stop.is_set())

    def test_it_stops_reading_when_hermes_loads_its_plugins_again(self):
        self.ahead.begin()
        self.reading = self.under_way()
        self.ahead.leave()
        self.assertTrue(self.reading.stop.is_set())
        # What was asked of it goes to the next one.
        self.reading = None
        self.assertEqual(self.plugin.Ahead(self.home).status(), {"state": "waiting"})

    def test_it_leaves_a_chat_that_reads_its_own(self):
        self.reading, self.start = self.under_way(ahead=False), SimpleNamespace(marks=lambda: ["other tools"])
        self.ahead.begin()
        self.ahead.leave()
        self.assertFalse(self.reading.stop.is_set())

    def test_a_model_elsewhere_has_nothing_to_read(self):
        self.start = None
        self.ahead.begin()
        self.assertTrue(self.looks())
        self.assertEqual(self.ahead.status(), {"state": "off"})


if __name__ == "__main__":
    unittest.main()
