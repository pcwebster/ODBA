"""DBDP-155 disposable fixture: record a source file Peter downloaded himself in
a browser (``capture-manual``), then approve, upload and verify it with a pinned
acquisition record. Fixture only: no network, no browser and no AWS. The bucket
is DBDP-149's in-memory versioned, create-only fake.
"""
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "tests"))
import source_capture as cap
NATIVE_READ_MARK_OF_WEB = cap.read_mark_of_web  # before any test patches it
from test_dbdp149_source_capture import FakeBucket, INVENTORY, PIN

ONE_PATH, TWO_PATH = "FY2026/a/One_OP-5.json", "FY2026/b/Two.xml"
ONE_URL = "https://comptroller.example/Docs/FY2026/a/One_OP-5.json"
TWO_URL = "https://comptroller.example/Docs/FY2026/b/Two.xml"
ONE, TWO, REVISED = b'{"exhibit": "one"}', b"<root>two</root>", b'{"exhibit": "one, revised"}'
ONE_SHA, TWO_SHA, REVISED_SHA = (hashlib.sha256(b).hexdigest() for b in (ONE, TWO, REVISED))
# 2026-12-10 22:30 ET (EST, UTC-5): one Eastern day, two UTC days.
LATE_EVENING = "2026-12-11T03:30:00Z"


def zone_identifier(host_url):
    return f"[ZoneTransfer]\r\nZoneId=3\r\nReferrerUrl=https://comptroller.example/\r\nHostUrl={host_url}\r\n"


def edge_zone_identifier(host_url):
    """The stream as Edge wrote it on Peter's laptop (DBDP-178): no trailing
    line break, and the HostUrl value ends in a NUL terminator."""
    return f"[ZoneTransfer]\r\nZoneId=3\r\nHostUrl={host_url}\x00"


class ManualHelpers(unittest.TestCase):
    """Shared fixture and helpers; holds no tests itself."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        self.plan_doc = {
            "schema_version": 1, "plan_id": "fixture-manual",
            "basis": "disposable DBDP-155 fixture",
            "entries": [
                {"path": ONE_PATH, "url": ONE_URL, "url_basis": "advertised", "budget_year": 2026},
                {"path": TWO_PATH, "url": TWO_URL, "url_basis": "advertised", "budget_year": 2026},
            ]}
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps(self.plan_doc), encoding="utf-8")
        self.stage = self.root / "stage"
        self.ledger = self.root / "ledger.json"
        self.bucket = FakeBucket()
        self.roles_opened = []
        self.approval = None
        self.clock = LATE_EVENING
        self.motw = None  # raw Zone.Identifier text, or None when absent
        # No request may leave this process in the manual path.
        for target in (mock.patch.object(cap.urllib.request, "urlopen", side_effect=AssertionError("network")),
                       mock.patch.object(cap, "http_fetch", side_effect=AssertionError("fetch called")),
                       mock.patch.object(cap, "utc_now", lambda: self.clock),
                       mock.patch.object(cap, "read_mark_of_web", lambda path: self.motw)):
            target.start()
            self.addCleanup(target.stop)

    # --- helpers ---------------------------------------------------------

    def plan_sha(self):
        return cap.load_plan(self.plan, cap.load_inventory(INVENTORY, PIN), True)[0]

    def write_v1_ledger_with_failures(self, paths=(ONE_PATH, TWO_PATH)):
        """Peter's real DBDP-149 ledger shape: v1, HTTP 403 failures, no observations."""
        urls = {e["path"]: e["url"] for e in self.plan_doc["entries"]}
        self.ledger.write_text(json.dumps({
            "schema_version": 1, "plan_id": "fixture-manual", "plan_entries_sha256": self.plan_sha(),
            "observations": [],
            "failures": [{"seq": n, "path": p, "plan": {"url": urls[p], "url_basis": "advertised"},
                          "attempted_at_utc": "2026-12-09T03:44:0%dZ" % n, "error": "HTTP 403"}
                         for n, p in enumerate(paths, 1)]}, indent=2), encoding="utf-8")

    def save(self, name, data, folder=None):
        folder = folder or self.inbox
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(data)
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

    def manual(self, file, path=ONE_PATH, downloaded_on="2026-12-10", *extra):
        return self.run_cli("capture-manual", "--stage", str(self.stage), "--path", path, "--file", str(file),
                            "--acquired-by", "Fixture Operator", "--downloaded-on", downloaded_on, *extra)

    def read_ledger(self):
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    def staged(self):
        objects = self.stage / "objects"
        return sorted(p.name for p in objects.iterdir()) if objects.exists() else []

    def propose(self, name="draft.json"):
        return self.run_cli("propose-approval", "--out", str(self.root / name))

    def approve_doc(self, doc, name="approval.json"):
        self.approval = self.root / name
        self.approval.write_text(json.dumps(doc), encoding="utf-8")
        return self.approval

    def approve_draft(self, name="draft.json"):
        doc = json.loads((self.root / name).read_text(encoding="utf-8"))
        doc["basis"] = "fixture: Peter reviewed the drafted rows"
        self.approve_doc(doc, "approved-" + name)
        return doc

    def approval_args(self):
        return ["--approval", str(self.approval), "--approval-sha", cap.sha256_file(self.approval)]

    def upload(self):
        return self.run_cli("upload", "--stage", str(self.stage), *self.approval_args(),
                            "--profile", "uploader", "--owner", "123456789012",
                            "--bucket", "odba-source-archive-test")

    def verify(self, name):
        return self.run_cli("verify", *self.approval_args(), "--profile", "restore",
                            "--owner", "123456789012", "--bucket", "odba-source-archive-test",
                            "--dest", str(self.root / name), "--receipt-out", str(self.root / f"{name}.json"))

    def obs_for(self, path):
        return [o for o in self.read_ledger()["observations"] if o["path"] == path]


