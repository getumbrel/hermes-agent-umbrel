#!/usr/bin/env python3
"""Tell an agent in a group what a file shared there is called.

Since Hermes 1.1 an agent reads a file sent to it under a short name made of three words
(files/point-hope-open.txt). In a chat, the line about the file still says its own name. In a group
that line is only the path, so "compare budget-2025.xlsx with budget-2026.xlsx" named nothing the
agent could see. The file's own name now follows the path.

Carried until upstream does this; then drop this file and its COPY and RUN lines in the Dockerfile.
On a Hermes bump, a failed apply here is the signal to check whether upstream changed it.
"""

from pathlib import Path
import os

PATH = Path(os.environ.get("HERMES_IMAGE_REPLAY_PATH", "/opt/hermes/agent/image_replay.py"))

OLD = '''                    return match['label'] + shown + (match['repeat'] + shown if match['repeat'] else '')
'''
NEW = '''                    # umbrel: patch-umbrel-group-file-names
                    called = f" ({match['name']})" if match['label'] == '[Shared attachment] file: ' else ''
                    return match['label'] + shown + called + (match['repeat'] + shown if match['repeat'] else '')
'''


def main() -> None:
    source = PATH.read_text(encoding="utf-8")
    if source.count(OLD) != 1:
        raise RuntimeError(f"Expected the short attachment name exactly once in {PATH}")
    PATH.write_text(source.replace(OLD, NEW), encoding="utf-8")


if __name__ == "__main__":
    main()
