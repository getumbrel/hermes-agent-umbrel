"""The dashboard the Hermes Agent app keeps for Murmur 0.19 and older never hands out the Webapp's
key: its service drops HERMES_DASHBOARD_SESSION_TOKEN (and the umbrelOS sign-in) before Hermes
starts, so the page it serves carries a page key of its own, and nothing it says or logs carries
the Webapp's. Runs in the image, on its own dashboard service script."""

import os
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

RUN = Path("/etc/s6-overlay/s6-rc.d/dashboard/run")
KEY = "webapp-key-that-stays-with-the-gateway-7c1e09"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def fetch(url):
    with urllib.request.urlopen(url, timeout=5) as res:
        return res.read().decode()


@unittest.skipUnless(RUN.is_file(), "runs in the image")
class DashboardKeepsItsOwnKey(unittest.TestCase):
    def test_the_dashboard_page_never_carries_the_webapp_key(self):
        port = free_port()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # The script drops to hermes with s6's s6-setuidgid; here it stays the test's own user.
        shims = Path(tmp.name)
        (shims / "s6-setuidgid").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (shims / "s6-setuidgid").chmod(0o755)
        env = {
            **os.environ,
            "PATH": os.pathsep.join([str(shims), "/opt/hermes/.venv/bin", os.environ.get("PATH", "")]),
            "HERMES_DASHBOARD": "1",
            "HERMES_DASHBOARD_HOST": "127.0.0.1",
            "HERMES_DASHBOARD_PORT": str(port),
            "HERMES_UMBREL_APP_PROXY_AUTH": "1",
            # As the Hermes Agent app's package gives them, to the container as a whole.
            "HERMES_DASHBOARD_SESSION_TOKEN": KEY,
            "HERMES_UMBREL_SIGNIN": "1",
        }
        out = tempfile.TemporaryFile()
        self.addCleanup(out.close)
        # The service as s6 runs it, but with this environment rather than with-contenv's.
        proc = subprocess.Popen(["sh", str(RUN)], env=env, stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(proc.wait, 30)
        self.addCleanup(proc.terminate)

        page = None
        deadline = time.monotonic() + 90
        while page is None and time.monotonic() < deadline and proc.poll() is None:
            try:
                page = fetch(f"http://127.0.0.1:{port}/")
            except OSError:
                time.sleep(0.5)
        out.seek(0)
        self.assertIsNotNone(page, f"the dashboard didn't answer:\n{out.read().decode(errors='replace')[-3000:]}")

        self.assertIn("__HERMES_SESSION_TOKEN__", page)
        self.assertNotIn(KEY, page)
        self.assertNotIn(KEY, fetch(f"http://127.0.0.1:{port}/api/status"))
        out.seek(0)
        self.assertNotIn(KEY, out.read().decode(errors="replace"))


if __name__ == "__main__":
    unittest.main()
