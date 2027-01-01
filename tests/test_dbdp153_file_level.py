"""DBDP-153: O&M file-level records typed by the exhibit their source names.

Peter's decision c11149: retype the 20 file-level records to the exhibit each
original source names, keep them out of OP-5 line views, keep record IDs and
raw labels unchanged, and require a 20-of-20 match against the original
sources plus Dot's 524-row companion check (c11145) before merge.

Source-free cases run everywhere. Published-artifact cases need pyarrow.
The original-source case runs only when ODBA_DBDP153_SOURCES names a folder
holding the originals (tools/dbdp153_source_check.py).
"""
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for p in (REPO, REPO / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import pandas as pd  # noqa: E402

import etl_budget as etl  # noqa: E402
import op5_o1  # noqa: E402
from dbdp153_source_check import PINNED  # noqa: E402

try:
    import pyarrow  # noqa: F401
    HAVE_PARQUET = True
except ImportError:  # pragma: no cover
    HAVE_PARQUET = False

OUTPUT = REPO / "output"
PARQUET = OUTPUT / "fact_budget_line_items.parquet"
COMPANION = OUTPUT / op5_o1.FILENAME
LONG = OUTPUT / "consumption" / "fact_budget_long.csv"
HIER = OUTPUT / "consumption" / "dim_program_hierarchy.csv"
WORKBOOK = OUTPUT / "ODBA_FY2027_Budget_Report.xlsx"
SOURCES = os.environ.get("ODBA_DBDP153_SOURCES")


def write_source(folder, fname, output):
    path = Path(folder) / "01_Operation_and_Maintenance" / "Vol2" / fname
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"Metadata": {"ServiceAgencyName": "Department of War",
                        "BudgetCycle": "PB", "SubmissionDate": "April 2026",
                        "AppropriationNumber": "0100D"},
           "GeneratedOutput": output}
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


class ParserTests(unittest.TestCase):
    """Synthetic sources; standard library plus pandas."""

    def parse(self, fname, output):
        with tempfile.TemporaryDirectory() as tmp:
            recs = etl.parse_json_metadata(write_source(tmp, fname, output))
        self.assertEqual(len(recs), 1)
        return recs[0]

    def test_type_is_the_exhibit_the_source_names(self):
        rec = self.parse("ENV-30.json", {"Name": "ENV-30 ", "Type": "Exhibit",
                                         "Description": "Environmental Restoration Program",
                                         "Code": "ENV30", "Children": []})
        self.assertEqual(rec["exhibit_type"], "ENV-30")
        self.assertEqual(rec["appropriation_type"], "O&M")
        # raw Name kept byte for byte in the label and the content key
        self.assertEqual(rec["line_item_title"], "ENV-30 ")
        self.assertEqual(rec["record_id"], etl.make_id("ENV-30.json", "ENV-30 ", 0))

    def test_service_support_names_itself_sof(self):
        rec = self.parse("Service_Support.json",
                         {"Name": "SOF", "Type": "Exhibit", "Description": "SOF",
                          "Code": "OP34Cover", "Children": []})
        self.assertEqual(rec["exhibit_type"], "SOF")
        self.assertEqual(rec["line_item_title"], "SOF")

    def test_no_exhibit_name_is_unknown_and_fails_the_enum(self):
        for output in ({"Name": "OP-34", "Type": "Grid"},
                       {"Name": "  ", "Type": "Exhibit"},
                       {"Description": "only a description", "Type": "Exhibit"},
                       {}):
            with self.subTest(output=output):
                self.assertEqual(etl.om_file_level_exhibit(output), "Unknown")
        self.assertNotIn("Unknown", etl.VALID_EXHIBIT_TYPES)

    def test_globally_valid_name_is_rejected_in_the_om_branch(self):
        # Dot, PR #43 round 1, item 1: a name another parser owns (R-2,
        # OP-5, RF-1, DHP ...) must not pass through the O&M metadata path.
        for name in sorted(etl.VALID_EXHIBIT_TYPES - etl.OM_FILE_LEVEL_EXHIBITS):
            with self.subTest(name=name):
                self.assertEqual(etl.om_file_level_exhibit(
                    {"Name": name, "Type": "Exhibit"}), "Unknown")
        rec = self.parse("R-2.json", {"Name": "R-2", "Type": "Exhibit",
                                      "Description": "R-2", "Children": []})
        self.assertEqual(rec["exhibit_type"], "Unknown")
        self.assertNotIn(rec["exhibit_type"], etl.VALID_EXHIBIT_TYPES)
        # an unlisted exhibit name is rejected the same way
        self.assertEqual(etl.om_file_level_exhibit(
            {"Name": "PB-99", "Type": "Exhibit"}), "Unknown")

    def test_never_op5_and_other_appropriations_unchanged(self):
        self.assertNotIn("OP-5", etl.OM_FILE_LEVEL_EXHIBITS)
        self.assertEqual(etl.VALID_EXHIBIT_TYPES,
                         {"P-40", "R-2", "OP-5", "RF-1", "DHP", "DHP-J-Book",
                          "DHP-SMR"} | etl.OM_FILE_LEVEL_EXHIBITS)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "06_Defense_Working_Capital_Fund" / "X.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"GeneratedOutput": {
                "Name": "PB-15", "Type": "Exhibit"}}), encoding="utf-8")
            self.assertEqual(etl.parse_json_metadata(path)[0]["exhibit_type"], "RF-1")

    def test_pinned_set_is_ten_exhibits_twice(self):
        self.assertEqual(len(PINNED), 20)
        self.assertEqual(len({p[2] for p in PINNED}), 20)
        self.assertEqual(Counter(p[3] for p in PINNED),
                         {ex: 2 for ex in etl.OM_FILE_LEVEL_EXHIBITS})
        self.assertEqual(Counter(p[0] for p in PINNED), {2026: 10, 2027: 10})


