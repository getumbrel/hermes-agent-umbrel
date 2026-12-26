#!/usr/bin/env python3
"""Give an agent search results it can open.

An agent with no search key of its own searches through ddgs, a library that asks one free search
engine after another, in no fixed order, until it has enough results. Since November 2026 Brave
Search encrypts where its results lead (https://brave.com/blog/google-goto-anti-scraping/), and
ddgs 9.16.1 hands over what's there instead: `/go/v1/AYD5…`, which names no website. So whenever ddgs
got to Brave first, the agent was told the search went well and had nothing in it to open, and got
the same again for the 20 minutes Hermes keeps an answer.

Two changes to Hermes's ddgs provider:

1. Brave isn't asked, so the results come from the engines whose links lead somewhere.
2. A result whose link names no website is left out, whichever engine it came from. When that leaves
   none, the search fails, and Hermes does what it does for any failed search: it asks the free
   search services it knows (Exa, Parallel, Firecrawl, Keenable) and gives the agent their results.

Carried until the ddgs that Hermes pins leaves Brave out or can read its links; then drop this file,
its COPY and RUN lines in the Dockerfile, and tests/test_umbrel_search_links.py.
On a Hermes bump, a failed apply here is the signal to check whether upstream changed it. Check ddgs's
own release notes when Hermes moves to a newer one: a fix made there leaves these lines as they are.
"""

from pathlib import Path
import os

PATH = Path(os.environ.get("HERMES_DDGS_PROVIDER_PATH", "/opt/hermes/plugins/web/ddgs/provider.py"))

IMPORTS = "import os\nimport subprocess\n"
IMPORTS_RE = "import os\nimport re\nimport subprocess\n"

SEARCH = "def _run_ddgs_search(query: str, safe_limit: int) -> list[dict[str, Any]]:\n"
THAT_OPEN = '''def _that_open(hits: Any) -> list[dict[str, Any]]:
    """The hits whose link names a website. A search with nothing but hits that don't has failed
    (umbrel: patch-umbrel-search-links)."""
    hits = list(hits)
    whole = [hit for hit in hits if re.match(r"https?://[^/]", str(hit.get("href") or hit.get("url") or ""))]
    if hits and not whole:
        raise RuntimeError("none of the results has a link that can be opened")
    return whole


'''

ASK = '''    from ddgs import DDGS  # type: ignore
    results: list[dict[str, Any]] = []
    with DDGS(timeout=10) as client:
        for i, hit in enumerate(client.text(query, max_results=safe_limit)):
'''
ASK_WITHOUT_BRAVE = '''    from ddgs import DDGS  # type: ignore
    from ddgs.engines import ENGINES  # type: ignore
    # Brave encrypts where its results lead, so it has none to give (umbrel: patch-umbrel-search-links).
    ENGINES["text"].pop("brave", None)
    results: list[dict[str, Any]] = []
    with DDGS(timeout=10) as client:
        for i, hit in enumerate(_that_open(client.text(query, max_results=safe_limit))):
'''


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if text.count(old) != 1:
        raise RuntimeError(f"Expected {what} exactly once in {PATH}")
    return text.replace(old, new)


def main() -> None:
    text = PATH.read_text(encoding="utf-8")
    text = replace_once(text, IMPORTS, IMPORTS_RE, "the ddgs provider's imports")
    text = replace_once(text, SEARCH, THAT_OPEN + SEARCH, "the ddgs search")
    text = replace_once(text, ASK, ASK_WITHOUT_BRAVE, "where it asks ddgs")
    PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
