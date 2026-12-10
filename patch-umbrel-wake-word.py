#!/usr/bin/env python3
"""Say no to the wake word in this image, before anything is installed.

Nothing in the container hears a microphone, and a browser streams one to the Webapp only over a
secure connection. Turning the wake word on anyway installed its engine into the agent's data,
restarted the gateway a couple of minutes later (every chat and the Webapp drop for a few seconds),
and left the switch on with nothing listening. So both the status and the start of the wake word
report it unavailable, the way Hermes answers any setup that can't arm one: the switch stays off,
and nothing is written or installed.

Drop it once the image bakes a wake-word engine and the Webapp shows the switch only where its
browser has a microphone.
"""

from pathlib import Path
import os

METHODS_PATH = Path(os.environ.get("HERMES_VOICE_METHODS_PATH", "/opt/hermes/tui_gateway/methods_voice.py"))
HINT = "Wake word isn't available on this Hermes."

ANCHOR = '''    capture_mode = resolve_capture_mode(cfg, prefer_client=prefer_client)
    return capture_mode, check_wake_word_requirements({**cfg, "capture": capture_mode})
'''
REPLACEMENT = f'''    capture_mode = resolve_capture_mode(cfg, prefer_client=prefer_client)
    # Umbrel: see patch-umbrel-wake-word.py in getumbrel/hermes-agent-umbrel.
    reqs = check_wake_word_requirements({{**cfg, "capture": capture_mode}})
    return capture_mode, {{**reqs, "available": False, "hint": {HINT!r}}}
'''


def main() -> None:
    text = METHODS_PATH.read_text(encoding="utf-8")
    if text.count("def _wake_probe(") != 1 or text.count(ANCHOR) != 1:
        raise RuntimeError(f"Expected upstream _wake_probe() not found in {METHODS_PATH}")
    # Both wake.status and wake.start must ask _wake_probe, or one of them could still arm.
    for method in ('@method("wake.status")', '@method("wake.start")'):
        body = text.split(method, 1)[1].split("@method(", 1)[0]
        if "_wake_probe(" not in body:
            raise RuntimeError(f"{method} no longer asks _wake_probe(): update patch-umbrel-wake-word.py")
    METHODS_PATH.write_text(text.replace(ANCHOR, REPLACEMENT), encoding="utf-8")


if __name__ == "__main__":
    main()
