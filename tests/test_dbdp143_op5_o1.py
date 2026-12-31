"""DBDP-143: OP-5 budget activity and SAG from the same-submission O-1.

Design c10924 as revised by c10942 (Dot APPROVE c10947); Peter decision
c10949: companion table keyed by record_id, "Unspecified" in the consumption
layer only. Test cases from Dot's c10915 and the design's test plan.
"""
import csv
import hashlib
import io
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import op5_o1  # noqa: E402

try:
    import pandas as pd
    import pyarrow  # noqa: F401
    HAVE_PARQUET = True
except ImportError:  # pragma: no cover
    HAVE_PARQUET = False

OUTPUT = REPO / "output"
PARQUET = OUTPUT / "fact_budget_line_items.parquet"
COMPANION = OUTPUT / op5_o1.FILENAME
CONSUME = OUTPUT / "consumption"


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class CrosswalkFileTests(unittest.TestCase):
    """Needs only the standard library."""

    def test_schema_and_counts(self):
        rules = op5_o1.read_crosswalk()
        self.assertEqual(len(rules), 94)
        kinds = Counter((r["budget_year"], bool(r["record_id"])) for r in rules)
        self.assertEqual(kinds, {("2026", False): 40, ("2026", True): 8,
                                 ("2027", False): 34, ("2027", True): 12})
        # no amount column anywhere in the mapping (c10924 s1)
        self.assertEqual(tuple(rules[0]), op5_o1.CROSSWALK_FIELDS)

    def test_literal_joint_staff_basename(self):
        files = {r["source_file"] for r in op5_o1.read_crosswalk()}
        self.assertIn("2-TJS_Sub-OPS OP-5.json", files)

    def test_sag_alone_is_ambiguous_four_part_key_is_not(self):
        lines = op5_o1.read_o1()
        by_sag = Counter((k[0], v["subactivity_raw"]) for k, v in lines.items())
        for fy in (2026, 2027):
            for sag in ("4GTD", "4GTC", "4GTV", "011A", "012D"):
                with self.subTest(fy=fy, sag=sag):
                    self.assertGreaterEqual(by_sag[(fy, sag)], 2)
        # 4GTC collides inside one account (DPAA vs OSD/OSW Cyber)
        for fy, cyber in ((2026, "460"), (2027, "470")):
            in_0100d = [k for k, v in lines.items() if k[0] == fy
                        and k[1] == "0100D" and v["subactivity_raw"] == "4GTC"]
            self.assertEqual(sorted(k[3] for k in in_0100d), ["340", cyber])
        # every rule resolves to exactly one line on the four-part key
        for r in op5_o1.read_crosswalk():
            key = (int(r["o1_submission_fy"]), r["o1_account"],
                   r["o1_activity"], r["o1_line"])
            self.assertIn(key, lines)

    def test_printed_titles_equal_sidecar_titles_today(self):
        lines = op5_o1.read_o1()
        keys = {(int(r["o1_submission_fy"]), r["o1_account"], r["o1_activity"],
                 r["o1_line"]) for r in op5_o1.read_crosswalk()}
        for key in keys:
            line = lines[key]
            sidecar = line[op5_o1.SIDECAR_TITLES[key[0]][1]]
            if line.get("_printed_title"):
                self.assertEqual(line["_printed_title"], sidecar, key)


