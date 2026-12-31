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
ONE_PATH, TWO_PATH = "FY2026/a/One_OP-5.json", "FY2026/b/Two.xml"
ONE, TWO, REVISED = b'{"exhibit": "one"}', b"<root>two</root>", b'{"exhibit": "one, revised"}'
ONE_SHA, TWO_SHA, REVISED_SHA = (hashlib.sha256(b).hexdigest() for b in (ONE, TWO, REVISED))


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
            "/a/One_OP-5.json": (200, ONE, {}),
            "/b/Two.xml": (200, TWO, {}),
        }
        self.plan_doc = {
            "schema_version": 1, "plan_id": "fixture",
            "basis": "disposable DBDP-149 fixture",
            "entries": [
                {"path": ONE_PATH, "url": self.base + "/a/One_OP-5.json",
                 "url_basis": "advertised", "budget_year": 2026},
                {"path": TWO_PATH, "url": self.base + "/b/Two.xml",
                 "url_basis": "reconstructed", "budget_year": 2026},
            ]}
        self.plan = self.write_plan(self.plan_doc)
        self.stage = self.root / "stage"
        self.ledger = self.root / "ledger.json"
        self.bucket = FakeBucket()
        self.roles_opened = []
        self.approval = None

    def write_plan(self, doc, name="plan.json"):
        path = self.root / name
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()

        def store(profile, owner, role, bucket):
            self.roles_opened.append(role)
            return self.bucket.role({"odba-archive-uploader": "uploader",
                                     "odba-archive-restore": "restore"}[role])

        argv = ["--plan", str(self.plan), "--inventory", str(INVENTORY), "--pin", PIN,
                "--ledger", str(self.ledger), *args]
        with redirect_stdout(out), redirect_stderr(err):
            code = cap.main(argv, store=store)
        return code, out.getvalue(), err.getvalue()

    def plan_sha(self):
        return cap.load_plan(self.plan, cap.load_inventory(INVENTORY, PIN), True)[0]

    def approve(self, rows, name="approval.json"):
        """Write a reviewed approval of exact bytes and use it from now on."""
        self.approval = self.root / name
        self.approval.write_text(json.dumps({
            "schema_version": 1, "plan_id": "fixture", "plan_entries_sha256": self.plan_sha(),
            "basis": "fixture: Peter approved these exact bytes",
            "approved": [{"path": p, "sha256": hashlib.sha256(b).hexdigest(), "size_bytes": len(b)}
                         for p, b in rows]}), encoding="utf-8")
        return self.approval

    def propose(self, name="draft.json"):
        return self.run_cli("propose-approval", "--out", str(self.root / name))

    def approve_proposal(self, name="draft.json"):
        """Peter's review step in the fixture: accept the drafted rows as they are."""
        draft = self.root / name
        doc = json.loads(draft.read_text(encoding="utf-8"))
        doc["basis"] = "fixture: Peter reviewed the drafted rows"
        self.approval = self.root / ("approved-" + name)
        self.approval.write_text(json.dumps(doc), encoding="utf-8")
        return doc

    def approval_args(self):
        return ["--approval", str(self.approval), "--approval-sha", cap.sha256_file(self.approval)]

    def capture(self):
        return self.run_cli("capture", "--stage", str(self.stage), "--allow-loopback-http")

    def upload(self):
        return self.run_cli("upload", "--stage", str(self.stage), *self.approval_args(),
                            "--profile", "uploader", "--owner", "123456789012",
                            "--bucket", "odba-source-archive-test")

    def verify(self, name, *extra):
        return self.run_cli("verify", *self.approval_args(), "--profile", "restore",
                            "--owner", "123456789012", "--bucket", "odba-source-archive-test",
                            "--dest", str(self.root / name),
                            "--receipt-out", str(self.root / f"{name}.json"), *extra)

    def read_ledger(self):
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    def read_receipt(self, name):
        return json.loads((self.root / f"{name}.json").read_text(encoding="utf-8"))

    # --- acceptance: capture, idempotency, verified read-back -------------

    def test_capture_upload_verify_then_repeat_is_idempotent(self):
        code, out, _ = self.capture()
        self.assertEqual(code, 0, out)
        self.assertIn("PASS captured 2/2", out)
        ledger = self.read_ledger()
        one = ledger["observations"][0]
        self.assertEqual((one["path"], one["sha256"], one["result"]), (ONE_PATH, ONE_SHA, "new"))
        # Observed evidence and the plan's URL claim are separate records.
        self.assertEqual(one["observed"]["http_status"], 200)
        self.assertEqual(one["observed"]["final_url"], self.base + "/a/One_OP-5.json")
        self.assertEqual(ledger["observations"][1]["plan"]["url_basis"], "reconstructed")
        self.assertNotIn("url_basis", ledger["observations"][1]["observed"])
        self.assertEqual(sorted(p.name for p in (self.stage / "objects").iterdir()),
                         sorted(o["sha256"] for o in ledger["observations"]))

        code, out, _ = self.propose()
        self.assertEqual(code, 0, out)
        self.assertIn("approves nothing", out)
        doc = self.approve_proposal()
        # DBDP-155: new drafts are v2 and pin each row's one acquisition, tool rows included.
        pins = {o["path"]: o["acquisition_sha256"] for o in ledger["observations"]}
        self.assertEqual(doc["schema_version"], 2)
        self.assertEqual(doc["approved"], [
            {"path": ONE_PATH, "sha256": ONE_SHA, "size_bytes": len(ONE),
             "method": "tool-http", "acquisition_sha256": pins[ONE_PATH]},
            {"path": TWO_PATH, "sha256": TWO_SHA, "size_bytes": len(TWO),
             "method": "tool-http", "acquisition_sha256": pins[TWO_PATH]}])
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(len(self.bucket.versions), 2)
        code, out, _ = self.verify("first")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS 2/2 approved paths verified; 2 distinct", out)
        receipt = self.read_receipt("first")
        approval_sha, approved = cap.load_approval(self.approval, "fixture", self.plan_sha(),
                                                   self.plan_doc["entries"])
        cap.check_receipt(receipt, approval_sha, approved)
        self.assertEqual(receipt["paths"], {ONE_PATH: ONE_SHA, TWO_PATH: TWO_SHA})
        self.assertEqual(receipt["objects"][ONE_SHA]["key"], key(ONE_SHA))

        # Repeat download: same bytes, new observation, nothing new archived.
        code, out, _ = self.capture()
        self.assertEqual(code, 0, out)
        self.assertEqual([o["result"] for o in self.read_ledger()["observations"]],
                         ["new", "new", "repeat", "repeat"])
        self.assertEqual(len(list((self.stage / "objects").iterdir())), 2)
        code, out, _ = self.upload()
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Already archived, pending independent read-back"), 2)
        self.assertNotIn("NOT APPROVED", out)
        self.assertTrue(all(len(v) == 1 for v in self.bucket.versions.values()))
        code, out, _ = self.verify("second")
        self.assertEqual(code, 0, out)
        second = self.read_receipt("second")
        self.assertEqual({d: o["version_id"] for d, o in second["objects"].items()},
                         {d: o["version_id"] for d, o in receipt["objects"].items()})

    def test_changed_bytes_at_same_url_are_never_archived_without_approval(self):
        self.assertEqual(self.capture()[0], 0)
        self.approve([(ONE_PATH, ONE), (TWO_PATH, TWO)])
        Publisher.routes["/a/One_OP-5.json"] = (200, REVISED, {})
        code, out, err = self.capture()
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"REVIEW changed digest; earlier digest kept {ONE_PATH}", out)
        self.assertIn("1 path(s) changed digest", err)
        obs = [o for o in self.read_ledger()["observations"] if o["path"] == ONE_PATH]
        self.assertEqual([o["result"] for o in obs], ["new", "changed-digest"])
        self.assertEqual(obs[1]["sha256"], REVISED_SHA)
        self.assertEqual(cap.sha256_file(self.stage / "objects" / ONE_SHA), ONE_SHA)

        # The approval names the original bytes; the changed bytes get zero writes.
        code, out, _ = self.upload()
        self.assertEqual(code, 0, out)
        self.assertIn(f"NOT APPROVED, will not be archived: {ONE_PATH} sha256 {REVISED_SHA}", out)
        self.assertEqual(self.bucket.puts, 2)
        self.assertNotIn(key(REVISED_SHA), self.bucket.versions)
        self.assertEqual(self.verify("original")[0], 0)
        self.assertEqual(set(self.read_receipt("original")["objects"]), {ONE_SHA, TWO_SHA})

        # Drafting an approval now leaves the ambiguous paths for a person to choose:
        # two digests for One, and (DBDP-155) two acquisitions of the same digest for Two.
        code, out, _ = self.propose()
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"LEFT OUT {ONE_PATH}: 2 different digests; choose one", out)
        self.assertIn(f"LEFT OUT {TWO_PATH}: choose acquisition", out)
        self.assertEqual([r["path"] for r in json.loads((self.root / "draft.json").read_text())["approved"]],
                         [])

        # Only an approval naming the revised bytes archives them.
        self.approve([(ONE_PATH, REVISED), (TWO_PATH, TWO)], "approval-revised.json")
        code, out, _ = self.upload()
        self.assertEqual(code, 0, out)
        self.assertIn(f"NOT APPROVED, will not be archived: {ONE_PATH} sha256 {ONE_SHA}", out)
        self.assertEqual(len(self.bucket.versions), 3)
        self.assertEqual(self.verify("revised")[0], 0)
        self.assertEqual(self.read_receipt("revised")["paths"], {ONE_PATH: REVISED_SHA, TWO_PATH: TWO_SHA})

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
        self.assertIn(f"FAILED {ONE_PATH}: HTTP 404", out)
        self.assertIn(f"FAILED {TWO_PATH}: body looks like an HTML error page", out)
        self.assertIn("FAILED FY2026/c/Three.json:", out)
        self.assertIn("3 capture(s) FAILED", err)
        ledger = self.read_ledger()
        self.assertEqual(ledger["observations"], [])
        self.assertEqual([f["seq"] for f in ledger["failures"]], [1, 2, 3])
        self.assertEqual(list((self.stage / "objects").iterdir()), [])
        self.assertEqual(list((self.stage / "tmp").iterdir()), [])
        # Nothing captured: the draft approves nothing, and an empty approval is refused.
        code, out, _ = self.propose()
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertEqual(out.count("never captured"), 3)
        self.approve_proposal()
        for step in (self.upload, lambda: self.verify("none")):
            code, _, err = step()
            self.assertEqual(code, cap.EXIT_FAILED)
            self.assertIn("approval names no files", err)
        self.assertFalse((self.root / "none.json").exists())
        self.assertEqual((self.roles_opened, self.bucket.puts), ([], 0))

    def test_partial_approved_set_fails_closed_unless_scope_is_explicit(self):
        del Publisher.routes["/b/Two.xml"]
        self.assertEqual(self.capture()[0], cap.EXIT_FAILED)
        self.approve([(ONE_PATH, ONE), (TWO_PATH, TWO)])
        code, _, err = self.upload()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn(f"approved bytes never captured: {TWO_PATH}", err)
        code, _, err = self.verify("partial")
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn(f"approved bytes never captured: {TWO_PATH}", err)
        self.assertFalse((self.root / "partial.json").exists())
        self.assertEqual((self.roles_opened, self.bucket.puts), ([], 0))

        # A subset is fine only when the approval itself names that scope.
        self.approve([(ONE_PATH, ONE)], "approval-subset.json")
        code, out, _ = self.upload()
        self.assertEqual(code, 0, out)
        self.assertIn(f"OUTSIDE APPROVED SCOPE, not archived: {TWO_PATH}", out)
        self.assertEqual(self.bucket.puts, 1)
        code, out, _ = self.verify("subset")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS 1/1 approved paths verified; 1 distinct", out)
        self.assertEqual(self.read_receipt("subset")["paths"], {ONE_PATH: ONE_SHA})

    def test_same_bytes_under_two_paths_are_one_object_two_paths(self):
        Publisher.routes["/b/Two.xml"] = (200, ONE, {})
        self.plan_doc["entries"][1]["path"] = "FY2026/b/Two.json"
        self.plan = self.write_plan(self.plan_doc)
        self.assertEqual(self.capture()[0], 0)
        self.approve([(ONE_PATH, ONE), ("FY2026/b/Two.json", ONE)])
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(self.bucket.puts, 1)
        code, out, _ = self.verify("dup")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS 2/2 approved paths verified; 1 distinct", out)
        self.assertEqual(self.read_receipt("dup")["paths"],
                         {ONE_PATH: ONE_SHA, "FY2026/b/Two.json": ONE_SHA})

    # --- receipt only after exact read-back ------------------------------

    def test_no_receipt_without_upload_or_on_corrupt_read_back(self):
        self.assertEqual(self.capture()[0], 0)
        self.approve([(ONE_PATH, ONE), (TWO_PATH, TWO)])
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
        self.approve([(ONE_PATH, ONE), (TWO_PATH, TWO)])
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(self.verify("first")[0], 0)
        receipt = self.root / "first.json"
        code, out, _ = self.verify("replay", "--receipt-in", str(receipt),
                                   "--receipt-sha", cap.sha256_file(receipt))
        self.assertEqual(code, 0, out)
        code, _, err = self.verify("badpin", "--receipt-in", str(receipt), "--receipt-sha", "0" * 64)
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("independent SHA-256", err)
        # A receipt for one approval does not replay under another.
        self.approve([(ONE_PATH, ONE)], "approval-subset.json")
        code, _, err = self.verify("other", "--receipt-in", str(receipt),
                                   "--receipt-sha", cap.sha256_file(receipt))
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("receipt header does not match this approval", err)
        with self.assertRaises(AwsError):
            self.bucket.role("restore").put(ONE_SHA, self.stage / "objects" / ONE_SHA)
        with self.assertRaises(AwsError):
            self.bucket.role("uploader").exact_current(ONE_SHA)

    def test_staged_object_corruption_blocks_upload(self):
        self.assertEqual(self.capture()[0], 0)
        self.approve([(ONE_PATH, ONE), (TWO_PATH, TWO)])
        (self.stage / "objects" / ONE_SHA).write_bytes(b"changed on disk")
        code, _, err = self.upload()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("staged object missing or corrupt", err)
        self.assertEqual((self.roles_opened, self.bucket.puts), ([], 0))

    def test_approval_is_pinned_and_bound_to_exact_bytes_and_source_set(self):
        self.assertEqual(self.capture()[0], 0)
        approval = self.approve([(ONE_PATH, ONE), (TWO_PATH, TWO)])
        good_sha = cap.sha256_file(approval)
        doc = json.loads(approval.read_text(encoding="utf-8"))

        def refused(mutate, message, approval_sha=None):
            changed = copy.deepcopy(doc)
            mutate(changed)
            approval.write_text(json.dumps(changed), encoding="utf-8")
            code, _, err = self.run_cli(
                "upload", "--stage", str(self.stage), "--approval", str(approval),
                "--approval-sha", approval_sha or cap.sha256_file(approval), "--profile", "u",
                "--owner", "123456789012", "--bucket", "odba-source-archive-test")
            self.assertEqual(code, cap.EXIT_FAILED, err)
            self.assertIn(message, err)

        refused(lambda d: None, "independently recorded SHA-256", approval_sha="0" * 64)
        refused(lambda d: d["approved"][0].update(size_bytes=len(ONE) + 1), "approved bytes never captured")
        refused(lambda d: d["approved"][0].update(sha256=TWO_SHA), "approved bytes never captured")
        refused(lambda d: d["approved"][0].update(path="FY2026/z/Other.json"), "not in the plan")
        refused(lambda d: d["approved"].append(dict(d["approved"][0])), "names a path twice")
        refused(lambda d: d.update(plan_entries_sha256="0" * 64), "different source set")
        refused(lambda d: d.update(basis="DRAFT for review"), "still a draft")
        refused(lambda d: d.update(approved=[]), "names no files")
        self.assertEqual((self.roles_opened, self.bucket.puts), ([], 0))
        # Changing the plan's source set invalidates the ledger and the approval.
        approval.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(cap.sha256_file(approval), good_sha)
        self.plan_doc["entries"][0]["url"] += "?changed"
        self.plan = self.write_plan(self.plan_doc)
        code, _, err = self.upload()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("different source set", err)
        self.assertEqual(self.roles_opened, [])

    # --- DBDP-175: redirects are held to the plan URL rule before they are followed

    def test_redirect_targets_are_checked_before_they_are_followed(self):
        # Real transport against the loopback server. One_OP-5 moved within the
        # allowed loopback host; Two points at a non-loopback http host
        # (TEST-NET-1), which must be refused without a connection attempt.
        Publisher.routes["/old/One_OP-5.json"] = (302, b"moved", {"Location": "/a/One_OP-5.json"})
        Publisher.routes["/old/Two.xml"] = (302, b"moved", {"Location": "http://192.0.2.1/b/Two.xml"})
        self.plan_doc["entries"][0]["url"] = self.base + "/old/One_OP-5.json"
        self.plan_doc["entries"][1]["url"] = self.base + "/old/Two.xml"
        self.plan = self.write_plan(self.plan_doc)
        code, out, err = self.capture()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn(f"CAPTURED {ONE_PATH} sha256 {ONE_SHA}", out)
        self.assertIn(f"FAILED {TWO_PATH}: redirect refused before it was followed: "
                      "source URL must be https: 'http://192.0.2.1/b/Two.xml'", out)
        self.assertIn("1 capture(s) FAILED", err)
        ledger = self.read_ledger()
        (obs,) = ledger["observations"]
        self.assertEqual((obs["path"], obs["sha256"]), (ONE_PATH, ONE_SHA))
        self.assertEqual(obs["observed"]["requested_url"], self.base + "/old/One_OP-5.json")
        self.assertEqual(obs["observed"]["final_url"], self.base + "/a/One_OP-5.json")
        self.assertEqual(obs["observed"]["http_status"], 200)
        self.assertEqual([f["path"] for f in ledger["failures"]], [TWO_PATH])
        self.assertEqual([p.name for p in (self.stage / "objects").iterdir()], [ONE_SHA])
        self.assertEqual(list((self.stage / "tmp").iterdir()), [])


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
        _, plan_id, entries = cap.load_plan(CANDIDATE_PLAN, self.baseline)
        self.assertEqual(plan_id, "fy2026-recovered-links")
        self.assertNotIn("status", self.doc)
        dead = json.loads((REPO / "data/dead_links_fy2026.json").read_text(encoding="utf-8"))
        recovered = {d["advertised_url"] for d in dead if d.get("now_live_at_recheck") is True}
        self.assertEqual(len(recovered), 5)
        self.assertEqual({e["url"] for e in entries}, recovered)
        self.assertTrue(all(e["url_basis"] == "advertised" for e in entries))
        manifest = json.loads((REPO / "data/source_manifest.json").read_text(encoding="utf-8"))
        # DBDP-173 registered these five, each under its own plan path and
        # URL; no other registry entry carries one of their URLs.
        by_url = {}
        for v in manifest.values():
            if v.get("source_url") in recovered:
                by_url.setdefault(v["source_url"], []).append(v["path"])
        self.assertEqual(by_url, {e["url"]: [e["path"]] for e in entries})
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
        doc["status"] = "approved"  # approval lives in its own file, never on the plan
        with self.assertRaisesRegex(ValueError, "not a v1 plan"):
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
