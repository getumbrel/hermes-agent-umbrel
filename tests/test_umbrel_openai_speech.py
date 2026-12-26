"""An OpenAI voice keeps speaking once OpenAI has shut down its text-to-speech models.

Runs on the patched image's Python, after the tests upstream's fix came with: Hermes's real speech, an
OpenAI that turns the old models away, and its Realtime API as a WebSocket server here that reads what
it's sent. A developer environment without Hermes skips these checks.
"""

import base64
import importlib.util
import json
import tempfile
import threading
import unittest
import wave
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERMES = importlib.util.find_spec("hermes_cli") is not None
if HERMES:
    import httpx
    import openai
    from speech.synthesis import openai_compatible, openai_realtime, streaming
    from tools import tts_tool

READING = b"\x01\x00" * 24000  # a second of it


@unittest.skipUnless(HERMES, "Requires the Hermes image")
class OpenAISpeech(unittest.TestCase):
    def setUp(self):
        from websockets.exceptions import ConnectionClosed
        from websockets.sync.server import serve

        self.status = 404  # what OpenAI's speech route answers; None while it still speaks
        self.asked, self.dialled, self.sessions, self.scripts = [], [], [], []
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def realtime(ws):
            self.sessions.append(json.loads(ws.recv())["session"])
            with suppress(ConnectionClosed):  # Hermes hangs up once it has what it asked for
                while True:
                    script = json.loads(ws.recv())["response"]["input"][0]["content"][0]["text"]
                    self.scripts.append(script.split('"""')[1].strip())
                    ws.send(json.dumps({"type": "response.output_audio.delta", "delta": base64.b64encode(READING).decode()}))
                    ws.send(json.dumps({"type": "response.done", "response": {"status": "completed"}}))

        server = serve(realtime, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        here = f"http://127.0.0.1:{server.socket.getsockname()[1]}/"
        stream = httpx.Client.stream

        def dial(client, method, url, **kwargs):
            self.dialled.append(url)
            return stream(client, method, here, **kwargs)

        def speak(**kwargs):
            self.asked.append(kwargs["model"])
            if self.status is None:
                return SimpleNamespace(stream_to_file=lambda path: Path(path).write_bytes(b"spoken as before"))
            request = httpx.Request("POST", "https://api.openai.com/v1/audio/speech")
            raise openai.APIStatusError("refused", response=httpx.Response(self.status, request=request), body=None)

        speech = SimpleNamespace(create=speak, with_streaming_response=SimpleNamespace(create=speak))
        sdk = lambda **_: SimpleNamespace(audio=SimpleNamespace(speech=speech))  # noqa: E731
        for target, name, value in [
            (httpx.Client, "stream", dial), (openai, "OpenAI", sdk),
            (tts_tool, "_import_openai_client", lambda: sdk), (openai_realtime, "_refused", set()),
        ]:
            self.enterContext(mock.patch.object(target, name, value))

    def clip(self, text, name="reply.wav", **section):
        path = self.folder / name
        openai_compatible._generate_openai_tts(text, str(path), {"openai": section}, api_key="key-a")
        return path

    def stream(self, text, **section):
        return b"".join(streaming.OpenAIStreamer({}, {"api_key": "key-a", **section}).stream(text))

    def test_until_openai_turns_a_model_away_nothing_changes(self):
        self.status = None
        self.assertEqual(self.clip("Hello.").read_bytes(), b"spoken as before")
        self.assertEqual((self.asked, self.dialled), (["gpt-4o-mini-tts"], []))

    def test_then_every_sentence_is_read_over_the_realtime_api(self):
        with wave.open(str(self.clip("Is it done?", voice="onyx", instructions="Calm."))) as clip:
            self.assertEqual((clip.getframerate(), clip.readframes(clip.getnframes())), (24000, READING))
        self.assertEqual(self.stream("Next sentence.", voice="onyx", instructions="Calm."), READING)
        self.assertEqual(self.scripts, ["Is it done?", "Next sentence."])
        # Turned away once, not once a sentence.
        self.assertEqual(self.asked, ["gpt-4o-mini-tts"])
        self.assertEqual(self.dialled, ["https://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini"] * 2)
        for session in self.sessions:
            self.assertEqual(session["audio"]["output"]["voice"], "cedar")  # it has no onyx
            self.assertTrue(session["instructions"].endswith("Delivery: Calm."))

    def test_every_retired_model_goes_the_same_way(self):
        for model in ("tts-1", "tts-1-hd", "gpt-4o-mini-tts-2025-12-15"):
            with self.subTest(model=model):
                self.assertEqual(self.stream("Hello.", model=model), READING)

    def test_a_clip_is_the_kind_that_was_asked_for(self):
        # Read aloud plays an MP3, and a voice message in a messaging app is Ogg Opus.
        self.assertEqual(self.clip("Hello.", "reply.mp3").read_bytes()[:3], b"ID3")
        ogg = self.clip("Hello.", "reply.ogg").read_bytes()
        self.assertEqual((ogg[:4], b"OpusHead" in ogg[:64]), (b"OggS", True))

    def test_a_long_reply_is_read_to_the_end_in_short_pieces(self):
        long = " ".join(f"Sentence number {n} of a long reply." for n in range(100)) + " " + "x" * 1200
        self.stream(long)
        self.assertEqual("".join(self.scripts).replace(" ", ""), long.replace(" ", ""))
        self.assertLessEqual(max(map(len, self.scripts)), 500)

    def test_anything_else_openai_says_is_still_reported(self):
        for status, section in [
            (401, {}), (429, {}), (404, {"model": "my-typo"}), (404, {"base_url": "http://speech.example/v1"}),
        ]:
            with self.subTest(status=status, **section):
                self.status = status
                with self.assertRaises(openai.APIStatusError):
                    self.clip("Hello.", **section)
                with self.assertRaises(openai.APIStatusError):
                    self.stream("Hello.", **section)
        self.assertEqual(self.dialled, [])


if __name__ == "__main__":
    unittest.main()