@unittest.skipUnless(HAVE_PARQUET, "pandas/pyarrow not installed (requirements.txt)")
class EnrichmentTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.published = pd.read_parquet(PARQUET)
        cls.base = op5_o1.restore(cls.published, COMPANION)
        cls.filled, cls.companion, cls.summary = op5_o1.enrich(cls.base)
        cls.by_rid = {r["record_id"]: r for r in cls.companion}

    def rows(self, by, source_file):
        return [r for r in self.companion
                if r["budget_year"] == by and r["source_file"] == source_file]

    def fact(self, rid):
        i = self.filled.index[self.filled["record_id"] == rid][0]
        return self.filled.loc[i]

    # ── pinned counts (c10924; Dot reproduced c10932) ──────────────────────
    def test_pinned_counts(self):
        self.assertEqual(self.summary["counts"], {
            # DBDP-153 (Peter c11149): the 20 file-level records are no
            # longer typed OP-5, so none is not_applicable (Dot c11145: 524).
            # DBDP-173: the eight FY26 SOCOM lines have no crosswalk rule
            # yet, so they are unspecified (no_rule), never inferred.
            (2026, "matched"): 263, (2026, "unspecified"): 1 + 8,
            (2027, "matched"): 254, (2027, "unspecified"): 6})
        self.assertEqual((self.summary["groups_matched"], self.summary["groups"]),
                         (92, 94))
        self.assertEqual(op5_o1.check(self.base, self.filled, self.companion), [])

    def test_committed_artifacts_are_the_fill(self):
        buf = io.BytesIO()
        self.filled.to_parquet(buf, index=False)
        self.assertEqual(buf.getvalue(), PARQUET.read_bytes())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / op5_o1.FILENAME
            op5_o1.write_companion(path, self.companion)
            self.assertEqual(sha(path), sha(COMPANION))

    # ── Dot's c10915 anchors ───────────────────────────────────────────────
    def assert_anchor(self, by, source_file, n, account, ba, line, sag, locator):
        rows = self.rows(by, source_file)
        self.assertEqual(len(rows), n)
        for r in rows:
            self.assertEqual(r["o1_match_status"], "matched")
            self.assertEqual((r["o1_account"], r["o1_line"]), (account, line))
            self.assertTrue(r["o1_source_locator"].startswith(
                f"OM Title plus Indefinite!{locator}"), r["o1_source_locator"])
            f = self.fact(r["record_id"])
            self.assertEqual((f["budget_activity_number"],
                              f["budget_sub_activity_number"]), (ba, sag))
        return rows

    def test_c10915_pb27_disa_discretionary_lane_only(self):
        rows = self.assert_anchor(2027, "DISA_OP-5.json", 6, "0100D", "04",
                                  "290", "4GT9", 337)
        ev = rows[0]["o1_amount_evidence"]
        self.assertEqual(ev, "2027=fy27_discretionary_request:tie;"
                             "2026=fy26_discretionary_enacted:tie;"
                             "2025=fy25_workbook_total:tie")
        self.assertNotIn("mandatory", ev)
        f = self.fact(rows[0]["record_id"])
        self.assertEqual(f["budget_activity_title"],
                         "Administration and service-wide activities")
        self.assertEqual(f["budget_sub_activity_title"],
                         "Defense Information Systems Agency")

    def test_c10915_pb27_mda_not_air_force(self):
        self.assert_anchor(2027, "MDA_OP-5.json", 4, "0100D", "04", "410",
                           "011A", 348)

    def test_c10915_pb27_dawda_keeps_published_account(self):
        rows = self.assert_anchor(2027, "DAWDA_OP-5.json", 3, "0111D", "01",
                                  "010", "012", 391)
        for r in rows:
            self.assertEqual(self.fact(r["record_id"])["appropriation_code"], "0100D")

    def test_c10915_pb26_dma(self):
        self.assert_anchor(2026, "DMA_OP-5.json", 2, "0100D", "04", "330",
                           "ES18", 344)

    def test_c10915_pb26_ohdaca_vs_dsca_4gtd(self):
        self.assert_anchor(2026, "FY2026_OHDACA_OP-5.json", 3, "0819D", "01",
                           "010", "4GTD", 394)
        dsca = self.rows(2026, "FY2026_DSCA_OP-5.json")
        self.assertEqual(len(dsca), 17)
        self.assertEqual({(r["o1_account"], r["o1_line"]) for r in dsca},
                         {("0100D", "350")})

    def test_eighteen_funded_blank_titles_all_match(self):
        blank = [r for r in self.companion if r["o1_match_status"] != "not_applicable"
                 and r["source_output_label"] == ""]
        self.assertEqual(len(blank), 18)
        self.assertEqual({r["o1_match_status"] for r in blank}, {"matched"})

    # ── added cases (c10924 test plan; c10942) ─────────────────────────────
    def test_4gtc_dpaa_vs_osw_cyber(self):
        self.assertEqual({r["o1_line"] for r in self.rows(2027, "DPAA_OP-5.json")}, {"340"})
        self.assertEqual({r["o1_line"] for r in self.rows(2027, "OSW_Cyber_OP-5.json")}, {"470"})

    def test_oig_row_rules(self):
        for rid, line in (("1a7880f0627073d9dbea", "030"), ("204d553499c0a0c3f5fa", "040"),
                          ("af0439f6693816adb674", "030"), ("55fd1f4b52d2d4bdf088", "040")):
            r = self.by_rid[rid]
            self.assertEqual((r["o1_match_status"], r["o1_match_reason"],
                              r["o1_account"], r["o1_line"]),
                             ("matched", "row_rule", "0107D", line))

    def test_seven_exceptions(self):
        unspec = [r for r in self.companion if r["o1_match_status"] == "unspecified"]
        oig = [r for r in unspec if r["source_file"] == "OIG_OP-5.json"]
        self.assertEqual(len(oig), 6)
        self.assertEqual({r["o1_match_reason"] for r in oig}, {"amount_tie_failed"})
        self.assertEqual({r["o1_amount_evidence"] for r in oig},
                         {"2027=fy27_discretionary_request:miss;"
                          "2026=fy26_discretionary_enacted:miss;"
                          "2025=fy25_workbook_total:miss"})
        sisc = [r for r in unspec if r["source_file"] == "FY2026_SISC_OP-5.json"]
        self.assertEqual([r["o1_match_reason"] for r in sisc], ["no_amount_to_verify"])
        # DBDP-173: the registered FY26 SOCOM OP-5 adds eight no_rule rows
        socom = [r for r in unspec if r["source_file"] == "FY2026_SOCOM_OP-5.json"]
        self.assertEqual(len(socom), 8)
        self.assertEqual({(r["budget_year"], r["o1_match_reason"]) for r in socom},
                         {(2026, "no_rule")})
        self.assertEqual(len(unspec), 7 + 8)
        for r in unspec:
            f = self.fact(r["record_id"])
            self.assertEqual(tuple(f[c] for c in op5_o1.STRUCTURE_COLUMNS),
                             ("", "", "", ""))

    def test_dwia_is_defense_media_activity(self):
        for r in self.rows(2027, "DWIA_OP-5.json"):
            self.assertEqual(self.fact(r["record_id"])["budget_sub_activity_title"],
                             "Defense Media Activity")

    def test_overview_rows_keep_their_own_line(self):
        tjs = {r["record_id"]: r["o1_line"] for r in self.rows(2026, "1-TJS_OP-5.json")}
        self.assertEqual(tjs, {"2e88d384c3de75920116": "010", "3c701b7f8242e358313d": "150",
                               "1877c322d5e853e98ef1": "020", "5fdbefef7b79693042ca": "030"})
        cyber = {r["record_id"]: r["o1_line"] for r in self.rows(2026, "CYBERCOM_OP-5.json")}
        self.assertEqual(cyber, {"445e9f94fdbc9f7ee8ed": "120", "ab60d9acd21f0024ffb6": "130"})
        self.assertEqual(len(self.summary["shared_o1_lines"]), 6)

    def test_joint_staff_basename_with_space(self):
        self.assertEqual(len(self.rows(2026, "2-TJS_Sub-OPS OP-5.json")), 16)

    def test_raw_label_preserved_byte_for_byte(self):
        op5 = self.base[self.base["exhibit_type"] == "OP-5"]
        want = dict(zip(op5["record_id"], op5["budget_activity_title"]))
        self.assertEqual({r["record_id"]: r["source_output_label"]
                          for r in self.companion}, want)
        labels = {r["source_output_label"] for r in self.companion}
        self.assertIn("O&amp;M", labels)
        self.assertIn("Cyber", labels)

    def test_no_metadata_records_left_in_op5(self):
        # DBDP-153 retyped the 20 file-level records to their own exhibits;
        # the metadata_record branch stays as a guard and now matches none.
        meta = [r for r in self.companion if r["o1_match_status"] == "not_applicable"]
        self.assertEqual(meta, [])
        self.assertEqual(len(self.companion), 524 + 8)   # DBDP-173 FY26 SOCOM

    def test_no_amount_copied_and_nothing_else_changed(self):
        self.assertEqual(list(self.filled.columns), list(self.base.columns))
        self.assertNotIn("amount", " ".join(op5_o1.FIELDS).replace(
            "o1_amount_evidence", ""))
        cost = [c for c in self.base.columns if c.startswith("cost_")]
        pd.testing.assert_frame_equal(self.filled[cost], self.base[cost])
        other = [c for c in self.base.columns if c not in op5_o1.STRUCTURE_COLUMNS]
        pd.testing.assert_frame_equal(self.filled[other], self.base[other])
        self.assertNotIn(op5_o1.UNSPECIFIED_LABEL,
                         set(self.filled["budget_activity_title"]))

    # ── hard stops ─────────────────────────────────────────────────────────
    def rules(self):
        return [dict(r) for r in op5_o1.read_crosswalk()]

    def test_two_rules_for_one_record_is_a_hard_stop(self):
        rules = self.rules()
        rules.append(dict(rules[0]))
        with self.assertRaisesRegex(op5_o1.CrosswalkError, "ambiguous"):
            op5_o1.enrich(self.base, rules=rules)

    def test_orphan_and_cross_vintage_rules_are_hard_stops(self):
        for change, msg in (({"o1_line": "999"}, "no O-1 line"),
                            ({"o1_submission_fy": "2027"}, "crosses vintages"),
                            ({"record_id": "ffffffffffffffffffff"}, "no OP-5 record"),
                            ({"source_file": "NOPE_OP-5.json"}, "no OP-5 file")):
            with self.subTest(change=change):
                rules = self.rules()
                rules[5].update(change)
                with self.assertRaisesRegex(op5_o1.CrosswalkError, msg):
                    op5_o1.enrich(self.base, rules=rules)

    def test_value_the_fill_would_drop_is_a_hard_stop(self):
        df = self.base.copy()
        i = df.index[df["exhibit_type"] == "OP-5"][0]
        df.at[i, "budget_sub_activity_number"] = "X"
        with self.assertRaisesRegex(op5_o1.CrosswalkError, "drop"):
            op5_o1.enrich(df)

    def test_no_rule_lands_unspecified(self):
        rules = [r for r in self.rules() if r["source_file"] != "DISA_OP-5.json"]
        _, comp, _ = op5_o1.enrich(self.base, rules=rules)
        disa = [r for r in comp if r["budget_year"] == 2027
                and r["source_file"] == "DISA_OP-5.json"]
        self.assertEqual({(r["o1_match_status"], r["o1_match_reason"]) for r in disa},
                         {("unspecified", "no_rule")})

    def test_lane_never_switches_to_make_a_match(self):
        # Synthetic: DISA FY26 enacted is moved so only the all-in total
        # ties. The group must miss on FY26, not fall back to the total.
        lines = op5_o1.read_o1()
        key = (2027, "0100D", "04", "290")
        line = lines[key]
        line["fy26_discretionary_enacted"], line["fy26_published_total"] = (
            line["fy26_published_total"], line["fy26_discretionary_enacted"])
        line["fy27_discretionary_request"] = ""     # no request year to lean on
        line["fy25_workbook_total"] = "0"           # and no other year ties
        _, comp, _ = op5_o1.enrich(self.base, o1_lines=lines)
        disa = {r["o1_amount_evidence"] for r in comp
                if r["budget_year"] == 2027 and r["source_file"] == "DISA_OP-5.json"}
        self.assertEqual(disa, {"2026=fy26_discretionary_enacted:miss;"
                                "2025=fy25_workbook_total:miss"})
        status = {(r["o1_match_status"], r["o1_match_reason"]) for r in comp
                  if r["budget_year"] == 2027 and r["source_file"] == "DISA_OP-5.json"}
        self.assertEqual(status, {("unspecified", "amount_tie_failed")})


