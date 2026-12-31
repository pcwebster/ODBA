"""DBDP-175: source capture holds every redirect target to check_url before
it is requested. Offline: a fake transport stands in for the network, records
each URL a request is sent to and each body that is read. No socket is opened.
"""
from email.message import Message
import hashlib
import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
import urllib.error
import urllib.request
import urllib.response

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import source_capture as cap

PATH = "FY2026/a/One_OP-5.json"
BODY = b'{"exhibit": "one"}'
BODY_SHA = hashlib.sha256(BODY).hexdigest()
START = "https://publisher.example/Docs/old/One_OP-5.json"
MOVED = "https://files.publisher.example/Docs/new/One_OP-5.json"
NOW = "2026-12-11T03:30:00Z"
REFUSED = "redirect refused before it was followed"


class _Body(io.BytesIO):
    def __init__(self, data, url, log):
        super().__init__(data)
        self.url, self.log = url, log

    def read(self, *args):
        self.log.append(self.url)
        return super().read(*args)


class FakeWeb(urllib.request.BaseHandler):
    """routes: url -> (status, headers, body). A URL with no route is a test bug."""

    def __init__(self, routes):
        self.routes = routes
        self.requested = []  # every URL a request was sent to, in order
        self.read = []       # every URL whose response body was read

    def _answer(self, req):
        url = req.full_url
        self.requested.append(url)
        status, headers, body = self.routes[url]
        message = Message()
        for name, value in headers.items():
            message[name] = value
        response = urllib.response.addinfourl(_Body(body, url, self.read), message, url, status)
        response.msg = "fixture"
        return response

    https_open = http_open = _answer


def redirect(location, code=302):
    return code, {"Location": location}, b"redirect body that must never be read"


def ok(body=BODY):
    return 200, {"Content-Length": str(len(body))}, body


class RedirectFixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = Path(tmp.name).resolve() / "stage"
        self.lines = []

    def run_capture(self, routes, start=START, loopback=False):
        web = FakeWeb(routes)
        opener = cap.capture_opener(loopback, transports=[web])
        ledger = cap.new_ledger("fixture", "0" * 64)
        entry = {"path": PATH, "url": start, "url_basis": "advertised", "budget_year": 2026}
        failed, changed = cap.capture(
            [entry], self.stage, ledger, now=lambda: NOW, allow_loopback_http=loopback,
            report=self.lines.append,
            fetch=lambda url, sink: cap.http_fetch(url, sink, loopback, opener=opener))
        return web, ledger, failed, changed

    def assert_nothing_staged(self, ledger):
        self.assertEqual(ledger["observations"], [])
        self.assertEqual(list((self.stage / "objects").iterdir()), [])
        self.assertEqual(list((self.stage / "tmp").iterdir()), [])


class AllowedRedirects(RedirectFixture):
    def test_https_redirect_is_followed_and_the_ledger_keeps_its_meaning(self):
        web, ledger, failed, changed = self.run_capture({START: redirect(MOVED), MOVED: ok()})
        self.assertEqual((failed, changed), (0, 0))
        self.assertEqual(web.requested, [START, MOVED])
        self.assertIn(MOVED, web.read)
        (obs,) = ledger["observations"]
        self.assertEqual(set(obs), cap.TOOL_OBSERVATION)
        self.assertEqual(obs["observed"], {
            "method": "GET", "requested_url": START, "final_url": MOVED, "http_status": 200,
            "retrieved_at_utc": NOW,
            "response_headers": {"Content-Type": None, "Content-Length": str(len(BODY)),
                                 "Last-Modified": None, "ETag": None}})
        self.assertEqual((obs["sha256"], obs["size_bytes"], obs["result"]), (BODY_SHA, len(BODY), "new"))
        self.assertEqual(obs["plan"], {"url": START, "url_basis": "advertised"})
        cap.check_ledger(ledger)
        self.assertEqual((self.stage / "objects" / BODY_SHA).read_bytes(), BODY)
        self.assertEqual(ledger["failures"], [])

    def test_relative_location_and_a_chain_are_followed(self):
        hop = "https://publisher.example/Docs/hop/One_OP-5.json"
        web, ledger, failed, _ = self.run_capture({
            START: redirect("/Docs/hop/One_OP-5.json", 301), hop: redirect(MOVED, 307), MOVED: ok()})
        self.assertEqual(failed, 0)
        self.assertEqual(web.requested, [START, hop, MOVED])
        self.assertEqual(ledger["observations"][0]["observed"]["final_url"], MOVED)

    def test_loopback_http_redirect_is_followed_only_with_the_fixture_flag(self):
        start, moved = "http://127.0.0.1:8000/old.json", "http://127.0.0.1:8000/new.json"
        routes = {start: redirect(moved), moved: ok()}
        web, ledger, failed, _ = self.run_capture(routes, start=start, loopback=True)
        self.assertEqual(failed, 0)
        self.assertEqual(web.requested, [start, moved])
        self.assertEqual(ledger["observations"][0]["observed"]["final_url"], moved)
        web, ledger, failed, _ = self.run_capture(routes, start=start, loopback=False)
        self.assertEqual((failed, web.requested), (1, []))
        self.assertIn("must be https", ledger["failures"][0]["error"])


