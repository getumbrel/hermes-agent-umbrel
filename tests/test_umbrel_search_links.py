"""Every result an agent's web search hands it has a link it can open.

Runs on the patched image's Python: Hermes's own search over the ddgs it ships, reading pages laid out
like the search engines' own, with nothing asked of the network. A developer environment without Hermes
skips these checks.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

HERMES = importlib.util.find_spec("hermes_cli") is not None

# What a result on Brave has for a link since November 2026.
ENCRYPTED = [f"/go/v1/AYD5CDvys3Pbay-6jAFnmfYmMSOnis12CyBZpq1hgFo{n:02}" for n in range(17)]


def brave(links):
    return "".join(
        f'<div class="snippet" data-type="web"><a href="{link}"><div class="title">Moon facts</div></a></div>'
        for link in links
    )


def duckduckgo(links):
    return "".join(
        f'<div class="links_main result__body"><h2><a href="{link}">Moon facts</a></h2><a href="{link}">All of them</a></div>'
        for link in links
    )


@unittest.skipUnless(HERMES, "Requires the Hermes image")
class SearchLinks(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"HERMES_HOME": home}))
        self.pages, self.asked = {}, []
        # Brave's turn comes first, as it does for one search in a few.
        self.enterContext(mock.patch("ddgs.ddgs.shuffle", lambda engines: engines.sort()))
        self.enterContext(mock.patch("ddgs.http_client.HttpClient.request", lambda _, *args, **kwargs: self.page(*args)))

    def page(self, _method, url):
        host = urlsplit(url).hostname
        self.asked.append(host)
        page = self.pages.get(host)
        return SimpleNamespace(status_code=200 if page else 503, text=page or "")

    def search(self):
        """What the agent gets, from the search it makes with nothing set up."""
        from tools import web_tools
        from tools.web_result_cache import search_memo

        web_tools._ensure_web_plugins_loaded()
        from plugins.web.ddgs import provider

        self.assertEqual(web_tools._get_search_backend(), "ddgs")
        search_memo.clear()
        self.addCleanup(search_memo.clear)
        # Here instead of in the process of its own that Hermes gives a search, which would have none of these pages.
        with mock.patch.object(provider, "_run_ddgs_search_bounded", provider._run_ddgs_search):
            return json.loads(web_tools.web_search_tool("NASA Moon facts"))

    def test_the_results_come_from_an_engine_whose_links_open(self):
        moon = [f"https://science.nasa.gov/moon/{n}" for n in range(12)]
        self.pages = {"search.brave.com": brave(ENCRYPTED), "html.duckduckgo.com": duckduckgo(moon)}
        found = self.search()
        self.assertEqual([hit["url"] for hit in found["data"]["web"]], moon[:5])
        self.assertNotIn("search.brave.com", self.asked)

    def test_a_result_that_leads_nowhere_is_left_out(self):
        self.pages = {"html.duckduckgo.com": duckduckgo(["/moon", "https://science.nasa.gov/moon/", "https:///moon", "https://www.esa.int/moon"])}
        self.assertEqual(
            [(hit["position"], hit["url"]) for hit in self.search()["data"]["web"]],
            [(1, "https://science.nasa.gov/moon/"), (2, "https://www.esa.int/moon")],
        )

    def test_when_none_lead_anywhere_hermes_asks_the_free_search_services(self):
        self.pages = {"html.duckduckgo.com": duckduckgo(ENCRYPTED)}
        theirs = {"title": "Moon facts", "url": "https://science.nasa.gov/moon/facts/", "description": "", "position": 1}
        with mock.patch("plugins.web.keyless_mcp.search_with_failover", return_value={"success": True, "data": {"web": [theirs]}}) as asked:
            found = self.search()
        asked.assert_called_once()
        self.assertTrue(found["success"])
        self.assertEqual(found["data"]["web"], [theirs])


if __name__ == "__main__":
    unittest.main()
