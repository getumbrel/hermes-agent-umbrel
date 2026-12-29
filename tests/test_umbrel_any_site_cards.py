"""A saved card for any website goes to the shop its person said yes to, and to nobody else.

Runs on the patched image's Python, like the plugin suite: Hermes's own vault and its own browser, on a small
web of shops, ads and payment companies that's made up here. Its pages tell what's written into them, so it's
known who got the card. A developer environment without Hermes skips these checks.
"""

import http.server
import importlib.util
import json
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.request import urlopen

if importlib.util.find_spec("hermes_cli") is not None:
    from agent.managed_worker import APPROVAL_FRAME_FIELDS
    from agent.vault_store import VaultError, VaultStore
    from browser.supervisor import SUPERVISOR_REGISTRY, _schedule
    from gateway.session_pending_controls import PendingControls
    from hermes_cli.browser_runtime import chromium_executable
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools import browser_vault_tool
    from tui_gateway.contracts.canonical_sessions import CanonicalPendingPrompt
else:
    browser_vault_tool = None

CARD = {
    "card_number": "4242424242424242", "exp_month": "07", "exp_year": "2029", "cvc": "123",
    "cardholder_name": "Ada Example", "billing_postal_code": "94107",
}
NAME = {"name": "Ada Example"}
NUMBERS = {"number": "4242424242424242", "expiry": "07/29", "code": "123"}

NAME_FIELD = "<input name=name autocomplete=cc-name>"
FIELDS = "<input name=number autocomplete=cc-number><input name=expiry autocomplete=cc-exp><input name=code autocomplete=cc-csc>"
FORM = NAME_FIELD + FIELDS


def frame(address, more=""):
    return f'<iframe src="https://{address}" width=500 height=200 {more}></iframe>'


STRIPE = frame("js.stripe.com/card")
PAGES = {
    # Shops with a form of their own.
    "https://www.shop.test/pay": FORM,
    "https://www.other.test/pay": FORM,
    "http://www.shop.test/pay": FORM,
    "https://www.shop.test/pay-beside-an-ad": FORM + frame("ads.example/card"),
    "https://www.shop.test/home": "<input name=q placeholder=Search><input name=zip placeholder='ZIP code'>",
    # The number, expiry and code in a frame.
    "https://www.shop.test/stripe": NAME_FIELD + STRIPE,
    "https://www.shop.test/stripe-a1": NAME_FIELD + frame("a1.js.stripe.com/card"),
    "https://www.shop.test/own": NAME_FIELD + frame("pay.shop.test/card"),
    "https://www.shop.test/stripe-in-own": NAME_FIELD + frame("pay.shop.test/stripe"),
    "https://www.shop.test/checkout": frame("checkout.stripe.com/pay"),
    "https://www.shop.test/one-by-one": NAME_FIELD + "".join(frame(f"js.stripe.com/{field}") for field in NUMBERS),
    "https://js.stripe.com/card": FIELDS,
    "https://a1.js.stripe.com/card": FIELDS,
    "https://pay.shop.test/card": FIELDS,
    "https://pay.shop.test/stripe": STRIPE,
    "https://checkout.stripe.com/pay": NAME_FIELD + STRIPE,
    # A frame for each field, which has the others too, out of sight, for the browser's autofill. The number's
    # shows no more than the last four once it's left, and the expiry's starts over as it gets the focus.
    "https://js.stripe.com/number": """<input name=hidden-code autocomplete=cc-csc tabindex=-1 style="width: 1px">
      <input name=number autocomplete=cc-number onblur="this.value = '•••• •••• •••• ' + this.value.slice(-4)">""",
    "https://js.stripe.com/expiry": """<input name=hidden-number autocomplete=cc-number tabindex=-1 style="width: 1px">
      <input name=expiry autocomplete=cc-exp onfocus="queueMicrotask(() => { this.value = '' })">""",
    "https://js.stripe.com/code": """<input name=hidden-number autocomplete=cc-number tabindex=-1 style="width: 1px">
      <input name=code autocomplete=cc-csc>""",
    # Frames that aren't the shop's, or a payment company's it put there.
    "https://www.shop.test/ad": NAME_FIELD + frame("ads.example/card"),
    "https://www.shop.test/ad-with-stripe": NAME_FIELD + frame("ads.example/stripe"),
    "https://www.shop.test/alike": NAME_FIELD + frame("js.stripe.com.evil.test/card") + frame("notjs.stripe.com/card"),
    "https://www.shop.test/no-address": NAME_FIELD + f"<iframe srcdoc='{FIELDS}{STRIPE}' width=500 height=300></iframe>",
    "https://www.shop.test/out-of-sight": NAME_FIELD + f"<div style='display: none'>{STRIPE}</div>",
    "https://shop.github.io/pay": NAME_FIELD + frame("someone.github.io/card"),
    "https://ads.example/card": FIELDS,
    "https://ads.example/stripe": STRIPE,
    "https://js.stripe.com.evil.test/card": FIELDS,
    "https://notjs.stripe.com/card": FIELDS,
    "https://someone.github.io/card": FIELDS,
}
# What's written into a field, and whether the page shows it as dots.
TELL = """<script>addEventListener("input", ({target}) => fetch("/written", {method: "POST", keepalive: true, body:
  JSON.stringify([target.name, target.value, getComputedStyle(target).webkitTextSecurity])}), true)</script>"""