@unittest.skipUnless(HAVE_PARQUET, "pandas/pyarrow not installed (requirements.txt)")
class PublishedSurfaceTests(unittest.TestCase):

    def test_consumption_sentinel_only_where_unspecified(self):
        status = op5_o1.read_statuses(COMPANION)
        with open(CONSUME / "dim_program_hierarchy.csv", encoding="utf-8", newline="") as fh:
            hier = list(csv.DictReader(fh))
        sentinel = {h["record_id"] for h in hier
                    if op5_o1.UNSPECIFIED_LABEL in (h["level1_name"], h["level2_name"])}
        unspec = {rid for rid, s in status.items() if s == "unspecified"}
        self.assertEqual(sentinel, unspec)
        self.assertEqual(len(sentinel), 7 + 8)   # DBDP-173 FY26 SOCOM (no_rule)
        for h in hier:
            if h["record_id"] in sentinel:
                self.assertEqual((h["level1_code"], h["level2_code"],
                                  h["level1_name"], h["level2_name"]),
                                 ("", "", "Unspecified", "Unspecified"))

    def test_regeneration_is_byte_identical(self):
        sys.path.insert(0, str(REPO / "tools"))
        import dbdp143_regenerate
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "output"
            out.mkdir()
            for name in (PARQUET.name, COMPANION.name):
                shutil.copy(OUTPUT / name, out / name)
            shutil.copytree(CONSUME, out / CONSUME.name)
            names = [PARQUET.name, COMPANION.name] + [
                f"{CONSUME.name}/{p.name}" for p in sorted(CONSUME.iterdir())]
            for _ in range(2):
                with redirect_stdout(io.StringIO()):
                    dbdp143_regenerate.main(out)
                self.assertEqual({n: sha(out / n) for n in names},
                                 {n: sha(OUTPUT / n) for n in names})



