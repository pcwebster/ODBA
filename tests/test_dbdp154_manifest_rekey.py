"""DBDP-154 step 1: the source registry is keyed by submission year + path.

Peter c11151 approved re-keying all 188 manifest entries by submission year
plus path, proving the replay and the eight FY27 SOCOM record IDs unchanged,
before the five recovered FY26 links are registered (a second step). Dot's
acceptance notes c11137/c11142 add: carry forward all 188 decisions (the 13
outside the archive too), reject duplicate canonical keys, test the FY26/FY27
same-basename pair AND two paths with the same submission and basename, keep
OP-5 rule selection and amount controls separate, and fail explicitly on an
ambiguous legacy basename reference.

Run: python -m unittest tests.test_dbdp154_manifest_rekey
"""
import contextlib
import csv
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
for p in (REPO, REPO / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import pandas as pd  # noqa: E402

import dbdp154_rekey_manifest as rekey  # noqa: E402
import etl_budget as etl  # noqa: E402
import op5_o1  # noqa: E402

MANIFEST = REPO / "data" / "source_manifest.json"
INVENTORY = REPO / "data" / "source_archive" / "inventory.json"
OUTPUT = REPO / "output"
PARQUET = OUTPUT / "fact_budget_line_items.parquet"
COMPANION = OUTPUT / op5_o1.FILENAME
CONSUME = OUTPUT / "consumption"

try:
    import pyarrow  # noqa: F401
    HAVE_PARQUET = True
except ImportError:
    HAVE_PARQUET = False

FY27_SOCOM = "2027:01_Operation_and_Maintenance/Vol1_Part1/SOCOM_OP-5.json"
FY26_SOCOM_PATH = "FY2026/01_Operation_and_Maintenance/O_M_VOL_1_PART_1/SOCOM_OP-5.json"


def entry(year, path, name=None, sha="a" * 64, status="parsed"):
    return {
        "acquisition_date": "2026-07-15", "budget_year": year,
        "ingest_status": status, "lifecycle_stage": "Budget Request",
        "provenance_note": "test", "sha256": sha,
        "path": path, "source_file": name or path.rsplit("/", 1)[-1],
    }


def registry(*entries):
    return {etl.manifest_key(e["budget_year"], e["path"]): e for e in entries}


def legacy_collect_files(legacy, data_dir):
    """collect_files() as it was at main 36a8214: basename lookup."""
    xml_files, mhs_files, json_files, control_files, unregistered = [], [], [], [], []
    for root in etl.YEAR_ROOTS:
        base = data_dir / root if root else data_dir
        for folder in etl.XML_FOLDERS + [etl.MHS_FOLDER] + etl.JSON_FOLDERS:
            folder_path = base / folder
            if not folder_path.exists():
                continue
            for f in sorted(list(folder_path.rglob("*.xml"))
                            + list(folder_path.rglob("*.json")),
                            key=lambda path: etl.source_file_order_key(path, data_dir)):
                e = legacy.get(f.name)
                if e is None:
                    unregistered.append(f)
                    continue
                status = e["ingest_status"]
                if status == "control-only":
                    control_files.append(f)
                elif status == etl.RECORD_EMITTING_STATUS:
                    if folder == etl.MHS_FOLDER:
                        mhs_files.append(f)
                    elif f.suffix.lower() == ".xml":
                        xml_files.append(f)
                    else:
                        json_files.append(f)
    return xml_files, mhs_files, json_files, control_files, unregistered


class CommittedRekey(unittest.TestCase):
    """Every one of the 188 decisions carries forward byte for byte.

    DBDP-173 registered five approved FY26 links on top of the re-key; these
    step-1 checks run on the committed file minus those additions, which
    tests/test_dbdp173_registration.py checks against their approval."""

    @classmethod
    def setUpClass(cls):
        cls.raw = MANIFEST.read_bytes().replace(b"\r\n", b"\n")
        cls.full = json.loads(cls.raw)
        cls.doc, cls.added = rekey.split_registered(
            cls.full, rekey.expected_registrations())
        cls.inventory = json.loads(INVENTORY.read_bytes())
        cls.manifest = etl.build_source_manifest(cls.doc)

    def test_188_entries_keyed_by_year_and_path(self):
        self.assertEqual(len(self.doc), 188)
        self.assertEqual(len(self.manifest), 188)
        for key, e in self.doc.items():
            self.assertEqual(key, f"{e['budget_year']}:{e['path']}")
            self.assertIsNone(etl.manifest_path_problem(e["path"]), key)
            # step 1 invariant: the lineage name is still the on-disk name
            self.assertEqual(e["source_file"], e["path"].rsplit("/", 1)[-1], key)
        years = sorted(e["budget_year"] for e in self.doc.values())
        self.assertEqual((years.count(2026), years.count(2027)), (95, 93))

    def test_legacy_projection_is_the_reviewed_registry(self):
        legacy = rekey.legacy_projection(self.doc)
        self.assertEqual(len(legacy), 188)
        self.assertEqual(hashlib.sha256(rekey.dump(legacy)).hexdigest(),
                         self.inventory["source_manifest_sha256"])

    def test_check_tool_passes_and_is_canonical(self):
        self.assertEqual(rekey.check(registrations=rekey.REGISTRATIONS), [])
        self.assertEqual(rekey.dump(self.full), self.raw)
        self.assertEqual(len(self.added), 5)

    def test_step1_rule_alone_refuses_the_additions(self):
        """With no registrations the checker is still the strict step-1 rule
        (the one tools/seam_contract.py calls), so it rejects the five."""
        problems = rekey.check()
        self.assertTrue(any("is not the reviewed registry" in p for p in problems),
                        problems)

    def test_175_archived_inputs_have_the_inventory_paths(self):
        inv = {f["path"]: f["sha256"] for f in self.inventory["files"]}
        got = {e["path"]: e["sha256"] for e in self.doc.values()
               if e["ingest_status"] in ("parsed", "control-only")}
        self.assertEqual(len(inv), 175)
        self.assertEqual(got, inv)

    def test_13_outside_the_archive(self):
        inv = {f["path"] for f in self.inventory["files"]}
        outside = sorted(k for k, e in self.doc.items() if e["path"] not in inv)
        self.assertEqual(len(outside), 13)
        want = sorted([f"2027:{p}" for p in rekey.FY27_OUTSIDE_ARCHIVE.values()] + [
            "2026:FY2026/01_Operation_and_Maintenance/O_M_VOL_2/FY2026_Volume_2.json",
            "2026:FY2026/04_Family_Housing/PB_26_DW_FH_FHIF.xml",
            "2026:FY2026/05_BRAC/FY2026_BRAC_Overview.xml",
            "2026:FY2026/11_NATO_Security_Investment_Program/"
            "FY26_NATO_Security_Investment_Program.xml",
        ])
        self.assertEqual(outside, want)
        self.assertTrue(all(self.doc[k]["ingest_status"] != "parsed" for k in outside))

    def test_pb26_paths_match_their_download_notes(self):
        for key, e in self.doc.items():
            if e["budget_year"] == 2026:
                self.assertIn(f"local path {e['path']};", e["provenance_note"], key)

    def test_legacy_name_view_unchanged(self):
        legacy = rekey.legacy_projection(self.doc)
        self.assertEqual(list(self.manifest), sorted(legacy))
        for name, old in legacy.items():
            new = self.manifest[name]
            self.assertEqual({k: v for k, v in new.items()
                              if k not in rekey.ADDED_FIELDS}, old)
            self.assertIs(self.manifest.by_source_file(name), new)
            self.assertIs(self.manifest.by_path(new["path"]), new)

    def test_fy27_socom_resolves_to_its_own_entry(self):
        e = self.manifest.by_source_file("SOCOM_OP-5.json")
        self.assertIs(e, self.manifest.by_key(FY27_SOCOM))
        self.assertIsNone(self.manifest.by_path(FY26_SOCOM_PATH))
        # with the DBDP-173 additions the lineage name still means FY27
        full = etl.build_source_manifest(self.full)
        self.assertIs(full.by_source_file("SOCOM_OP-5.json"), full.by_key(FY27_SOCOM))
        self.assertEqual(full.by_path(FY26_SOCOM_PATH)["source_file"],
                         "FY2026_SOCOM_OP-5.json")


class DiscoveryParity(unittest.TestCase):
    """The ETL walk routes every registered file exactly as before."""

    def test_routing_and_order_identical_for_all_188(self):
        base, _ = rekey.split_registered(json.loads(MANIFEST.read_bytes()),
                                         rekey.expected_registrations())
        manifest = etl.build_source_manifest(base)
        legacy = rekey.legacy_projection(base)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for e in manifest.values():
                f = root / e["path"]
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"")
            want = legacy_collect_files(legacy, root)
            self.assertEqual(want[4], [])
            with mock.patch.object(etl, "DATA_DIR", root):
                got = etl.collect_files(manifest)
            rel = lambda files: [f.relative_to(root).as_posix() for f in files]  # noqa: E731
            self.assertEqual([rel(x) for x in got], [rel(x) for x in want[:4]])
            self.assertEqual(sum(len(x) for x in got), 172 + 3)

    def test_unregistered_path_still_fails(self):
        manifest = etl.build_source_manifest(registry(
            entry(2027, "01_Operation_and_Maintenance/Vol1_Part1/A_OP-5.json")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "01_Operation_and_Maintenance/Vol2/A_OP-5.json"
            f.parent.mkdir(parents=True)
            f.write_bytes(b"x")
            with mock.patch.object(etl, "DATA_DIR", root), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    self.assertRaises(SystemExit):
                etl.collect_files(manifest)
            self.assertIn("not registered", out.getvalue())


class LoaderContract(unittest.TestCase):
    def load_text(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source_manifest.json"
            path.write_text(text, encoding="utf-8")
            with mock.patch.object(etl, "MANIFEST_FILE", path), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                try:
                    return etl.load_source_manifest(), out.getvalue()
                except SystemExit:
                    return None, out.getvalue()

    def test_duplicate_canonical_key_rejected(self):
        e = entry(2027, "01_Operation_and_Maintenance/Vol1_Part1/A_OP-5.json")
        body = json.dumps(e)
        key = json.dumps(etl.manifest_key(2027, e["path"]))
        loaded, log = self.load_text("{%s: %s, %s: %s}" % (key, body, key, body))
        self.assertIsNone(loaded)
        self.assertIn("duplicate key", log)

    def test_key_must_be_year_plus_path(self):
        e = entry(2027, "01_Operation_and_Maintenance/Vol1_Part1/A_OP-5.json")
        for key in ("A_OP-5.json", "2026:" + e["path"],
                    "2027:01_Operation_and_Maintenance/Vol2/A_OP-5.json"):
            with self.subTest(key=key):
                loaded, log = self.load_text(json.dumps({key: e}))
                self.assertIsNone(loaded)
                self.assertIn("year+path key contract", log)

    def test_unsafe_paths_rejected(self):
        for path in ("../A_OP-5.json", "/abs/A_OP-5.json", "C:/A_OP-5.json",
                     "dir\\A_OP-5.json", "dir//A_OP-5.json", "./A_OP-5.json",
                     " dir/A_OP-5.json"):
            with self.subTest(path=path):
                with self.assertRaises(etl.ManifestError):
                    etl.build_source_manifest({f"2027:{path}": entry(2027, path)})

    def test_committed_registry_loads(self):
        loaded, _ = self.load_text(MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(len(loaded), 188 + 5)   # DBDP-173 added five


class SameBasenameCollisions(unittest.TestCase):
    """c11142: both collision cases, at the registry and in the ETL gate."""

    def test_fy26_fy27_pair_kept_apart(self):
        fy27 = entry(2027, FY27_SOCOM.split(":", 1)[1], sha="1" * 64)
        fy26 = entry(2026, FY26_SOCOM_PATH, name="FY2026_SOCOM_OP-5.json",
                     sha="2" * 64)
        m = etl.build_source_manifest(registry(fy27, fy26))
        self.assertIs(m.by_path(fy27["path"]), m.by_key(FY27_SOCOM))
        self.assertEqual(m.by_path(FY26_SOCOM_PATH)["budget_year"], 2026)
        self.assertIs(m.by_source_file("SOCOM_OP-5.json"), m.by_key(FY27_SOCOM))
        self.assertIs(m.by_source_file("FY2026_SOCOM_OP-5.json"),
                      m.by_path(FY26_SOCOM_PATH))
        self.assertIs(etl.source_entry(m, "SOCOM_OP-5.json"), m.by_key(FY27_SOCOM))
        # the bare name now names two files: a legacy reference fails loudly
        for probe in (lambda: m["SOCOM_OP-5.json"], lambda: m.get("SOCOM_OP-5.json"),
                      lambda: "SOCOM_OP-5.json" in m):
            with self.assertRaises(etl.AmbiguousSourceReference):
                probe()

    def test_fy26_fy27_pair_cannot_share_a_lineage_name(self):
        fy27 = entry(2027, FY27_SOCOM.split(":", 1)[1])
        fy26 = entry(2026, FY26_SOCOM_PATH)
        with self.assertRaisesRegex(etl.ManifestError, "registered twice"):
            etl.build_source_manifest(registry(fy27, fy26))

    def test_same_submission_two_paths_same_basename(self):
        a = entry(2027, "01_Operation_and_Maintenance/Vol1_Part1/X_OP-5.json")
        b = entry(2027, "01_Operation_and_Maintenance/Vol1_Part2/X_OP-5.json")
        with self.assertRaisesRegex(etl.ManifestError, "source_file 'X_OP-5.json' "
                                                       "registered twice"):
            etl.build_source_manifest(registry(a, b))
        b["source_file"] = "Vol1_Part2_X_OP-5.json"
        m = etl.build_source_manifest(registry(a, b))
        self.assertIsNot(m.by_path(a["path"]), m.by_path(b["path"]))
        with self.assertRaises(etl.AmbiguousSourceReference):
            m["X_OP-5.json"]
        self.assertIs(m["Vol1_Part2_X_OP-5.json"], m.by_path(b["path"]))

    def test_integrity_gate_uses_each_files_own_hash(self):
        """Before DBDP-154 the FY26 file would have been checked against the
        FY27 entry's hash (same basename). Now each file meets its own."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f27, f26 = root / FY27_SOCOM.split(":", 1)[1], root / FY26_SOCOM_PATH
            for f, body in ((f27, b"fy27 bytes"), (f26, b"fy26 bytes")):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(body)
            fy27 = entry(2027, FY27_SOCOM.split(":", 1)[1],
                         sha=hashlib.sha256(b"fy27 bytes").hexdigest())
            fy26 = entry(2026, FY26_SOCOM_PATH, name="FY2026_SOCOM_OP-5.json",
                         sha=hashlib.sha256(b"fy26 bytes").hexdigest())
            m = etl.build_source_manifest(registry(fy27, fy26))
            with mock.patch.object(etl, "DATA_DIR", root), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertIs(etl.verify_file_integrity(f27, m), m.by_path(fy27["path"]))
                self.assertIs(etl.verify_file_integrity(f26, m), m.by_path(FY26_SOCOM_PATH))
                _, _, json_files, _ = etl.collect_files(m)
                self.assertEqual([f.relative_to(root).as_posix() for f in json_files],
                                 [fy27["path"], FY26_SOCOM_PATH])
                f26.write_bytes(b"fy27 bytes")      # swap in the other year's bytes
                with self.assertRaises(SystemExit):
                    etl.verify_file_integrity(f26, m)

    def test_record_lineage_must_match_the_registered_name(self):
        fy26 = entry(2026, FY26_SOCOM_PATH, name="FY2026_SOCOM_OP-5.json")
        recs = [{"source_file": "SOCOM_OP-5.json", "record_id": "r1"}]
        problems = etl.check_record_lineage(recs, fy26, FY26_SOCOM_PATH)
        self.assertEqual(len(problems), 1)
        self.assertIn("'FY2026_SOCOM_OP-5.json'", problems[0])
        ok = [{"source_file": "FY2026_SOCOM_OP-5.json"}]
        self.assertEqual(etl.check_record_lineage(ok, fy26, FY26_SOCOM_PATH), [])


def o1_line(year, line, amount_k):
    title_cols = op5_o1.SIDECAR_TITLES[year]
    lane = op5_o1.LANES[year][0][1][0]
    return {"activity_raw": "01", "subactivity_raw": f"1P{line}",
            title_cols[0]: "Operating Forces", title_cols[1]: f"Line {line}",
            lane: str(amount_k), "source_locator": f"test!{line}"}


def op5_frame(rows):
    cols = ["record_id", "budget_year", "source_file", "exhibit_type",
            *op5_o1.STRUCTURE_COLUMNS, "cost_fy2025", "cost_fy2026", "cost_fy2027"]
    data = []
    for rid, year, name, amount in rows:
        data.append({"record_id": rid, "budget_year": float(year), "source_file": name,
                     "exhibit_type": "OP-5", "budget_activity_number": "",
                     "budget_activity_title": "label", "budget_sub_activity_number": "",
                     "budget_sub_activity_title": "", "cost_fy2025": None,
                     "cost_fy2026": amount if year == 2026 else None,
                     "cost_fy2027": amount if year == 2027 else None})
    return pd.DataFrame(data, columns=cols)


def rule(year, name, line, rid=""):
    return {"budget_year": str(year), "source_file": name, "record_id": rid,
            "o1_submission_fy": str(year), "o1_account": "0100D",
            "o1_activity": "01", "o1_line": line, "rule_note": ""}


class Op5RuleAndAmountSeparation(unittest.TestCase):
    """c11142: op5_o1 matching and amount grouping keep the sources apart."""

    def companion(self, df, rules, lines):
        out, companion, summary = op5_o1.enrich(df, rules=rules, o1_lines=lines)
        self.assertEqual(op5_o1.check(df, out, companion, o1_lines=lines), [])
        return {r["record_id"]: r for r in companion}, summary

    def test_fy26_and_fy27_same_name(self):
        lines = {(2026, "0100D", "01", "050"): o1_line(2026, "050", 5000),
                 (2027, "0100D", "01", "050"): o1_line(2027, "050", 7000)}
        df = op5_frame([("r26", 2026, "SOCOM_OP-5.json", 5.0),
                        ("r27", 2027, "SOCOM_OP-5.json", 7.0)])
        comp, summary = self.companion(df, [rule(2026, "SOCOM_OP-5.json", "050"),
                                            rule(2027, "SOCOM_OP-5.json", "050")], lines)
        self.assertEqual(summary["groups"], 2)
        for rid, year in (("r26", 2026), ("r27", 2027)):
            self.assertEqual(comp[rid]["o1_match_status"], op5_o1.MATCHED)
            self.assertEqual(comp[rid]["o1_submission_fy"], year)
        # a rule for one year never selects the other year's record
        comp, _ = self.companion(df, [rule(2027, "SOCOM_OP-5.json", "050")], lines)
        self.assertEqual(comp["r26"]["o1_match_reason"], "no_rule")

    def test_same_submission_two_registered_names(self):
        lines = {(2027, "0100D", "01", "010"): o1_line(2027, "010", 10000),
                 (2027, "0100D", "01", "020"): o1_line(2027, "020", 20000)}
        df = op5_frame([("ra", 2027, "X_OP-5.json", 10.0),
                        ("rb", 2027, "Vol1_Part2_X_OP-5.json", 20.0)])
        rules = [rule(2027, "X_OP-5.json", "010"),
                 rule(2027, "Vol1_Part2_X_OP-5.json", "020")]
        comp, summary = self.companion(df, rules, lines)
        self.assertEqual(summary["groups"], 2)
        self.assertEqual(comp["ra"]["o1_line"], "010")
        self.assertEqual(comp["rb"]["o1_line"], "020")
        self.assertTrue(all(c["o1_match_status"] == op5_o1.MATCHED for c in comp.values()))
        # Negative control: had both files kept one lineage name (what the
        # registry now refuses), one rule would select both records and
        # their amounts would be pooled against one O-1 line.
        merged = op5_frame([("ra", 2027, "X_OP-5.json", 10.0),
                            ("rb", 2027, "X_OP-5.json", 20.0)])
        comp, summary = self.companion(merged, [rule(2027, "X_OP-5.json", "010")], lines)
        self.assertEqual(summary["groups"], 1)
        self.assertEqual({c["o1_match_reason"] for c in comp.values()},
                         {"amount_tie_failed"})


@unittest.skipUnless(HAVE_PARQUET, "pyarrow not installed")
class ReplayAndSocomIds(unittest.TestCase):
    """The published outputs rebuild byte for byte under the re-keyed
    registry, and the eight FY27 SOCOM record IDs keep their O-1 matches."""

    @classmethod
    def setUpClass(cls):
        cls.df = pd.read_parquet(PARQUET)
        cls.manifest = etl.load_source_manifest()

    def test_eight_fy27_socom_ids_and_matches(self):
        with open(op5_o1.CROSSWALK, encoding="utf-8", newline="") as fh:
            rules = [r for r in csv.DictReader(fh)
                     if r["source_file"] == "SOCOM_OP-5.json" and r["record_id"]]
        self.assertEqual(len(rules), 8)
        with open(COMPANION, encoding="utf-8", newline="") as fh:
            comp = {r["record_id"]: r for r in csv.DictReader(fh)}
        rows = self.df[self.df["source_file"] == "SOCOM_OP-5.json"].set_index("record_id")
        socom = self.manifest.by_source_file("SOCOM_OP-5.json")
        self.assertEqual(etl.manifest_key(socom["budget_year"], socom["path"]), FY27_SOCOM)
        for r in rules:
            rid = r["record_id"]
            self.assertIn(rid, rows.index)
            self.assertEqual(rows.at[rid, "budget_year"], 2027.0)
            self.assertEqual(comp[rid]["o1_match_status"], op5_o1.MATCHED)
            self.assertEqual((comp[rid]["o1_account"], comp[rid]["o1_line"]),
                             (r["o1_account"], r["o1_line"]))

    def test_manifest_joins_unchanged_for_every_record(self):
        legacy = rekey.legacy_projection(json.loads(MANIFEST.read_bytes()))
        for name in sorted(set(self.df["source_file"])):
            new, old = etl.source_entry(self.manifest, name), legacy[name]
            for field in ("acquisition_date", "lifecycle_stage", "budget_year",
                          "ingest_status", "sha256"):
                self.assertEqual(new[field], old[field], (name, field))
        vintage = self.df["source_file"].map(
            lambda f: etl.source_entry(self.manifest, f)["acquisition_date"])
        self.assertTrue((vintage == self.df["data_vintage"]).all())

    def test_outputs_rebuild_byte_for_byte(self):
        restored = op5_o1.restore(self.df, COMPANION)
        filled, companion, _ = op5_o1.enrich(restored)
        pd.testing.assert_frame_equal(filled, self.df)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            op5_o1.write_companion(tmp / op5_o1.FILENAME, companion)
            self.assertEqual((tmp / op5_o1.FILENAME).read_bytes(), COMPANION.read_bytes())
            out = tmp / "consumption"
            with mock.patch.object(etl, "OUTPUT_DIR", tmp), \
                    contextlib.redirect_stdout(io.StringIO()):
                etl.build_consumption_set(
                    filled, self.manifest, etl.load_cost_coverage(), out_dir=out,
                    op5_status=op5_o1.statuses_from_rows(companion))
            want = sorted(p.name for p in CONSUME.iterdir())
            self.assertEqual(sorted(p.name for p in out.iterdir()), want)
            for name in want:
                self.assertEqual((out / name).read_bytes(),
                                 (CONSUME / name).read_bytes(), name)


if __name__ == "__main__":
    unittest.main()
