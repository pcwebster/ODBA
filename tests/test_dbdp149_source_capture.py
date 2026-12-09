"""DBDP-149 disposable fixture: capture, idempotency, changed digest, failed
capture and exact-version read-back, against a local HTTP server and an
in-memory versioned, create-only bucket. No network beyond 127.0.0.1 and no AWS.
"""
import base64
import copy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import source_capture as cap
from source_archive_recovery import AwsError, key

INVENTORY = REPO / "data/source_archive/inventory.json"
PIN = (REPO / "data/source_archive/inventory.sha256").read_text().split()[0]
CANDIDATE_PLAN = REPO / "data/source_archive/capture_plans/fy2026_recovered_links.json"


class Publisher(BaseHTTPRequestHandler):
    """Serves whatever the test put in ``routes``: path -> (status, body, headers)."""
    routes = {}

    def do_GET(self):
        status, body, headers = self.routes.get(self.path, (404, b"not found", {}))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if "Content-Length" not in headers:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class FakeBucket:
    """Versioned bucket with create-only writes, no deletes, and split roles."""

    def __init__(self):
        self.versions = {}  # key -> list of (version_id, bytes)
        self.puts = 0

    def role(self, name):
        return _Role(self, name)


class _Role:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name

    def put(self, digest, path):
        if self.name != "uploader":
            raise AwsError("put-object", "AccessDenied")
        self.bucket.puts += 1
        if key(digest) in self.bucket.versions:
            raise AwsError("put-object", "PreconditionFailed")
        data = Path(path).read_bytes()
        ver = f"fixture-version-{len(self.bucket.versions) + 1}"
        self.bucket.versions[key(digest)] = [(ver, data)]
        return {"VersionId": ver,
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")}

    def exact_current(self, digest):
        if self.name != "restore":
            raise AwsError("list-object-versions", "AccessDenied")
        found = self.bucket.versions.get(key(digest), [])
        if len(found) != 1:
            raise ValueError(f"expected one current version, no delete marker: {digest}")
        return found[0][0]

    def get(self, digest, ver, target, size):
        if self.name != "restore":
            raise AwsError("get-object", "AccessDenied")
        if target.exists():
            raise ValueError("restore target already exists")
        matches = [data for v, data in self.bucket.versions.get(key(digest), []) if v == ver]
        if not matches:
            raise AwsError("get-object", "NoSuchVersion")
        target.write_bytes(matches[0])
        if target.stat().st_size != size or cap.sha256_file(target) != digest:
            raise ValueError(f"restored exact version, size or checksum failed: {digest}")


class CaptureFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Publisher)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        Publisher.routes = {
            "/a/One_OP-5.json": (200, b'{"exhibit": "one"}', {}),
            "/b/Two.xml": (200, b"<root>two</root>", {}),
        }
        self.plan_doc = {
            "schema_version": 1, "plan_id": "fixture", "status": "approved",
            "basis": "disposable DBDP-149 fixture",
            "entries": [
                {"path": "FY2026/a/One_OP-5.json", "url": self.base + "/a/One_OP-5.json",
                 "url_basis": "advertised", "budget_year": 2026},
                {"path": "FY2026/b/Two.xml", "url": self.base + "/b/Two.xml",
                 "url_basis": "reconstructed", "budget_year": 2026},
            ]}
        self.plan = self.write_plan(self.plan_doc)
        self.stage = self.root / "stage"
        self.ledger = self.root / "ledger.json"
        self.bucket = FakeBucket()

    def write_plan(self, doc, name="plan.json"):
        path = self.root / name
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        store = lambda profile, owner, role, bucket: self.bucket.role(
            {"odba-archive-uploader": "uploader", "odba-archive-restore": "restore"}[role])
        argv = ["--plan", str(self.plan), "--inventory", str(INVENTORY), "--pin", PIN,
                "--ledger", str(self.ledger), *args]
        with redirect_stdout(out), redirect_stderr(err):
            code = cap.main(argv, store=store)
        return code, out.getvalue(), err.getvalue()

    def capture(self):
        return self.run_cli("capture", "--stage", str(self.stage), "--allow-loopback-http")

    def upload(self):
        return self.run_cli("upload", "--stage", str(self.stage), "--profile", "uploader",
                            "--owner", "123456789012", "--bucket", "odba-source-archive-test")

    def verify(self, name, *extra):
        return self.run_cli("verify", "--profile", "restore", "--owner", "123456789012",
                            "--bucket", "odba-source-archive-test", "--dest", str(self.root / name),
                            "--receipt-out", str(self.root / f"{name}.json"), *extra)

    def read_ledger(self):
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    # --- acceptance: capture, idempotency, verified read-back -------------

    def test_capture_upload_verify_then_repeat_is_idempotent(self):
        code, out, _ = self.capture()
        self.assertEqual(code, 0, out)
        self.assertIn("PASS captured 2/2", out)
        ledger = self.read_ledger()
        one = ledger["observations"][0]
        digest_one = hashlib.sha256(b'{"exhibit": "one"}').hexdigest()
        self.assertEqual((one["path"], one["sha256"], one["result"]),
                         ("FY2026/a/One_OP-5.json", digest_one, "new"))
        # Observed evidence and the plan's URL claim are separate records.
        self.assertEqual(one["observed"]["http_status"], 200)
        self.assertEqual(one["observed"]["final_url"], self.base + "/a/One_OP-5.json")
        self.assertEqual(ledger["observations"][1]["plan"]["url_basis"], "reconstructed")
        self.assertNotIn("url_basis", ledger["observations"][1]["observed"])
        self.assertEqual(sorted(p.name for p in (self.stage / "objects").iterdir()),
                         sorted(o["sha256"] for o in ledger["observations"]))

        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(len(self.bucket.versions), 2)
        code, out, _ = self.verify("first")
        self.assertEqual(code, 0, out)
        receipt = json.loads((self.root / "first.json").read_text())
        cap.check_receipt(receipt, cap.sha256_file(self.ledger), cap.ledger_digests(self.read_ledger()))
        self.assertEqual(receipt["objects"][digest_one]["key"], key(digest_one))

        # Repeat download: same bytes, new observation, nothing new archived.
        code, out, _ = self.capture()
        self.assertEqual(code, 0, out)
        self.assertEqual([o["result"] for o in self.read_ledger()["observations"]],
                         ["new", "new", "repeat", "repeat"])
        self.assertEqual(len(list((self.stage / "objects").iterdir())), 2)
        code, out, _ = self.upload()
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Already archived, pending independent read-back"), 2)
        self.assertTrue(all(len(v) == 1 for v in self.bucket.versions.values()))
        code, out, _ = self.verify("second")
        self.assertEqual(code, 0, out)
        second = json.loads((self.root / "second.json").read_text())
        self.assertEqual({d: o["version_id"] for d, o in second["objects"].items()},
                         {d: o["version_id"] for d, o in receipt["objects"].items()})

    def test_changed_digest_keeps_both_and_asks_for_review(self):
        self.assertEqual(self.capture()[0], 0)
        first = self.read_ledger()["observations"][0]["sha256"]
        Publisher.routes["/a/One_OP-5.json"] = (200, b'{"exhibit": "one, revised"}', {})
        code, out, err = self.capture()
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn("REVIEW changed digest; earlier digest kept FY2026/a/One_OP-5.json", out)
        self.assertIn("1 path(s) changed digest", err)
        obs = [o for o in self.read_ledger()["observations"] if o["path"] == "FY2026/a/One_OP-5.json"]
        self.assertEqual([o["result"] for o in obs], ["new", "changed-digest"])
        self.assertNotEqual(obs[1]["sha256"], first)
        self.assertEqual(cap.sha256_file(self.stage / "objects" / first), first)
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(len(self.bucket.versions), 3)
        self.assertEqual(self.verify("both")[0], 0)
        self.assertEqual(len(json.loads((self.root / "both.json").read_text())["objects"]), 3)

    # --- failed capture is visible and stages nothing --------------------

    def test_failed_captures_are_reported_and_not_staged(self):
        Publisher.routes = {
            "/b/Two.xml": (200, b"<!DOCTYPE html><html>Page not found</html>", {}),
        }
        self.plan_doc["entries"].append({"path": "FY2026/c/Three.json", "url": self.base + "/c/Three.json",
                                         "url_basis": "advertised", "budget_year": 2026})
        Publisher.routes["/c/Three.json"] = (200, b'{"short": 1}', {"Content-Length": "999"})
        self.plan = self.write_plan(self.plan_doc)
        code, out, err = self.capture()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("FAILED FY2026/a/One_OP-5.json: HTTP 404", out)
        self.assertIn("FAILED FY2026/b/Two.xml: body looks like an HTML error page", out)
        self.assertIn("FAILED FY2026/c/Three.json:", out)
        self.assertIn("3 capture(s) FAILED", err)
        ledger = self.read_ledger()
        self.assertEqual(ledger["observations"], [])
        self.assertEqual([f["seq"] for f in ledger["failures"]], [1, 2, 3])
        self.assertEqual(list((self.stage / "objects").iterdir()), [])
        self.assertEqual(list((self.stage / "tmp").iterdir()), [])
        # Nothing captured: verify refuses to write any receipt.
        code, _, err = self.verify("none")
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("nothing captured", err)
        self.assertFalse((self.root / "none.json").exists())

    def test_partial_failure_is_named_at_upload(self):
        del Publisher.routes["/b/Two.xml"]
        self.assertEqual(self.capture()[0], cap.EXIT_FAILED)
        code, _, err = self.upload()
        self.assertEqual(code, 0)
        self.assertIn("NOT CAPTURED FY2026/b/Two.xml", err)
        self.assertEqual(len(self.bucket.versions), 1)

    # --- receipt only after exact read-back ------------------------------

    def test_no_receipt_without_upload_or_on_corrupt_read_back(self):
        self.assertEqual(self.capture()[0], 0)
        code, _, err = self.verify("early")
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("expected one current version", err)
        self.assertFalse((self.root / "early.json").exists())
        self.assertEqual(self.upload()[0], 0)
        corrupt_key = next(iter(self.bucket.versions))
        ver, _ = self.bucket.versions[corrupt_key][0]
        self.bucket.versions[corrupt_key] = [(ver, b"tampered")]
        code, _, err = self.verify("corrupt")
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("checksum failed", err)
        self.assertFalse((self.root / "corrupt.json").exists())

    def test_replay_with_pinned_receipt_and_roles_stay_split(self):
        self.assertEqual(self.capture()[0], 0)
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(self.verify("first")[0], 0)
        receipt = self.root / "first.json"
        code, out, _ = self.verify("replay", "--receipt-in", str(receipt),
                                   "--receipt-sha", cap.sha256_file(receipt))
        self.assertEqual(code, 0, out)
        code, _, err = self.verify("badpin", "--receipt-in", str(receipt), "--receipt-sha", "0" * 64)
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("independent SHA-256", err)
        digest = next(iter(cap.ledger_digests(self.read_ledger())))
        with self.assertRaises(AwsError):
            self.bucket.role("restore").put(digest, self.stage / "objects" / digest)
        with self.assertRaises(AwsError):
            self.bucket.role("uploader").exact_current(digest)

    def test_staged_object_corruption_blocks_upload(self):
        self.assertEqual(self.capture()[0], 0)
        target = next((self.stage / "objects").iterdir())
        target.write_bytes(b"changed on disk")
        code, _, err = self.upload()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("staged object missing or corrupt", err)
        self.assertEqual(self.bucket.puts, 0)

    def test_candidate_plan_can_capture_but_not_archive(self):
        self.plan_doc["status"] = "candidate"
        self.plan = self.write_plan(self.plan_doc)
        self.assertEqual(self.capture()[0], 0)
        code, _, err = self.upload()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("still a candidate", err)
        self.assertEqual(self.bucket.puts, 0)
        # Approving changes only the status line, so the same ledger stays valid.
        self.plan_doc["status"] = "approved"
        self.plan = self.write_plan(self.plan_doc)
        self.assertEqual(self.upload()[0], 0)
        self.plan_doc["entries"][0]["url"] += "?changed"
        self.plan = self.write_plan(self.plan_doc)
        code, _, err = self.upload()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("different source set", err)


