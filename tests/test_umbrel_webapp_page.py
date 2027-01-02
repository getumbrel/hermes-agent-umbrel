"""The Webapp's page reaches browsers as this image changes it.

Run in the image, like the plugin suite. A developer environment without Hermes skips it.
"""

import json
import os
import subprocess
import unittest
from pathlib import Path

DIST = Path(os.environ.get("HERMES_WEBAPP_DIST", "/opt/hermes/apps/desktop/dist-webapp"))

# Every compressed copy in the bundle, and those that no longer say what their file says.
COPIES = """
const fs = require('node:fs'), path = require('node:path'), zlib = require('node:zlib')
const open = { '.br': zlib.brotliDecompressSync, '.gz': zlib.gunzipSync }
const copies = fs.readdirSync(process.argv[1], { recursive: true }).filter(name => open[path.extname(name)])
const read = name => fs.readFileSync(path.join(process.argv[1], name))
const stale = copies.filter(name => !open[path.extname(name)](read(name)).equals(read(name.slice(0, -3))))
console.log(JSON.stringify({ copies: copies.length, stale }))
"""


@unittest.skipUnless(DIST.is_dir(), "needs Hermes's Webapp (run in the image)")
class WebappPage(unittest.TestCase):
    def test_browsers_are_sent_what_the_files_say(self):
        """Hermes sends the copies its build compressed, so a changed file needs new ones."""
        found = json.loads(subprocess.check_output(["node", "-e", COPIES, str(DIST)]))
        self.assertGreater(found["copies"], 0)
        self.assertEqual(found["stale"], [])


if __name__ == "__main__":
    unittest.main()