class RefusedRedirects(RedirectFixture):
    def refused(self, target, loopback=False, start=START):
        web, ledger, failed, changed = self.run_capture(
            {start: redirect(target), target: ok()}, start=start, loopback=loopback)
        self.assertEqual((failed, changed), (1, 0))
        # No request reached the target, and no body was read from anywhere.
        self.assertEqual(web.requested, [start])
        self.assertEqual(web.read, [])
        self.assert_nothing_staged(ledger)
        (failure,) = ledger["failures"]
        self.assertEqual((failure["path"], failure["attempted_at_utc"]), (PATH, NOW))
        return failure["error"]

    def test_non_https_scheme_is_refused_before_it_is_requested(self):
        for target in ("http://files.publisher.example/Docs/new/One_OP-5.json",
                       "ftp://files.publisher.example/Docs/new/One_OP-5.json"):
            with self.subTest(target=target):
                error = self.refused(target)
                self.assertIn(REFUSED, error)
                self.assertIn("must be https", error)

    def test_schemes_urllib_itself_refuses_are_never_requested(self):
        for target in ("file:///etc/passwd", "data:application/json,%7B%7D"):
            with self.subTest(target=target):
                self.assertEqual(self.refused(target), "HTTP 302")

    def test_disallowed_host_is_refused_before_any_body_is_read(self):
        loop = "http://127.0.0.1:8000/old.json"
        cases = [
            # (target, loopback flag, start, expected message)
            ("http://127.0.0.1:8000/new.json", False, START, "must be https"),
            ("http://192.0.2.10/new.json", True, loop, "must be https"),
            ("http://localhost:8000/new.json", True, loop, "must be https"),
            ("http://files.publisher.example/new.json", True, START, "must be https"),
            ("https://user:secret@files.publisher.example/new.json", False, START, "invalid source URL"),
        ]
        for target, loopback, start, message in cases:
            with self.subTest(target=target, loopback=loopback):
                error = self.refused(target, loopback=loopback, start=start)
                self.assertIn(REFUSED, error)
                self.assertIn(message, error)

    def test_refusal_on_the_second_hop_stops_there(self):
        hop = "https://publisher.example/Docs/hop/One_OP-5.json"
        bad = "http://files.publisher.example/Docs/new/One_OP-5.json"
        web, ledger, failed, _ = self.run_capture({START: redirect(hop), hop: redirect(bad), bad: ok()})
        self.assertEqual(failed, 1)
        self.assertEqual(web.requested, [START, hop])
        self.assertNotIn(bad, web.read)
        self.assertIn(REFUSED, ledger["failures"][0]["error"])
        self.assert_nothing_staged(ledger)

    def test_redirect_loop_fails_closed(self):
        other = "https://publisher.example/Docs/other/One_OP-5.json"
        web, ledger, failed, _ = self.run_capture({START: redirect(other), other: redirect(START)})
        self.assertEqual(failed, 1)
        self.assertLessEqual(len(web.requested), 12)
        self.assertEqual(ledger["failures"][0]["error"], "HTTP 302")
        self.assert_nothing_staged(ledger)