class PlanRules(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.baseline = cap.load_inventory(INVENTORY, PIN)
        self.doc = json.loads(CANDIDATE_PLAN.read_text(encoding="utf-8"))

    def load(self, doc, loopback=False):
        path = self.root / "p.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return cap.load_plan(path, self.baseline, loopback)

    def test_candidate_plan_is_exactly_the_five_recovered_links(self):
        _, plan_id, status, entries = cap.load_plan(CANDIDATE_PLAN, self.baseline)
        self.assertEqual((plan_id, status), ("fy2026-recovered-links", "candidate"))
        dead = json.loads((REPO / "data/dead_links_fy2026.json").read_text(encoding="utf-8"))
        recovered = {d["advertised_url"] for d in dead if d.get("now_live_at_recheck") is True}
        self.assertEqual(len(recovered), 5)
        self.assertEqual({e["url"] for e in entries}, recovered)
        self.assertTrue(all(e["url_basis"] == "advertised" for e in entries))
        manifest = json.loads((REPO / "data/source_manifest.json").read_text(encoding="utf-8"))
        registered_urls = {v.get("source_url") for v in manifest.values()}
        self.assertFalse(recovered & registered_urls)
        self.assertFalse({e["path"] for e in entries} & set(self.baseline))

    def test_refuses_baseline_paths_unsafe_paths_and_bad_urls(self):
        fy26 = next(p for p in sorted(self.baseline) if p.startswith("FY2026/"))
        cases = [
            ("path", fy26, "175-file baseline"),
            ("path", "FY2026/" + fy26[len("FY2026/"):].upper(), "175-file baseline"),
            ("path", "FY2026/../x.json", "unsafe plan path"),
            ("path", "/abs/x.json", "unsafe plan path"),
            ("url", "http://comptroller.example/x.json", "must be https"),
            ("url", "https://user:pw@comptroller.example/x.json", "invalid source URL"),
            ("url_basis", "guessed", "url_basis"),
            ("budget_year", 2027, "wrong year"),
        ]
        for field, value, message in cases:
            with self.subTest(field=field, value=value):
                doc = copy.deepcopy(self.doc)
                doc["entries"][0][field] = value
                with self.assertRaisesRegex(ValueError, message):
                    self.load(doc)
        doc = copy.deepcopy(self.doc)
        doc["entries"].append(dict(doc["entries"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.load(doc)
        doc = copy.deepcopy(self.doc)
        doc["entries"][0]["url"] = "http://localhost:9/x.json"
        with self.assertRaisesRegex(ValueError, "must be https"):
            self.load(doc, loopback=True)
        doc["entries"][0]["url"] = "http://127.0.0.1:9/x.json"
        with self.assertRaisesRegex(ValueError, "must be https"):
            self.load(doc)
        self.load(doc, loopback=True)

    def test_loopback_flag_is_capture_only(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit):
            cap.main(["--plan", str(CANDIDATE_PLAN), "--inventory", str(INVENTORY), "--pin", PIN,
                      "--ledger", str(self.root / "l.json"), "upload", "--allow-loopback-http"])

    def test_error_page_guard(self):
        self.assertTrue(cap.looks_like_error_page("x.json", b"<html>"))
        self.assertFalse(cap.looks_like_error_page("x.json", b"\xef\xbb\xbf {\"a\": 1}"))
        self.assertTrue(cap.looks_like_error_page("x.xml", b"  <!DOCTYPE HTML>"))
        self.assertFalse(cap.looks_like_error_page("x.xml", b"<?xml version='1.0'?>"))
        self.assertFalse(cap.looks_like_error_page("x.pdf", b"%PDF-1.7"))


if __name__ == "__main__":
    unittest.main()