class CheckTests(unittest.TestCase):
    """check_om_file_level() negative cases on a tiny frame."""

    def frame(self, **over):
        row = {c: None for c in etl.COLUMNS}
        row.update(record_id=etl.make_id("OP-34.json", "OP-34", 0),
                   source_file="OP-34.json", line_item_title="OP-34",
                   exhibit_type="OP-34", appropriation_type="O&M")
        row.update(over)
        return pd.DataFrame([row], columns=etl.COLUMNS)

    def test_clean_frame_passes(self):
        self.assertEqual(etl.check_om_file_level(self.frame(), []), [])

    def test_each_violation_is_reported(self):
        cases = (
            (self.frame(), [{"record_id": "x", "o1_match_status": "not_applicable"}],
             "still typed OP-5"),
            (self.frame(cost_fy2027=1.0), [], "carry an amount"),
            (self.frame(appropriation_type="DWCF"), [], "outside O&M"),
            (self.frame(record_id="ffffffffffffffffffff"), [], "raw-Name content key"),
        )
        for df, companion, msg in cases:
            with self.subTest(msg=msg):
                problems = etl.check_om_file_level(df, companion)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(msg, problems[0])


class SourceCheckSelectorTests(unittest.TestCase):
    """Dot, PR #43 round 1, item 2: --only fails closed."""

    def test_empty_or_unknown_selector_is_an_error(self):
        import dbdp153_source_check as sc
        with tempfile.TemporaryDirectory() as tmp:
            for only in ([], ["NOT-A-SOURCE.json"], ["OP-8.json", "OP-8.jsn"]):
                with self.subTest(only=only):
                    with self.assertRaises(SystemExit) as cm, \
                            redirect_stderr(io.StringIO()):
                        sc.main([tmp, "--only", *only])
                    self.assertEqual(cm.exception.code, 2)

    def test_known_selector_with_no_source_fails(self):
        import dbdp153_source_check as sc
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            self.assertEqual(sc.main([tmp, "--only", "OP-8.json"]), 1)


@unittest.skipUnless(HAVE_PARQUET, "pyarrow not installed (requirements.txt)")
class PublishedArtifactTests(unittest.TestCase):
    """Dot's c11145 acceptance on the committed outputs."""

    @classmethod
    def setUpClass(cls):
        cls.df = pd.read_parquet(PARQUET)
        with open(COMPANION, encoding="utf-8", newline="") as fh:
            cls.companion = list(csv.DictReader(fh))

    def test_twenty_records_retyped_ids_and_labels_unchanged(self):
        fl = self.df[self.df["exhibit_type"].isin(etl.OM_FILE_LEVEL_EXHIBITS)]
        got = {(int(r.budget_year), r.source_file, r.record_id, r.exhibit_type)
               for r in fl.itertuples(index=False)}
        self.assertEqual(got, set(PINNED))
        for r in fl.itertuples(index=False):
            self.assertEqual(r.record_id, etl.make_id(r.source_file, r.line_item_title, 0))
            self.assertEqual(r.line_item_title.strip(), r.exhibit_type)
            self.assertEqual(r.appropriation_type, "O&M")
        self.assertEqual(etl.check_om_file_level(self.df, self.companion), [])
        self.assertTrue(set(self.df["exhibit_type"]) <= etl.VALID_EXHIBIT_TYPES)

    def test_companion_is_524_rows_517_matched_7_unspecified(self):
        # DBDP-173: plus the eight FY26 SOCOM lines, unspecified (no_rule)
        self.assertEqual(len(self.companion), 524 + 8)
        self.assertEqual(Counter(r["o1_match_status"] for r in self.companion),
                         {"matched": 517, "unspecified": 7 + 8})
        ids = {p[2] for p in PINNED}
        self.assertFalse(ids & {r["record_id"] for r in self.companion})
        op5 = set(self.df.loc[self.df["exhibit_type"] == "OP-5", "record_id"])
        self.assertEqual(op5, {r["record_id"] for r in self.companion})
        self.assertEqual(Counter((r["budget_year"], r["o1_match_status"])
                                 for r in self.companion),
                         {("2026", "matched"): 263, ("2026", "unspecified"): 1 + 8,
                          ("2027", "matched"): 254, ("2027", "unspecified"): 6})

    def test_wide_parquet_and_companion_are_one_version(self):
        # A mixed-version pair must fail the exact-set check (Dot c11145).
        op5_o1.require_statuses(self.df, op5_o1.read_statuses(COMPANION))
        old_op5 = self.df.copy()
        ids = {p[2] for p in PINNED}
        old_op5.loc[old_op5["record_id"].isin(ids), "exhibit_type"] = "OP-5"
        with self.assertRaises(op5_o1.CrosswalkError):
            op5_o1.require_statuses(old_op5, op5_o1.read_statuses(COMPANION))

    def test_no_funding_rows_for_the_twenty(self):
        ids = {p[2] for p in PINNED}
        for path in (LONG, HIER):
            with open(path, encoding="utf-8", newline="") as fh:
                self.assertFalse(ids & {r["record_id"] for r in csv.DictReader(fh)},
                                 path.name)


@unittest.skipUnless(SOURCES, "set ODBA_DBDP153_SOURCES to the originals' folder")
class OriginalSourceTests(unittest.TestCase):
    """20 of 20 against the original sources (Peter c11149)."""

    def test_twenty_of_twenty(self):
        import dbdp153_source_check
        self.assertEqual(dbdp153_source_check.main([SOURCES]), 0)


if __name__ == "__main__":
    unittest.main()