@unittest.skipUnless(HAVE_PARQUET, "pandas/pyarrow not installed (requirements.txt)")
class StatusGuardTests(unittest.TestCase):
    """Dot c11026: before publishing, one valid status per OP-5 record_id.
    Missing, empty, header-only, duplicate, invalid, partial or extra status
    input stops the consumption build and leaves the published set as is."""

    @classmethod
    def setUpClass(cls):
        import etl_budget
        cls.etl = etl_budget
        cls.df = pd.read_parquet(PARQUET)
        cls.manifest = etl_budget.load_source_manifest()
        cls.coverage = etl_budget.load_cost_coverage()
        cls.good = COMPANION.read_text(encoding="utf-8")

    def digests(self, folder):
        return {p.name: sha(p) for p in sorted(Path(folder).iterdir())}

    def build(self, companion_text=None, **kwargs):
        """Build into a copy of the published set with the companion in a
        temp output folder (None = no companion file). Returns (exit, log,
        whether the copy is unchanged)."""
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            out = tmp / "consumption"
            shutil.copytree(CONSUME, out)
            before = self.digests(out)
            if companion_text is not None:
                (tmp / op5_o1.FILENAME).write_text(companion_text, encoding="utf-8",
                                                   newline="")
            log = io.StringIO()
            code = None
            with mock.patch.object(self.etl, "OUTPUT_DIR", tmp), redirect_stdout(log):
                try:
                    self.etl.build_consumption_set(self.df, self.manifest,
                                                   self.coverage, out_dir=out, **kwargs)
                except SystemExit as exc:
                    code = exc.code
            return code, log.getvalue(), self.digests(out) == before

    def assert_refused(self, text, needle, **kwargs):
        code, log, unchanged = self.build(text, **kwargs)
        self.assertEqual(code, 1, log)
        self.assertIn("o1_match_status input refused", log)
        self.assertIn(needle, log)
        self.assertTrue(unchanged)

    def test_published_companion_builds(self):
        code, log, unchanged = self.build(self.good)
        self.assertIsNone(code, log)
        self.assertTrue(unchanged)

    def test_missing_companion(self):
        self.assert_refused(None, "is missing")

    def test_empty_file(self):
        self.assert_refused("", "Unexpected schema")

    def test_header_only(self):
        self.assert_refused(self.good.splitlines(keepends=True)[0], "no rows")

    def test_duplicate_record_id(self):
        lines = self.good.splitlines(keepends=True)
        self.assert_refused("".join(lines + [lines[1]]), "duplicate record_id")

    def test_conflicting_duplicate_does_not_collapse(self):
        lines = self.good.splitlines(keepends=True)
        other = lines[1].replace(",matched,", ",unspecified,", 1)
        self.assertNotEqual(other, lines[1])
        self.assert_refused("".join(lines + [other]), "duplicate record_id")

    def test_invalid_and_blank_status(self):
        lines = self.good.splitlines(keepends=True)
        for bad in ("Matched", ""):
            with self.subTest(status=bad):
                row = lines[1].replace(",matched,", f",{bad},", 1)
                self.assert_refused("".join([lines[0], row] + lines[2:]), "not one of")

    def test_missing_and_extra_records(self):
        lines = self.good.splitlines(keepends=True)
        self.assert_refused("".join(lines[:-1]), "have no o1_match_status")
        extra = "ffffffffffffffffffff" + lines[1][lines[1].index(","):]
        self.assert_refused("".join(lines + [extra]), "name no OP-5 record")

    def test_passed_statuses_are_checked_too(self):
        statuses = op5_o1.read_statuses(COMPANION)
        statuses.pop(next(iter(statuses)))
        self.assert_refused(self.good, "have no o1_match_status", op5_status=statuses)
        with self.assertRaisesRegex(op5_o1.CrosswalkError, "duplicate"):
            op5_o1.statuses_from_rows([{"record_id": "a", "o1_match_status": "matched"},
                                       {"record_id": "a", "o1_match_status": "matched"}])

    def test_legacy_path_is_explicit_and_has_no_sentinel(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "consumption"
            with mock.patch.object(self.etl, "OUTPUT_DIR", Path(tmp)), \
                    redirect_stdout(io.StringIO()):
                self.etl.build_consumption_set(self.df, self.manifest, self.coverage,
                                               out_dir=out, legacy_pre_dbdp143=True)
            text = (out / "dim_program_hierarchy.csv").read_text(encoding="utf-8")
            self.assertNotIn(op5_o1.UNSPECIFIED_LABEL, text)
        code, log, _ = self.build(self.good, legacy_pre_dbdp143=True,
                                  op5_status=op5_o1.read_statuses(COMPANION))
        self.assertEqual(code, 1, log)


if __name__ == "__main__":
    unittest.main()
