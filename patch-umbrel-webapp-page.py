#!/usr/bin/env python3
"""Fit Hermes's Webapp to the Hermes Agent app, where it's the face behind umbrelOS's login.

Hermes serves the bundle as this image leaves it (HERMES_WEBAPP_DIST), so the changes are made
once, here. Each one fails the build when what it relies on is gone, so it can't quietly stop
working with a new Hermes. Browsers are sent the copies Hermes's build compressed beside each
script, not the script itself, so a changed script's copies are made again, with Hermes's own step.

- Sign out is hidden: umbrelOS's login is the sign-in, so signing out of Hermes led to a sign-in
  screen with nothing to sign in with, until any reload signed back in.
- Dictate and Talk are hidden where the browser gives no microphone, as on a page opened over
  http, where they could only fail ("The microphone needs a secure connection").
- No "Software rendering active — remote display detected" notice: the bundle's browser stand-in
  for the desktop app's remote-display check always answers, so every browser was told its GPU
  acceleration was off. Drop it once upstream's browser stand-in stops reporting a remote display.
- About says where updates come from, not to run `hermes update` on the server host. Drop it
  once upstream's About shows the server's own update message (patch-umbrel-update-message.py)
  where Hermes can't update itself.
"""

from pathlib import Path
import os
import shutil
import subprocess
import tempfile

DIST = Path(os.environ.get("HERMES_WEBAPP_DIST", "/opt/hermes/apps/desktop/dist-webapp"))
# The sentence patch-umbrel-update-message.py gives the server and the command line.
UPDATE_MESSAGE = "Hermes updates arrive as app updates in umbrelOS."

SIGN_OUT = (
    '[data-slot="settings-row"]:has([data-slot="badge"] svg[data-pixel-icon="check"])'
    ' [data-slot="button"][data-variant="outline"]'
)
HEAD = f"""    <!-- Umbrel: see patch-umbrel-webapp-page.py in getumbrel/hermes-agent-umbrel. -->
    <style>
      {SIGN_OUT} {{ display: none !important; }}
      html[data-umbrel-no-mic] [data-slot="portal-composer-voice"],
      html[data-umbrel-no-mic] .portal-composer-talk {{ display: none !important; }}
    </style>
    <script>
      if (!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia)) document.documentElement.setAttribute('data-umbrel-no-mic', '')
    </script>
"""

# What the rules above select by, as the bundle writes it. If one is gone, a rule selects nothing.
HOOKS = (
    '"data-slot":`settings-row`',
    '"data-slot":`badge`',
    '"data-pixel-icon":',
    '"data-slot":`button`',
    '"data-variant":',
    '"data-slot":`portal-composer-voice`',
    "`portal-composer-talk`",
)

SWAPS = (
    (
        "getRemoteDisplayReason:async()=>`Browser-hosted Desktop uses this server as its backend`",
        "getRemoteDisplayReason:async()=>null",
    ),
    (
        '"Use `hermes update` on the server host"',
        f'"{UPDATE_MESSAGE}"',
    ),
)

COMPRESS = (
    'import { precompress } from "/opt/hermes/scripts/build/frontend-common.mjs";'
    " await precompress(process.argv[1])"
)


def compress(scripts: list[Path]) -> None:
    with tempfile.TemporaryDirectory() as folder:
        for path in scripts:
            shutil.copy(path, folder)
        subprocess.run(["node", "--input-type=module", "-e", COMPRESS, folder], check=True)
        for path in scripts:
            for copy in path.parent.glob(f"{path.name}.*"):
                shutil.copyfile(Path(folder, copy.name), copy)


def main() -> None:
    index = DIST / "index.html"
    html = index.read_text(encoding="utf-8")
    if html.count("  </head>") != 1:
        raise RuntimeError(f"Expected one </head> in {index}")
    if "data-umbrel-no-mic" in html:
        raise RuntimeError(f"{index} is already patched")
    index.write_text(html.replace("  </head>", HEAD + "  </head>"), encoding="utf-8")

    scripts = {path: path.read_text(encoding="utf-8") for path in sorted((DIST / "assets").glob("*.js"))}
    for hook in HOOKS:
        if not any(hook in text for text in scripts.values()):
            raise RuntimeError(f"The Webapp no longer writes {hook}: update patch-umbrel-webapp-page.py")
    changed = []
    for old, new in SWAPS:
        found = [(path, text.count(old)) for path, text in scripts.items() if old in text]
        if sum(count for _, count in found) != 1:
            raise RuntimeError(f"Expected {old!r} exactly once in the Webapp's scripts, found {found}")
        path = found[0][0]
        scripts[path] = scripts[path].replace(old, new)
        path.write_text(scripts[path], encoding="utf-8")
        changed.append(path)
    compress(changed)


if __name__ == "__main__":
    main()