class FetchAndOpenerRules(unittest.TestCase):
    def test_fetch_checks_the_requested_url_before_sending_anything(self):
        for url, loopback, message in [
                ("http://publisher.example/x.json", False, "must be https"),
                ("http://publisher.example/x.json", True, "must be https"),
                ("ftp://publisher.example/x.json", False, "must be https"),
                ("file:///etc/passwd", False, "invalid source URL"),
                ("https://user:secret@publisher.example/x.json", False, "invalid source URL")]:
            with self.subTest(url=url, loopback=loopback):
                web = FakeWeb({})
                chunks = []
                with self.assertRaisesRegex(ValueError, message):
                    cap.http_fetch(url, chunks.append, loopback,
                                   opener=cap.capture_opener(loopback, transports=[web]))
                self.assertEqual((web.requested, chunks), ([], []))

    def test_capture_opener_can_reach_https_only(self):
        def kinds(opener):
            return {type(handler) for handler in opener.handlers}

        def reachable(opener):
            # Schemes a transport can open. An environment proxy only re-routes
            # a request; it is not a transport, and "unknown" always raises.
            return {scheme for scheme, handlers in opener.handle_open.items()
                    if scheme != "unknown"
                    and any(not isinstance(h, urllib.request.ProxyHandler) for h in handlers)}

        default = cap.capture_opener()
        self.assertIn(urllib.request.HTTPSHandler, kinds(default))
        self.assertIn(cap.CheckedRedirects, kinds(default))
        for absent in (urllib.request.HTTPHandler, urllib.request.FileHandler,
                       urllib.request.FTPHandler, urllib.request.DataHandler):
            self.assertNotIn(absent, kinds(default))
        # The stock redirect handler, which follows without asking, is not installed.
        self.assertNotIn(urllib.request.HTTPRedirectHandler, kinds(default))
        self.assertEqual(reachable(default), {"https"})
        loopback = cap.capture_opener(True)
        self.assertEqual(reachable(loopback), {"https", "http"})
        self.assertFalse([h for h in loopback.handlers if type(h) is cap.CheckedRedirects
                          and not h.allow_loopback_http])
        for url in ("file:///etc/passwd", "ftp://publisher.example/x.json", "data:,x"):
            with self.subTest(url=url), self.assertRaisesRegex(urllib.error.URLError, "unknown url type"):
                default.open(url)

    def test_final_url_check_after_the_fetch_is_kept(self):
        # A fetcher that reports a final URL the rule refuses is still refused afterwards.
        with TemporaryDirectory() as tmp:
            stage = Path(tmp).resolve() / "stage"
            ledger = cap.new_ledger("fixture", "0" * 64)

            def fetch(url, sink):
                sink(BODY)
                return 200, "http://files.publisher.example/x.json", {}

            entry = {"path": PATH, "url": START, "url_basis": "advertised", "budget_year": 2026}
            failed, _ = cap.capture([entry], stage, ledger, fetch=fetch, now=lambda: NOW,
                                    report=lambda line: None)
            self.assertEqual(failed, 1)
            self.assertIn("must be https", ledger["failures"][0]["error"])
            self.assertEqual(ledger["observations"], [])
            self.assertEqual(list((stage / "objects").iterdir()), [])

    def test_ledger_field_meanings_are_unchanged(self):
        self.assertEqual(cap.NOT_VERIFIED, ["http_status", "response_headers", "final_url",
                                            "that these bytes came from url_followed"])
        self.assertEqual(cap.TOOL_OBSERVATION, {"seq", "path", "sha256", "size_bytes", "plan", "observed",
                                                "result", "method", "acquisition", "acquisition_sha256"})


if __name__ == "__main__":
    unittest.main()