class ManualFixture(ManualHelpers):
    # --- 1, 14: a new operator download, and the v1 ledger upgrade --------

    def test_manual_capture_records_operator_download_and_upgrades_v1_ledger(self):
        self.write_v1_ledger_with_failures()
        old_failures = json.loads(self.ledger.read_text(encoding="utf-8"))["failures"]
        saved = self.save("One_OP-5.json", ONE)
        code, out, err = self.manual(saved, ONE_PATH, "2026-12-10", "--browser", "Microsoft Edge 143")
        self.assertEqual(code, 0, err)
        self.assertIn(f"CAPTURED (operator download) {ONE_PATH} sha256 {ONE_SHA}", out)
        self.assertIn("PASS operator download recorded", out)
        ledger = self.read_ledger()
        self.assertEqual(ledger["schema_version"], 2)
        self.assertEqual(ledger["failures"], old_failures)  # the five 403s stay as they were
        self.assertEqual(ledger["held"], [])
        [obs] = ledger["observations"]
        self.assertEqual((obs["seq"], obs["method"], obs["result"], obs["sha256"], obs["size_bytes"]),
                         (3, "operator-browser", "new", ONE_SHA, len(ONE)))
        self.assertNotIn("observed", obs)
        att = obs["attested"]
        self.assertEqual(att["acquired_by"], "Fixture Operator")
        self.assertEqual(att["browser"], "Microsoft Edge 143")
        self.assertEqual(att["url_followed"], ONE_URL)
        self.assertEqual(att["downloaded_on_et"], "2026-12-10")
        self.assertEqual(att["date_basis"], "operator-attested-same-day")
        self.assertEqual(att["ingested_at_utc"], LATE_EVENING)
        self.assertEqual(att["mark_of_web"], "absent")
        self.assertEqual(att["not_verified"], cap.NOT_VERIFIED)
        self.assertEqual(obs["acquisition"], {
            "seq": 3, "path": ONE_PATH, "sha256": ONE_SHA, "size_bytes": len(ONE),
            "method": "operator-browser", "acquired_by": "Fixture Operator",
            "downloaded_on_et": "2026-12-10", "date_basis": "operator-attested-same-day",
            "mark_of_web": "absent"})
        canonical = json.dumps(obs["acquisition"], sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(obs["acquisition_sha256"], hashlib.sha256(canonical).hexdigest())
        self.assertEqual(self.staged(), [ONE_SHA])
        self.assertEqual(list((self.stage / "tmp").iterdir()), [])
        self.assertEqual(saved.read_bytes(), ONE)  # the saved file is read, never moved or changed
        self.assertNotIn("comptroller.example/\r", self.ledger.read_text(encoding="utf-8"))

    # --- 2, 3: repeat and changed digest; CLI exit codes 0 and 2 ----------

    def test_repeat_is_exit_0_and_changed_digest_is_exit_2_with_both_kept(self):
        self.write_v1_ledger_with_failures()
        self.assertEqual(self.manual(self.save("One_OP-5.json", ONE))[0], 0)
        code, out, _ = self.manual(self.save("One_OP-5 (1).json", ONE))
        self.assertEqual(code, 0)
        self.assertIn(f"REPEAT (same digest, nothing new to archive) {ONE_PATH}", out)
        self.assertEqual(self.staged(), [ONE_SHA])
        code, out, err = self.manual(self.save("One_OP-5 (2).json", REVISED))
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"REVIEW changed digest; earlier digest kept {ONE_PATH}", out)
        self.assertIn("REVIEW", err)
        self.assertEqual([o["result"] for o in self.obs_for(ONE_PATH)], ["new", "repeat", "changed-digest"])
        self.assertEqual(self.staged(), sorted([ONE_SHA, REVISED_SHA]))
        # 7: the Edge " (N)" suffix is accepted and the saved name is kept.
        self.assertEqual([o["attested"]["saved_filename"] for o in self.obs_for(ONE_PATH)],
                         ["One_OP-5.json", "One_OP-5 (1).json", "One_OP-5 (2).json"])

    # --- 4, 5: mark-of-the-web --------------------------------------------

    def test_mark_of_web_differs_is_held_and_never_approval_eligible(self):
        self.write_v1_ledger_with_failures()
        cases = [
            ("https://comptroller.example/Docs/FY2026/a/Other.json", "different path, same host"),
            ("https://mirror.example/Docs/FY2026/a/One_OP-5.json", "different host"),
            ("http://comptroller.example/Docs/FY2026/a/One_OP-5.json", "different scheme"),
            ("about:internet", "no usable URL"),
        ]
        for seq, (host_url, label) in enumerate(cases, 3):
            with self.subTest(label):
                self.motw = zone_identifier(host_url)
                code, out, err = self.manual(self.save("One_OP-5.json", ONE))
                self.assertEqual(code, cap.EXIT_REVIEW, err)
                self.assertIn(f"HELD mark-of-web differs {ONE_PATH}", out)
                ledger = self.read_ledger()
                self.assertEqual(ledger["observations"], [])
                self.assertEqual(ledger["held"][-1]["seq"], seq)
                self.assertEqual(self.staged(), [])
                self.assertNotIn(host_url, self.ledger.read_text(encoding="utf-8"))
        # A held download is not in the draft, and an approval naming its bytes cannot upload.
        code, out, _ = self.propose()
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"LEFT OUT {ONE_PATH}: never captured", out)
        self.approve_doc({"schema_version": 1, "plan_id": "fixture-manual",
                          "plan_entries_sha256": self.plan_sha(), "basis": "fixture approval",
                          "approved": [{"path": ONE_PATH, "sha256": ONE_SHA, "size_bytes": len(ONE)}]})
        code, _, err = self.upload()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("approved bytes never captured", err)
        self.assertEqual((self.roles_opened, self.bucket.puts), ([], 0))

    def test_mark_of_web_matches_or_absent_passes_and_stores_only_the_result(self):
        self.write_v1_ledger_with_failures()
        self.motw = zone_identifier("https://COMPTROLLER.example:443/Docs/FY2026/a/One%5FOP-5.json?x=1")
        self.assertEqual(self.manual(self.save("One_OP-5.json", ONE))[0], 0)
        self.motw = "[ZoneTransfer]\r\nZoneId=3\r\n"  # present, but records no download URL
        self.assertEqual(self.manual(self.save("One_OP-5 (1).json", ONE))[0], 0)
        self.assertEqual([o["attested"]["mark_of_web"] for o in self.obs_for(ONE_PATH)], ["matches", "absent"])
        self.assertNotIn("COMPTROLLER", self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(cap.mark_of_web_result(None, ONE_URL), "absent")
        # ReferrerUrl is never used as the download URL.
        self.assertEqual(cap.mark_of_web_result(f"[ZoneTransfer]\nReferrerUrl={ONE_URL}\n", ONE_URL), "absent")

    def test_edge_nul_terminated_host_url_matches_and_still_holds_a_different_path(self):
        # DBDP-178: Edge's NUL terminator alone must not hold a download from the plan URL.
        self.write_v1_ledger_with_failures()
        self.motw = edge_zone_identifier(ONE_URL)
        code, out, err = self.manual(self.save("One_OP-5.json", ONE))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.obs_for(ONE_PATH)[-1]["attested"]["mark_of_web"], "matches")
        self.assertEqual(self.read_ledger()["held"], [])
        # The same terminator on a different path is still held.
        self.motw = edge_zone_identifier("https://comptroller.example/Docs/FY2026/a/Other.json")
        code, out, _ = self.manual(self.save("One_OP-5 (1).json", ONE))
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"HELD mark-of-web differs {ONE_PATH}", out)
        self.assertNotIn("Other.json", self.ledger.read_text(encoding="utf-8"))
        # Only trailing NULs are dropped: one inside the URL, or before more text, still differs.
        self.assertEqual(cap.mark_of_web_result(edge_zone_identifier(ONE_URL + "\x00\x00"), ONE_URL), "matches")
        self.assertEqual(cap.mark_of_web_result(edge_zone_identifier(ONE_URL.replace("/a/", "/a\x00/")), ONE_URL),
                         "differs")
        self.assertEqual(cap.mark_of_web_result(edge_zone_identifier(ONE_URL + "\x00.exe"), ONE_URL), "differs")
        # A truly missing or empty HostUrl is still absent.
        self.assertEqual(cap.mark_of_web_result("[ZoneTransfer]\r\nHostUrl=\r\n", ONE_URL), "absent")
        self.assertEqual(cap.mark_of_web_result("[ZoneTransfer]\r\nZoneId=3\r\n", ONE_URL), "absent")

    def test_malformed_nul_host_url_is_held_through_the_cli(self):
        # DBDP-178 review c8244276717: a present HostUrl that is only a NUL, or that
        # starts with one, must stay held, not become absent or match.
        self.write_v1_ledger_with_failures()
        cases = [("[ZoneTransfer]\r\nZoneId=3\r\nHostUrl=\x00", "only a NUL"),
                 (edge_zone_identifier("\x00" + ONE_URL), "leading NUL before the plan URL")]
        for n, (stream, label) in enumerate(cases):
            with self.subTest(label):
                self.motw = stream
                name = "One_OP-5.json" if n == 0 else f"One_OP-5 ({n}).json"
                code, out, err = self.manual(self.save(name, ONE))
                self.assertEqual(code, cap.EXIT_REVIEW, out + err)
                self.assertIn(f"HELD mark-of-web differs {ONE_PATH}", out)
                ledger = self.read_ledger()
                self.assertEqual(ledger["observations"], [])
                self.assertEqual(len(ledger["held"]), n + 1)
                self.assertEqual(self.staged(), [])
        code, out, _ = self.propose()
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"LEFT OUT {ONE_PATH}: never captured", out)

    # --- 6: refusals: exit 1, nothing staged, ledger untouched --------------

    def test_refusals_stage_nothing_and_leave_the_ledger_untouched(self):
        self.write_v1_ledger_with_failures(paths=(ONE_PATH,))
        ledger_bytes = self.ledger.read_bytes()
        self.stage.mkdir()
        good = self.save("One_OP-5.json", ONE)
        self.save("One_OP-5.json", ONE, self.stage / "x")
        repo_link = self.inbox / "repo-link"
        try:  # Windows without symlink rights cannot make these; those cases are then skipped
            (self.inbox / "stage-link").symlink_to(self.stage, target_is_directory=True)
            repo_link.symlink_to(REPO, target_is_directory=True)
            links = True
        except OSError:
            links = False
        cases = [
            ("inside the repo", REPO / "README.md", ONE_PATH, "2026-12-10", "inside the repository checkout"),
            ("repo via ..", REPO / "tests" / ".." / "README.md", ONE_PATH, "2026-12-10", "repository checkout"),
            ("repo via a symlink", repo_link / "README.md", ONE_PATH, "2026-12-10", "repository checkout"),
            ("inside the stage", self.stage / "x" / "One_OP-5.json", ONE_PATH, "2026-12-10", "staging folder"),
            ("stage via a symlink", self.inbox / "stage-link" / "x" / "One_OP-5.json", ONE_PATH, "2026-12-10",
             "staging folder"),
            ("stage via ..", self.inbox / ".." / "stage" / "x" / "One_OP-5.json", ONE_PATH, "2026-12-10",
             "staging folder"),
            ("inside a plan folder", self.save("One_OP-5.json", ONE, self.inbox / "FY2026" / "a"), ONE_PATH,
             "2026-12-10", "folder named in the plan"),
            ("path not in plan", good, "FY2026/z/One_OP-5.json", "2026-12-10", "not a plan path"),
            ("HTML saved as .json", self.save("One_OP-5 (3).json", b"<!DOCTYPE html><html>no</html>"),
             ONE_PATH, "2026-12-10", "looks like an HTML page"),
            ("empty file", self.save("One_OP-5 (4).json", b""), ONE_PATH, "2026-12-10", "empty"),
            ("name mismatch", self.save("One_OP-5 copy.json", ONE), ONE_PATH, "2026-12-10", "wrong file"),
            ("suffix without space", self.save("One_OP-5(1).json", ONE), ONE_PATH, "2026-12-10", "wrong file"),
            ("wrong extension", self.save("One_OP-5 (1).xml", ONE), ONE_PATH, "2026-12-10", "wrong file"),
            ("no prior tool failure (D2)", self.save("Two.xml", TWO), TWO_PATH, "2026-12-10",
             "no recorded tool failure"),
            ("date after ET ingest date", good, ONE_PATH, "2026-12-11", "after today's Eastern date"),
            ("date not ISO", good, ONE_PATH, "12/10/2026", "YYYY-MM-DD"),
            # The OS error text differs (Linux "No such file", Windows "cannot find the file"); the name is in both.
            ("missing file", self.inbox / "One_OP-5 (9).json", ONE_PATH, "2026-12-10", "One_OP-5 (9).json"),
        ]
        for label, file, path, downloaded_on, message in cases:
            if "symlink" in label and not links:
                continue
            with self.subTest(label):
                code, _, err = self.manual(file, path, downloaded_on)
                self.assertEqual(code, cap.EXIT_FAILED, err)
                self.assertIn(message, err)
                self.assertEqual(self.staged(), [])
                self.assertEqual(list((self.stage / "tmp").iterdir()) if (self.stage / "tmp").exists() else [], [])
                self.assertEqual(self.ledger.read_bytes(), ledger_bytes)
        with self.subTest("size cap"), mock.patch.object(cap, "MAX_BYTES", len(ONE) - 1):
            code, _, err = self.manual(good)
            self.assertEqual(code, cap.EXIT_FAILED)
            self.assertIn("exceeds the size cap", err)
            self.assertEqual(self.staged(), [])
            self.assertEqual(self.ledger.read_bytes(), ledger_bytes)
        with self.subTest("blank operator"):
            code, _, err = self.run_cli("capture-manual", "--stage", str(self.stage), "--path", ONE_PATH,
                                        "--file", str(good), "--acquired-by", " ", "--downloaded-on", "2026-12-10")
            self.assertEqual(code, cap.EXIT_FAILED)
            self.assertIn("--acquired-by", err)
        with self.subTest("no ledger yet"):
            self.ledger.unlink()
            code, _, err = self.manual(good)
            self.assertEqual(code, cap.EXIT_FAILED)
            self.assertIn("recorded tool failure first", err)
            self.assertFalse(self.ledger.exists())

    # --- 8: same bytes on two dates; the approved date cannot move --------

    def test_same_hash_on_two_dates_needs_a_pick_and_a_later_repeat_never_moves_the_date(self):
        self.write_v1_ledger_with_failures()
        self.assertEqual(self.manual(self.save("One_OP-5.json", ONE), ONE_PATH, "2026-12-10")[0], 0)
        self.assertEqual(self.manual(self.save("Two.xml", TWO), TWO_PATH, "2026-12-10")[0], 0)
        self.clock = "2026-12-12T15:00:00Z"
        self.assertEqual(self.manual(self.save("One_OP-5 (1).json", ONE), ONE_PATH, "2026-12-12")[0], 0)
        first, second = self.obs_for(ONE_PATH)
        code, out, _ = self.propose()
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"LEFT OUT {ONE_PATH}: choose acquisition; same digest acquired "
                      f"seq {first['seq']} operator-browser on 2026-12-10", out)
        self.assertIn("operator-browser on 2026-12-12", out)
        draft = json.loads((self.root / "draft.json").read_text(encoding="utf-8"))
        self.assertEqual(draft["schema_version"], 2)
        self.assertEqual([r["path"] for r in draft["approved"]], [TWO_PATH])
        # Peter picks the first acquisition.
        draft["approved"].insert(0, {"path": ONE_PATH, "sha256": ONE_SHA, "size_bytes": len(ONE),
                                     "method": "operator-browser",
                                     "acquisition_sha256": first["acquisition_sha256"]})
        draft["basis"] = "fixture: Peter picked the 2026-12-10 acquisition"
        self.approve_doc(draft)
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(self.verify("first")[0], 0)
        receipt = json.loads((self.root / "first.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["paths"], {ONE_PATH: ONE_SHA, TWO_PATH: TWO_SHA})
        self.assertEqual(receipt["approval_sha256"], cap.sha256_file(self.approval))
        # A later identical download adds a record but never changes the pinned one.
        self.clock = "2026-12-14T15:00:00Z"
        self.assertEqual(self.manual(self.save("One_OP-5 (2).json", ONE), ONE_PATH, "2026-12-13")[0], 0)
        pinned = [o for o in self.obs_for(ONE_PATH) if o["acquisition_sha256"] == first["acquisition_sha256"]]
        self.assertEqual([(o["seq"], o["attested"]["downloaded_on_et"]) for o in pinned],
                         [(first["seq"], "2026-12-10")])
        self.assertNotEqual(self.obs_for(ONE_PATH)[-1]["acquisition_sha256"], first["acquisition_sha256"])
        self.assertEqual(self.obs_for(ONE_PATH)[-1]["attested"]["date_basis"], "operator-attested-later")
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(self.verify("again")[0], 0)
        again = json.loads((self.root / "again.json").read_text(encoding="utf-8"))
        self.assertEqual((again["approval_sha256"], again["paths"]), (receipt["approval_sha256"], receipt["paths"]))

    # --- 9: approval pins are checked before any AWS role opens -----------

    def test_bad_pins_and_v1_rows_for_manual_bytes_stop_before_any_role(self):
        self.write_v1_ledger_with_failures()
        self.assertEqual(self.manual(self.save("One_OP-5.json", ONE), ONE_PATH)[0], 0)
        self.assertEqual(self.manual(self.save("Two.xml", TWO), TWO_PATH)[0], 0)
        self.assertEqual(self.propose()[0], 0)
        good = self.approve_draft()
        self.assertEqual([sorted(r) for r in good["approved"]], [sorted(cap.APPROVAL_V2_ROW)] * 2)
        two_pin = good["approved"][1]["acquisition_sha256"]

        def refused(mutate, message):
            doc = copy.deepcopy(good)
            mutate(doc)
            self.approve_doc(doc, "bad-approval.json")
            for step in (self.upload, lambda: self.verify("bad-receipt")):
                code, _, err = step()
                self.assertEqual(code, cap.EXIT_FAILED, err)
                self.assertIn(message, err)
            self.assertFalse((self.root / "bad-receipt.json").exists())

        cases = [
            ("pin missing", lambda d: d["approved"][0].pop("acquisition_sha256"), "malformed approval row"),
            ("pin unknown", lambda d: d["approved"][0].update(acquisition_sha256="0" * 64),
             "pin matches no acquisition"),
            ("pin of another path", lambda d: d["approved"][0].update(acquisition_sha256=two_pin),
             "different path, digest, size or method"),
            ("digest differs from pin", lambda d: d["approved"][0].update(sha256=REVISED_SHA),
             "pin points to a different"),
            ("size differs from pin", lambda d: d["approved"][0].update(size_bytes=len(ONE) + 1),
             "pin points to a different"),
            ("method differs from pin", lambda d: d["approved"][0].update(method="tool-http"),
             "pin points to a different"),
            ("unknown method", lambda d: d["approved"][0].update(method="scripted-browser"),
             "malformed approval row"),
            ("v1 approval for manual bytes", lambda d: (d.update(schema_version=1), [
                (r.pop("method"), r.pop("acquisition_sha256")) for r in d["approved"]]),
             "a v1 approval cannot approve an operator download"),
        ]
        for label, mutate, message in cases:
            with self.subTest(label):
                refused(mutate, message)
        self.assertEqual((self.roles_opened, self.bucket.puts), ([], 0))
        # A ledger edited after the fact no longer matches its pins.
        ledger = self.read_ledger()
        ledger["observations"][0]["attested"]["acquired_by"] = "Someone Else"
        self.ledger.write_text(json.dumps(ledger), encoding="utf-8")
        self.approve_doc(good)
        code, _, err = self.upload()
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("acquisition record does not match", err)
        self.assertEqual(self.roles_opened, [])

    # --- 10, 11, 12, 13: Eastern calendar dates ---------------------------

    def test_eastern_dates_at_utc_midnight_and_later_ingest(self):
        self.write_v1_ledger_with_failures()
        saved = self.save("One_OP-5.json", ONE)
        self.clock = LATE_EVENING  # 10:30 PM ET on Dec 10
        code, _, err = self.manual(saved, ONE_PATH, "2026-12-11")
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("after today's Eastern date 2026-12-10", err)
        self.assertEqual(self.manual(saved, ONE_PATH, "2026-12-10")[0], 0)
        self.assertEqual(self.obs_for(ONE_PATH)[0]["attested"]["date_basis"], "operator-attested-same-day")
        self.clock = "2026-12-12T14:00:00Z"
        self.assertEqual(self.manual(self.save("Two.xml", TWO), TWO_PATH, "2026-12-10")[0], 0)
        self.assertEqual(self.obs_for(TWO_PATH)[0]["attested"]["date_basis"], "operator-attested-later")

    def test_eastern_date_across_the_dst_change(self):
        cases = [("2026-11-01T03:59:59Z", "2026-10-31"), ("2026-11-01T04:00:00Z", "2026-11-01"),
                 ("2026-11-02T04:59:59Z", "2026-11-01"), ("2026-11-02T05:00:00Z", "2026-11-02"),
                 ("2026-03-08T04:59:59Z", "2026-03-07"), ("2026-03-08T05:00:00Z", "2026-03-08")]
        for stamp, expected in cases:
            with self.subTest(stamp):
                self.assertEqual(cap.eastern_date(stamp), expected)
        with self.assertRaisesRegex(ValueError, "invalid UTC time"):
            cap.eastern_date("2026-11-01 04:00:00")

    def test_time_zone_must_load(self):
        self.write_v1_ledger_with_failures()
        with mock.patch.object(cap, "ZoneInfo", side_effect=cap.ZoneInfoNotFoundError("gone")):
            code, _, err = self.manual(self.save("One_OP-5.json", ONE))
        self.assertEqual(code, cap.EXIT_FAILED)
        self.assertIn("America/New_York", err)
        self.assertEqual(self.staged(), [])

    # --- 15, 16: mixed plan and v1 compatibility --------------------------

    def test_mixed_tool_and_manual_plan_is_one_pinned_approval_and_one_receipt(self):
        def fetch(url, sink):
            if url == ONE_URL:
                sink(ONE)
                return 200, url, {"Content-Length": str(len(ONE))}
            return 403, url, {}

        ledger = cap.load_ledger(self.ledger, "fixture-manual", self.plan_sha())
        failed, _ = cap.capture(self.plan_doc["entries"], self.stage, ledger, fetch=fetch,
                                now=lambda: "2026-12-09T03:44:00Z", report=lambda line: None)
        self.assertEqual(failed, 1)
        cap.write_ledger(self.ledger, ledger)
        # Tool captures only so far: the draft is still v2 and pins the tool row (c11032).
        code, _, _ = self.propose("tool-draft.json")
        self.assertEqual(code, cap.EXIT_REVIEW)
        tool_draft = json.loads((self.root / "tool-draft.json").read_text(encoding="utf-8"))
        self.assertEqual(tool_draft["schema_version"], 2)
        self.assertEqual([(r["path"], r["method"]) for r in tool_draft["approved"]], [(ONE_PATH, "tool-http")])
        tool_obs = self.obs_for(ONE_PATH)[0]
        self.assertEqual((tool_obs["method"], tool_obs["acquisition"]["retrieved_on_et"],
                          tool_obs["acquisition"]["http_status"]), ("tool-http", "2026-12-08", 200))

        self.assertEqual(self.manual(self.save("Two.xml", TWO), TWO_PATH, "2026-12-10")[0], 0)
        code, out, _ = self.propose()
        self.assertEqual(code, 0, out)
        draft = self.approve_draft()
        self.assertEqual(draft["schema_version"], 2)
        self.assertEqual([(r["path"], r["method"]) for r in draft["approved"]],
                         [(ONE_PATH, "tool-http"), (TWO_PATH, "operator-browser")])
        self.assertTrue(all(cap.SHA256.fullmatch(r["acquisition_sha256"]) for r in draft["approved"]))
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(self.bucket.puts, 2)
        code, out, _ = self.verify("mixed")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS 2/2 approved paths verified; 2 distinct", out)
        receipt = json.loads((self.root / "mixed.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["paths"], {ONE_PATH: ONE_SHA, TWO_PATH: TWO_SHA})
        self.assertEqual(set(receipt), {"schema_version", "approval_sha256", "paths", "objects"})

    def tool_capture(self, stamp, body=ONE):
        """Run the tool's own capture for One only, with a fake publisher and clock."""
        def fetch(url, sink):
            sink(body)
            return 200, url, {"Content-Length": str(len(body))}

        ledger = cap.load_ledger(self.ledger, "fixture-manual", self.plan_sha())
        cap.capture(self.plan_doc["entries"][:1], self.stage, ledger, fetch=fetch,
                    now=lambda: stamp, report=lambda line: None)
        cap.write_ledger(self.ledger, ledger)

    def test_tool_only_ledger_drafts_pinned_v2_and_same_bytes_on_two_dates_need_a_pick(self):
        # One tool observation gives one pinned v2 row.
        self.tool_capture("2026-12-09T15:00:00Z")
        code, out, _ = self.propose("one.json")
        self.assertEqual(code, cap.EXIT_REVIEW, out)  # Two was never captured
        [obs] = self.obs_for(ONE_PATH)
        draft = json.loads((self.root / "one.json").read_text(encoding="utf-8"))
        self.assertEqual(draft["schema_version"], 2)
        self.assertEqual(draft["approved"], [{"path": ONE_PATH, "sha256": ONE_SHA, "size_bytes": len(ONE),
                                              "method": "tool-http",
                                              "acquisition_sha256": obs["acquisition_sha256"]}])
        # The same bytes again on a later Eastern date: the row is left out until one is picked.
        self.tool_capture("2026-12-11T15:00:00Z")
        first, second = self.obs_for(ONE_PATH)
        self.assertEqual((first["result"], second["result"]), ("new", "repeat"))
        self.assertEqual((first["acquisition"]["retrieved_on_et"], second["acquisition"]["retrieved_on_et"]),
                         ("2026-12-09", "2026-12-11"))
        code, out, _ = self.propose("two.json")
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"LEFT OUT {ONE_PATH}: choose acquisition; same digest acquired "
                      f"seq {first['seq']} tool-http on 2026-12-09", out)
        self.assertIn(f"seq {second['seq']} tool-http on 2026-12-11", out)
        self.assertEqual(json.loads((self.root / "two.json").read_text(encoding="utf-8"))["approved"], [])
        # Peter picks the first capture; the pin stays bound through upload, verify and the receipt.
        draft["basis"] = "fixture: Peter picked the 2026-12-09 capture"
        self.approve_doc(draft)
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(self.verify("picked")[0], 0)
        receipt = json.loads((self.root / "picked.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["approval_sha256"], cap.sha256_file(self.approval))
        self.assertEqual(receipt["paths"], {ONE_PATH: ONE_SHA})
        rows = cap.read_approval(self.approval, "fixture-manual", self.plan_sha(), self.plan_doc["entries"])[1]
        self.assertEqual(rows[ONE_PATH]["acquisition_sha256"], first["acquisition_sha256"])
        # A third capture never moves the picked date, and the approval still verifies the same way.
        self.tool_capture("2026-12-12T15:00:00Z")
        self.assertEqual([o["acquisition_sha256"] for o in self.obs_for(ONE_PATH)][0], first["acquisition_sha256"])
        self.assertEqual(self.verify("picked-again")[0], 0)
        again = json.loads((self.root / "picked-again.json").read_text(encoding="utf-8"))
        self.assertEqual((again["approval_sha256"], again["paths"]), (receipt["approval_sha256"], receipt["paths"]))
        # Picking the second capture's pin instead is a different approval, bound to that date.
        other = copy.deepcopy(draft)
        other["approved"][0]["acquisition_sha256"] = second["acquisition_sha256"]
        self.approve_doc(other, "other-approval.json")
        code, out, err = self.verify("other")
        self.assertEqual(code, 0, out + err)
        self.assertNotEqual(cap.sha256_file(self.approval), receipt["approval_sha256"])

    def test_v1_ledger_tool_observations_still_approve_with_v1_and_can_be_pinned(self):
        """A DBDP-149 v1 ledger with tool observations is read unchanged."""
        legacy = {"seq": 1, "path": ONE_PATH, "sha256": ONE_SHA, "size_bytes": len(ONE),
                  "plan": {"url": ONE_URL, "url_basis": "advertised"}, "result": "new",
                  "observed": {"method": "GET", "requested_url": ONE_URL, "final_url": ONE_URL,
                               "http_status": 200, "retrieved_at_utc": "2026-12-09T15:00:00Z",
                               "response_headers": {}}}
        self.ledger.write_text(json.dumps({
            "schema_version": 1, "plan_id": "fixture-manual", "plan_entries_sha256": self.plan_sha(),
            "observations": [legacy], "failures": []}), encoding="utf-8")
        self.save("x", ONE, self.stage / "objects").rename(self.stage / "objects" / ONE_SHA)
        base = {"schema_version": 1, "plan_id": "fixture-manual", "plan_entries_sha256": self.plan_sha(),
                "basis": "fixture approval",
                "approved": [{"path": ONE_PATH, "sha256": ONE_SHA, "size_bytes": len(ONE)}]}
        self.approve_doc(base)
        self.assertEqual(self.upload()[0], 0)
        self.assertEqual(self.read_ledger()["observations"], [legacy])  # upload never rewrites the ledger
        pin = cap.acquisition_record(legacy)[1]
        v2 = copy.deepcopy(base)
        v2["schema_version"] = 2
        v2["approved"][0].update(method="tool-http", acquisition_sha256=pin)
        self.approve_doc(v2, "v2-approval.json")
        self.assertEqual(self.verify("v2")[0], 0)


@unittest.skipUnless(os.name == "nt", "needs Windows: reads a real NTFS Zone.Identifier stream")
class NativeMarkOfWeb(ManualHelpers):
    """D5 on Windows: disposable files with a real Zone.Identifier stream, read by
    the tool's own reader (no substitute). Writes only inside a temporary folder:
    no download, no browser, no AWS and no user files."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(cap, "read_mark_of_web", NATIVE_READ_MARK_OF_WEB)
        patch.start()
        self.addCleanup(patch.stop)

    def saved_with_stream(self, name, data, zone_text, encoding="utf-8"):
        path = self.save(name, data)
        if zone_text is not None:
            try:
                with open(f"{path}:Zone.Identifier", "w", encoding=encoding, newline="") as stream:
                    stream.write(zone_text)
            except OSError as err:
                self.skipTest(f"temporary folder is not NTFS: {err}")
        return path

    def test_native_reader_matches_holds_and_reports_absent(self):
        self.write_v1_ledger_with_failures()
        matching = self.saved_with_stream("One_OP-5.json", ONE, zone_identifier(ONE_URL))
        self.assertIsNotNone(NATIVE_READ_MARK_OF_WEB(matching))
        code, out, err = self.manual(matching)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.obs_for(ONE_PATH)[-1]["attested"]["mark_of_web"], "matches")

        # Edge writes the stream as UTF-16 on some builds; the reader takes either.
        utf16 = self.saved_with_stream("One_OP-5 (1).json", ONE, "\ufeff" + zone_identifier(ONE_URL), "utf-16-le")
        self.assertEqual(self.manual(utf16)[0], 0)
        self.assertEqual(self.obs_for(ONE_PATH)[-1]["attested"]["mark_of_web"], "matches")

        mismatching = self.saved_with_stream(
            "One_OP-5 (2).json", ONE, zone_identifier("https://comptroller.example/Docs/FY2026/a/Other.json"))
        code, out, _ = self.manual(mismatching)
        self.assertEqual(code, cap.EXIT_REVIEW)
        self.assertIn(f"HELD mark-of-web differs {ONE_PATH}", out)
        self.assertEqual(len(self.read_ledger()["held"]), 1)

        # DBDP-178: the stream as Edge writes it, with a NUL after the HostUrl value.
        edge = self.saved_with_stream("One_OP-5 (4).json", ONE, edge_zone_identifier(ONE_URL))
        self.assertTrue(NATIVE_READ_MARK_OF_WEB(edge).endswith("\x00"))
        self.assertEqual(self.manual(edge)[0], 0)
        self.assertEqual(self.obs_for(ONE_PATH)[-1]["attested"]["mark_of_web"], "matches")

        no_stream = self.saved_with_stream("One_OP-5 (3).json", ONE, None)
        self.assertIsNone(NATIVE_READ_MARK_OF_WEB(no_stream))
        self.assertEqual(self.manual(no_stream)[0], 0)
        self.assertEqual(self.obs_for(ONE_PATH)[-1]["attested"]["mark_of_web"], "absent")
        self.assertNotIn("Other.json", self.ledger.read_text(encoding="utf-8"))
        # The saved files are only read: each still has its bytes and its stream.
        self.assertEqual(matching.read_bytes(), ONE)
        self.assertIsNotNone(NATIVE_READ_MARK_OF_WEB(matching))


if __name__ == "__main__":
    unittest.main()
