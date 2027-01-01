"""DBDP-173: the five recovered FY26 links are registered by year + path.

Phase 2 of Peter's DBDP-154 decision (c11151). Each addition must be the
exact row Peter approved (approvals/fy2026-recovered-links.json, PR #53),
keep its own FY26 lineage, URL, hash and operator-attested date, and leave
the 188 phase-1 decisions, the 175-file gate and the FY27 SOCOM lineage as
they were. The FY26 SOCOM OP-5 shares its basename with the FY27 file, so it
is registered under the lineage name FY2026_SOCOM_OP-5.json and its records
must carry that name (record_id, source_file, the collision discriminator).

Uses only tracked files and synthetic fixtures; the real source bytes are
not in the repo. Run: python -m unittest tests.test_dbdp173_registration
"""
import contextlib
import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
for p in (REPO, REPO / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import dbdp154_rekey_manifest as rekey  # noqa: E402
import etl_budget as etl  # noqa: E402

MANIFEST = REPO / "data" / "source_manifest.json"
INVENTORY = REPO / "data" / "source_archive" / "inventory.json"
O_M = "FY2026/01_Operation_and_Maintenance/O_M_VOL_1_PART_1/"
FY26_SOCOM_KEY = "2026:" + O_M + "SOCOM_OP-5.json"
FY27_SOCOM_KEY = "2027:01_Operation_and_Maintenance/Vol1_Part1/SOCOM_OP-5.json"
FY26_SOCOM_NAME = "FY2026_SOCOM_OP-5.json"

# Approved exact bytes (DBDP-173 c11236/c11237), copied here on purpose so a
# change to the approval or the registry shows up as a failing test.
APPROVED = {
    "2026:" + O_M + "O-1_Summary_(Part_1).json":
        ("af29f675ef7d48836d3ba83c4b26c29b505bb4a7bb79670412db2c841cb76a4f", "overlap-skipped"),
    "2026:" + O_M + "OP-32A_Summary_(Part_1).json":
        ("546e430b817a286314031c7dea3041163cb6a1f67125264bcfdec1d59f7498ec", "overlap-skipped"),
    "2026:" + O_M + "Overview_(Part_1).json":
        ("32f85f5ab2d09059940867298610b79abf8017f27fd4d7c02f2e4f85af168125", "overlap-skipped"),
    FY26_SOCOM_KEY:
        ("b764d43f252c4bfd2c5bc8aa48742c497f0241cfaaa557e8c76a6eea58723a56", "parsed"),
    "2026:FY2026/02_Procurement/PROC_DTRA_PB_2026.xml":
        ("d77f1e298b8968720283970e7c25da5c7a465c92e7d5db8dbf46ca2aaf8b748a", "overlap-skipped"),
}
URL_ROOT = ("https://comptroller.war.gov/Portals/45/Documents/defbudget/FY2026/"
            "budget_justification/pdfs/")


def op5_json(rows, agency="United States Special Operations Command"):
    """A minimal OP-5 grid file: one OP53a grid, one data row per (code, $K)."""
    def cell(code, value):
        return {"ColumnCode": code, "Value": value}
    return json.dumps({
        "Metadata": {"ServiceAgencyName": agency, "AppropriationNumber": "0100D",
                     "BudgetCycle": "PB", "SubmissionDate": "June 2025"},
        "GeneratedOutput": {"Name": "OP-5", "Children": [{
            "Type": "Grid", "Code": "OP53a",
            "Rows": [{"Type": "data", "Code": code,
                      "Cells": [cell("RowText", f"Line {code}"), cell("Py", py),
                                cell("Cy", py + 1), cell("By1", py + 2)]}
                     for code, py in rows]}]},
    }).encode("utf-8")


class CommittedRegistration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads(MANIFEST.read_bytes())
        cls.expected = rekey.expected_registrations()
        cls.base, cls.added = rekey.split_registered(cls.doc, cls.expected)

    def test_exactly_the_five_approved_rows_are_registered(self):
        self.assertEqual(rekey.check(registrations=rekey.REGISTRATIONS), [])
        self.assertEqual(set(self.added), set(APPROVED))
        self.assertEqual(len(self.doc), 188 + 5)
        for key, (sha, status) in APPROVED.items():
            with self.subTest(key):
                e = self.added[key]
                self.assertEqual(e["sha256"], sha)
                self.assertEqual(e["ingest_status"], status)
                self.assertEqual(e["budget_year"], 2026)
                self.assertEqual(e["acquisition_date"], "2026-12-30")
                self.assertEqual(e["source_url"], URL_ROOT + e["path"].split("/", 1)[1])
                self.assertIn("operator-attested", e["provenance_note"])

    def test_fy26_socom_has_its_own_lineage_and_fy27_keeps_its_own(self):
        m = etl.build_source_manifest(self.doc)
        fy26, fy27 = m.by_key(FY26_SOCOM_KEY), m.by_key(FY27_SOCOM_KEY)
        self.assertEqual(fy26["source_file"], FY26_SOCOM_NAME)
        self.assertIs(m.by_source_file(FY26_SOCOM_NAME), fy26)
        self.assertIs(m.by_source_file("SOCOM_OP-5.json"), fy27)
        self.assertIs(etl.source_entry(m, "SOCOM_OP-5.json"), fy27)
        # the bare basename now names two files, so a legacy lookup refuses it
        with self.assertRaises(etl.AmbiguousSourceReference):
            m.get("SOCOM_OP-5.json")
        # the FY27 entry is byte for byte the phase-1 entry
        self.assertEqual(fy27, self.base[FY27_SOCOM_KEY])

    def test_phase_one_decisions_and_the_175_gate_are_unchanged(self):
        inv = json.loads(INVENTORY.read_bytes())
        legacy = rekey.legacy_projection(self.base)
        self.assertEqual(hashlib.sha256(rekey.dump(legacy)).hexdigest(),
                         inv["source_manifest_sha256"])
        gate = {f["path"] for f in inv["files"]}
        self.assertFalse({e["path"] for e in self.added.values()} & gate)

    def test_only_the_socom_file_emits_records(self):
        parsed = [k for k, e in self.added.items() if e["ingest_status"] == "parsed"]
        self.assertEqual(parsed, [FY26_SOCOM_KEY])


class RegistrationChecker(unittest.TestCase):
    """check(registrations=...) refuses anything but the approved rows."""

    def run_check(self, mutate):
        doc = json.loads(MANIFEST.read_bytes())
        mutate(doc)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source_manifest.json"
            path.write_bytes(rekey.dump(doc))
            return rekey.check(path, registrations=rekey.REGISTRATIONS)

    def test_tampered_additions_are_refused(self):
        cases = {
            "sha256": lambda d: d[FY26_SOCOM_KEY].update(sha256="0" * 64),
            "acquisition_date": lambda d: d[FY26_SOCOM_KEY].update(acquisition_date="2026-07-15"),
            "source_url": lambda d: d[FY26_SOCOM_KEY].update(source_url=URL_ROOT + "x.json"),
            "source_file": lambda d: d[FY26_SOCOM_KEY].update(source_file="SOCOM_OP-5.json"),
            "ingest_status": lambda d: d[FY26_SOCOM_KEY].update(ingest_status="control-only"),
            "approved but not registered": lambda d: d.pop(FY26_SOCOM_KEY),
            "fields": lambda d: d[FY26_SOCOM_KEY].update(original_filename="x"),
        }
        for want, mutate in cases.items():
            with self.subTest(want):
                problems = self.run_check(mutate)
                self.assertTrue(any(want in p for p in problems), problems)

    def test_an_unapproved_addition_is_refused(self):
        def add(doc):
            e = copy.deepcopy(doc[FY26_SOCOM_KEY])
            e.update(path=O_M + "NEW_OP-5.json", source_file="NEW_OP-5.json")
            doc["2026:" + O_M + "NEW_OP-5.json"] = e
        problems = self.run_check(add)
        self.assertTrue(any("is not the reviewed registry" in p for p in problems), problems)

    def test_a_changed_phase_one_entry_is_refused(self):
        problems = self.run_check(
            lambda d: d[FY27_SOCOM_KEY].update(acquisition_date="2026-12-30"))
        self.assertTrue(any("is not the reviewed registry" in p for p in problems), problems)

    def test_a_repinned_approval_is_refused(self):
        regs = [dict(rekey.REGISTRATIONS[0], approval_sha256="1" * 64)]
        with self.assertRaisesRegex(ValueError, "is not the pinned"):
            rekey.expected_registrations(regs)


class LineageThroughTheETL(unittest.TestCase):
    """The FY26 and FY27 SOCOM files share a basename; their records do not
    share a lineage name, a record_id or a collision discriminator."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fy27 = self.root / FY27_SOCOM_KEY.split(":", 1)[1]
        self.fy26 = self.root / FY26_SOCOM_KEY.split(":", 1)[1]
        rows = [("1PL1", 100.0), ("1PL2", 200.0)]     # identical row codes
        for f in (self.fy27, self.fy26):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(op5_json(rows))
        doc = json.loads(MANIFEST.read_bytes())
        reg = {k: doc[k] for k in (FY27_SOCOM_KEY, FY26_SOCOM_KEY)}
        for key, f in ((FY27_SOCOM_KEY, self.fy27), (FY26_SOCOM_KEY, self.fy26)):
            reg[key] = dict(reg[key], sha256=hashlib.sha256(f.read_bytes()).hexdigest())
        self.manifest = etl.build_source_manifest(reg)

    def parse(self, f):
        with mock.patch.object(etl, "DATA_DIR", self.root), \
                contextlib.redirect_stdout(io.StringIO()):
            entry = etl.verify_file_integrity(f, self.manifest)
            recs = etl.parse_json_exhibit(f, source_file=entry["source_file"])
        return entry, recs

    def test_records_carry_the_registered_lineage_name(self):
        e27, r27 = self.parse(self.fy27)
        e26, r26 = self.parse(self.fy26)
        self.assertEqual({r["source_file"] for r in r27}, {"SOCOM_OP-5.json"})
        self.assertEqual({r["source_file"] for r in r26}, {FY26_SOCOM_NAME})
        self.assertEqual(etl.check_record_lineage(r27, e27, self.fy27), [])
        self.assertEqual(etl.check_record_lineage(r26, e26, self.fy26), [])
        ids27, ids26 = {r["record_id"] for r in r27}, {r["record_id"] for r in r26}
        self.assertEqual((len(ids27), len(ids26)), (2, 2))
        self.assertFalse(ids27 & ids26)
        self.assertFalse({r["_disc_key"] for r in r27} & {r["_disc_key"] for r in r26})
        # what is read from the file still goes by the file: SOCOM, not FY2026
        self.assertEqual({r["service_agency_acronym"] for r in r26}, {"SOCOM"})

    def test_fy27_record_ids_do_not_move(self):
        """The lineage argument defaults to the on-disk name, so a file whose
        registered name is its basename gets exactly the IDs it had."""
        _, with_name = self.parse(self.fy27)
        without = etl.parse_json_exhibit(self.fy27)
        self.assertEqual([r["record_id"] for r in with_name],
                         [r["record_id"] for r in without])

    def test_parsing_under_the_basename_would_trip_the_lineage_stop(self):
        _, r26 = self.parse(self.fy26)
        bare = etl.parse_json_exhibit(self.fy26)     # the pre-DBDP-173 call
        problems = etl.check_record_lineage(bare, self.manifest.by_key(FY26_SOCOM_KEY),
                                            self.fy26)
        self.assertEqual(len(problems), 1)
        self.assertIn(FY26_SOCOM_NAME, problems[0])

    def test_discovery_routes_both_files(self):
        with mock.patch.object(etl, "DATA_DIR", self.root), \
                contextlib.redirect_stdout(io.StringIO()):
            _, _, json_files, _ = etl.collect_files(self.manifest)
        self.assertEqual([f.relative_to(self.root).as_posix() for f in json_files],
                         [FY27_SOCOM_KEY.split(":", 1)[1], FY26_SOCOM_KEY.split(":", 1)[1]])


if __name__ == "__main__":
    unittest.main()