class Web:
    """The pages, over http and https, and what was written into them."""

    def __init__(self, folder):
        self.written = written = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
                page = PAGES.get(f"{scheme}://{self.headers['Host']}{self.path}")
                self.send_response(404 if page is None else 200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(f"<!doctype html>{TELL}{page or ''}".encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"] or 0))
                if self.path == "/written":
                    written.append((self.headers["Host"], *json.loads(body)))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_):
                pass

        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=shops",
                        "-keyout", folder / "key.pem", "-out", folder / "cert.pem"], check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(folder / "cert.pem", folder / "key.pem")
        self.servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        self.servers[1].socket = context.wrap_socket(self.servers[1].socket, server_side=True, do_handshake_on_connect=False)
        for server in self.servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        self.ports = [server.server_port for server in self.servers]

    def close(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()


@unittest.skipIf(browser_vault_tool is None, "Requires the Hermes image")
class AnySiteCards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = Path(cls.enterClassContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        cls.web = Web(folder)
        cls.addClassCleanup(cls.web.close)
        browser = subprocess.Popen(
            [chromium_executable(), "--headless=new", "--no-sandbox", "--remote-debugging-port=0", "--no-proxy-server",
             "--ignore-certificate-errors", f"--user-data-dir={folder / 'browser'}", "--window-size=1200,1600",
             "--host-resolver-rules=MAP *:80 127.0.0.1:{}, MAP *:443 127.0.0.1:{}".format(*cls.web.ports), "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(browser.wait)
        cls.addClassCleanup(browser.terminate)
        port = folder / "browser" / "DevToolsActivePort"
        while not (port.exists() and port.read_text().count("\n")):
            time.sleep(0.1)
        cls.devtools = f"http://127.0.0.1:{port.read_text().splitlines()[0]}/json"
        cls.supervisor = SUPERVISOR_REGISTRY.get_or_start(
            task_id="shops", cdp_url=json.load(urlopen(f"{cls.devtools}/version"))["webSocketDebuggerUrl"])
        cls.addClassCleanup(SUPERVISOR_REGISTRY.stop_all)
        cls.enterClassContext(mock.patch.multiple(browser_vault_tool, _ensure_supervisor=lambda _: cls.supervisor,
                                                  _bot_desktop_browser_session=lambda _: False))

    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(home))
        self.vault = VaultStore()
        self.card = self.vault.add_item("payment", "Visa •••• 4242", CARD, any_site=True)

    def cdp(self, method, params, tab=None):
        session = tab and self.cdp("Target.attachToTarget", {"targetId": tab, "flatten": True})["sessionId"]
        return _schedule(self.supervisor._cdp(method, params, session_id=session), self.supervisor._loop, timeout=20)["result"]

    def pay(self, *pages, card=None, answer="accept", while_asked=None, agent_is_on_last=True):
        """Open these pages, have the agent pay, and see what it's told, what its person was asked, and who got what."""
        before = [tab["id"] for tab in json.load(urlopen(f"{self.devtools}/list")) if tab["type"] == "page"]
        tabs = [self.cdp("Target.createTarget", {"url": page})["targetId"] for page in pages]
        for tab in before:
            self.cdp("Target.closeTarget", {"targetId": tab})
        time.sleep(0.7)
        self.supervisor.set_driven_target(tabs[-1] if agent_is_on_last else None)
        self.web.written.clear()
        asked = []

        def ask(message, description, *, details, **_):
            asked.append(SimpleNamespace(message=message, description=description, **details["payment"]))
            if while_asked:
                while_asked(tabs[-1])
                time.sleep(0.7)
            return answer

        with mock.patch("approval.prompt.request_elicitation_consent", ask):
            told = json.loads(browser_vault_tool.browser_vault_fill((card or self.card).id, task_id="shops"))
        time.sleep(0.3)
        got = {}
        for site, field, value, _ in self.web.written:
            got.setdefault(site, {})[field] = value
        return SimpleNamespace(told=told, asked=asked, got=got)

    def test_it_goes_into_the_page_its_person_said_yes_to(self):
        paid = self.pay("https://www.shop.test/pay")
        self.assertTrue(paid.told["success"], paid.told)
        self.assertEqual(paid.got, {"www.shop.test": {**NAME, **NUMBERS}})
        [asked] = paid.asked
        self.assertEqual(asked.message, "Fill payment card 'Visa •••• 4242' on https://www.shop.test")
        self.assertIn("No saved card has been used on www.shop.test before.", asked.description)
        self.assertEqual((asked.card, asked.origin, asked.site, asked.any_site, asked.first_time),
                         ("Visa •••• 4242", "https://www.shop.test", "shop.test", True, True))

        # They're asked the next time too, about a shop that isn't new any more.
        [again] = self.pay("https://www.shop.test/pay").asked
        self.assertIs(again.first_time, False)
        self.assertNotIn("No saved card", again.description)

        refused = self.pay("https://www.other.test/pay", answer="decline")
        self.assertEqual((refused.told["error_type"], refused.got), ("payment_declined", {}))
        self.assertEqual([use[0] for use in self.vault.get_meta(self.card.id).used_on], ["https://www.shop.test"])

    def test_it_goes_into_a_payment_companys_frame_and_the_shops_own(self):
        for page, site in {"stripe": "js.stripe.com", "stripe-a1": "a1.js.stripe.com", "own": "pay.shop.test",
                           "stripe-in-own": "js.stripe.com"}.items():
            with self.subTest(page):
                paid = self.pay(f"https://www.shop.test/{page}")
                self.assertEqual(paid.got, {site: NUMBERS, "www.shop.test": NAME})
                self.assertEqual(paid.told["frames"], [f"https://{site}"])
                self.assertEqual([asked.origin for asked in paid.asked], ["https://www.shop.test"])
        with self.subTest("a payment company's checkout, with a frame of its own"):
            self.assertEqual(self.pay("https://www.shop.test/checkout").got,
                             {"checkout.stripe.com": NAME, "js.stripe.com": NUMBERS})

    def test_it_goes_into_the_fields_people_see(self):
        paid = self.pay("https://www.shop.test/one-by-one")
        self.assertTrue(paid.told["success"], paid.told)
        self.assertEqual(paid.got, {"js.stripe.com": NUMBERS, "www.shop.test": NAME})
        self.assertEqual({field for _, field, _, shown in self.web.written if shown == "disc"}, {"number", "code"})

    def test_an_app_is_told_what_the_question_is_about(self):
        [asked] = self.pay("https://www.shop.test/pay").asked
        payment = {part: value for part, value in vars(asked).items() if part not in ("message", "description")}
        events = SimpleNamespace(lock=threading.RLock(), publish=lambda *_, **__: None)
        shown = PendingControls(events).register("chat", "route", 1, {
            "request_id": "one", "command": asked.message, "description": asked.description, "payment": payment})
        self.assertEqual(CanonicalPendingPrompt.model_validate(shown).payment.model_dump(), payment)
        self.assertIn("payment", APPROVAL_FRAME_FIELDS)

    def test_nobody_is_asked_where_it_cant_go(self):
        for page in ("home", "ad", "ad-with-stripe", "alike", "no-address", "out-of-sight"):
            with self.subTest(page):
                paid = self.pay(f"https://www.shop.test/{page}")
                self.assertIn("No payment form fields were found", paid.told["error"])
                self.assertEqual((paid.asked, paid.got), ([], {}))
        with self.subTest("somebody else's page at an address people share"):
            paid = self.pay("https://shop.github.io/pay")
            self.assertEqual((paid.asked, paid.got), ([], {}))
        with self.subTest("a page that isn't secure"):
            paid = self.pay("http://www.shop.test/pay")
            self.assertEqual((paid.told["error_type"], paid.asked, paid.got), ("insecure_page", [], {}))

    def test_an_ad_beside_the_form_gets_nothing(self):
        self.assertEqual(self.pay("https://www.shop.test/pay-beside-an-ad").got, {"www.shop.test": {**NAME, **NUMBERS}})

    def test_a_page_that_changes_while_theyre_asked_gets_nothing(self):
        def goes_to(address):
            return lambda tab: self.cdp("Page.navigate", {"url": address}, tab)

        for address in ("https://www.other.test/pay", "https://www.shop.test/ad-with-stripe"):
            with self.subTest(address):
                paid = self.pay("https://www.shop.test/pay", while_asked=goes_to(address))
                self.assertEqual([asked.origin for asked in paid.asked], ["https://www.shop.test"])
                self.assertEqual((paid.told["success"], paid.got), (False, {}))
        with self.subTest("its frame alone"):
            swap = {"expression": "document.querySelector('iframe').src = 'https://ads.example/card'"}
            paid = self.pay("https://www.shop.test/stripe", while_asked=lambda tab: self.cdp("Runtime.evaluate", swap, tab))
            self.assertEqual((len(paid.asked), paid.told["success"], paid.got), (1, False, {}))

    def test_of_several_checkouts_the_one_the_agent_is_on(self):
        shops = ("https://www.shop.test/pay", "https://www.other.test/pay")
        self.assertEqual(list(self.pay(*shops).got), ["www.other.test"])
        with self.subTest("not known which"):
            paid = self.pay(*shops, agent_is_on_last=False)
            self.assertEqual((paid.told["error_type"], paid.asked, paid.got), ("several_checkouts", [], {}))
            self.assertIn("https://www.other.test, https://www.shop.test", paid.told["error"])
        with self.subTest("only one has a form"):
            paid = self.pay("https://www.shop.test/pay", "https://www.other.test/home", agent_is_on_last=False)
            self.assertEqual(list(paid.got), ["www.shop.test"])

    def test_a_card_for_one_website_stays_there(self):
        card = self.vault.add_item("payment", "Mastercard •••• 4444", CARD, origin="https://www.shop.test")
        paid = self.pay("https://www.other.test/pay", card=card)
        self.assertEqual((paid.told["success"], paid.asked, paid.got), (False, [], {}))
        paid = self.pay("https://www.shop.test/stripe", card=card)
        self.assertEqual(paid.got, {"js.stripe.com": NUMBERS, "www.shop.test": NAME})
        # Its uses from before they were noted aren't known, so nothing is said about them.
        self.assertFalse(paid.asked[0].any_site)
        self.assertNotIn("No saved card", paid.asked[0].description)
        self.assertFalse(hasattr(paid.asked[0], "first_time"))

    def test_a_card_can_be_moved_from_one_website_to_any_and_back(self):
        card = self.vault.add_item("payment", "Mastercard •••• 4444", CARD, origin="https://www.shop.test")
        moved = self.vault.update_item(card.id, any_site=True)
        self.assertEqual((moved.any_site, moved.origin), (True, None))
        self.assertIsNone(self.vault.used_before("https://www.shop.test"))
        self.assertIs(self.vault.used_before("https://www.other.test"), False)
        self.vault.record_use(card.id, "https://www.other.test/pay?step=2")
        self.assertIs(self.vault.used_before("https://www.other.test"), True)

        back = self.vault.update_item(card.id, origin="https://www.other.test")
        self.assertEqual((back.any_site, back.origin), (False, "https://www.other.test"))
        self.assertEqual(self.vault.resolve_secret(card.id)["card_number"], CARD["card_number"])

        for change in ({"any_site": True, "origin": "https://www.shop.test"}, {"any_site": False}):
            with self.subTest(change), self.assertRaises(VaultError):
                self.vault.update_item(self.card.id, **change)
        login = {"identifier_type": "email", "identifier": "ada@example.com", "password": "correct horse"}
        with self.assertRaises(VaultError):
            self.vault.add_item("login", "Shop", login, any_site=True)


if __name__ == "__main__":
    unittest.main()
