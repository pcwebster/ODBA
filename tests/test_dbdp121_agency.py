"""DBDP-121: curated agency dimension (agency_code re-key + Mission Portfolio).

Design c10756 as revised by c10762; Peter's decisions c10778, c10796, c10797;
SWITCH seed c10777; OpenAI APPROVE c10801 (build conditions).

Covers: resolver tiers and precedence (synthetic rows), map validator, J1-J3
join proof, S1-S3 submission-scope checks, raw labels preserved, and
byte-identical regeneration of the committed consumption set.

Review round 1 (OpenAI CHANGES REQUESTED @ 28f482d): summary-source guard
at resolver precedence, the grouping rule requires one budget_year AND one
amount_basis, and J3 is a prepublication gate with negative fixtures.

Not covered here: Peter's local Power BI check of the guarded measures
(c10773 choice A, c10801), run on his laptop (PASS @ 28f482d, Jira c10976).
"""

import copy
import csv
import hashlib
import json
import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock
from decimal import Decimal
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import etl_budget as etl  # noqa: E402
CONSUME = REPO / "output" / "consumption"
PARQUET = REPO / "output" / "fact_budget_line_items.parquet"
MAP_PATH = REPO / "data" / "dim_agency_map.json"

try:
    import pandas as pd
    import pyarrow  # noqa: F401
    HAVE_PARQUET = True
except ImportError:          # pragma: no cover - environment dependent
    HAVE_PARQUET = False
try:
    import duckdb
    HAVE_DUCKDB = True
except ImportError:          # pragma: no cover - environment dependent
    HAVE_DUCKDB = False

# Pinned at main 9c74b46 (DBDP-121 build base). FY2026 funding, two
# submissions. Raw OSD+OSW is the c10762/c10801 tie-out; agency_code OSD also
# carries PSYOP (Peter c10796), one FY27 estimate row of 207.636.
PIN_RAW_OSD_OSW = {("2026", "request"): (169, Decimal("10737.645000")),
                   ("2027", "estimate"): (198, Decimal("13414.576000"))}
PIN_CODE_OSD = {("2026", "request"): (169, Decimal("10737.645000")),
                ("2027", "estimate"): (199, Decimal("13622.212000"))}
FORBIDDEN_COMBINED = ("24152.221", "24,152.221", "24359.857", "24,359.857")
FACT_ROWS_AT_BASE = 4385 + 8   # DBDP-173: eight FY26 SOCOM request rows


def load_map():
    with open(MAP_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def read_csv(name):
    with open(CONSUME / name, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


class MapValidatorTests(unittest.TestCase):

    def setUp(self):
        self.doc = load_map()

    def problems(self, doc):
        return etl.validate_dim_agency_map(doc)

    def test_committed_map_is_valid(self):
        self.assertEqual(self.problems(self.doc), [])

    def test_summary_alias_cannot_be_claimed_by_an_agency(self):
        # c10801: an accidental raw alias must not override the approved
        # non-agency classification. A second owner is a hard fail.
        doc = copy.deepcopy(self.doc)
        doc["agencies"]["OSD"]["aliases"].append("MISO")
        self.assertTrue(any("MISO" in p and "claimed by both" in p
                            for p in self.problems(doc)))

    def test_alias_collision_is_case_insensitive(self):
        doc = copy.deepcopy(self.doc)
        doc["agencies"]["DISA"]["aliases"].append("socom")
        self.assertTrue(any("claimed by both" in p for p in self.problems(doc)))

    def test_unknown_portfolio_rejected(self):
        doc = copy.deepcopy(self.doc)
        doc["agencies"]["DISA"]["mission_portfolio"] = "Made Up"
        self.assertTrue(any("not in portfolios" in p for p in self.problems(doc)))

    def test_department_label_name_alias_rejected(self):
        doc = copy.deepcopy(self.doc)
        doc["name_aliases"] = {"Department of War": "OSD"}
        self.assertTrue(any("department-level" in p for p in self.problems(doc)))

    def test_missing_basis_rejected(self):
        doc = copy.deepcopy(self.doc)
        doc["agencies"]["DISA"]["basis"] = " "
        self.assertTrue(any("empty basis" in p for p in self.problems(doc)))

    def test_non_identifying_raw_cannot_be_alias(self):
        doc = copy.deepcopy(self.doc)
        doc["agencies"]["DTRA"]["aliases"].append("PB")
        self.assertTrue(any("non_identifying_raw" in p for p in self.problems(doc)))

    def test_unassigned_must_sort_last(self):
        doc = copy.deepcopy(self.doc)
        for p in doc["portfolios"]:
            if p["name"] == doc["default_portfolio"]:
                p["sort"] = 0
        self.assertTrue(any("sort last" in p for p in self.problems(doc)))

    def test_summary_code_must_be_declared_and_not_default(self):
        doc = copy.deepcopy(self.doc)
        doc["summary_code"] = "NOPE"
        self.assertTrue(any("summary_code 'NOPE'" in p for p in self.problems(doc)))
        doc["summary_code"] = doc["default_code"]
        self.assertTrue(any("must not be the default_code" in p
                            for p in self.problems(doc)))

    def test_row_rule_on_summary_source_rejected(self):
        doc = copy.deepcopy(self.doc)
        doc["row_rules"].append({
            "source_file": "MISO_OP-5.json", "field": "budget_activity_title",
            "value": "v", "agency_code": "OSD", "basis": "t"})
        self.assertTrue(any("named summary source" in p
                            for p in self.problems(doc)))

    def test_unknown_codes_in_rules_rejected(self):
        doc = copy.deepcopy(self.doc)
        doc["file_overrides"]["X.json"] = {"agency_code": "NOPE", "basis": "t"}
        doc["row_rules"].append({"source_file": "Y.json", "field": "office_title",
                                 "value": "v", "agency_code": "OSD", "basis": "t"})
        found = self.problems(doc)
        self.assertTrue(any("unknown agency_code 'NOPE'" in p for p in found))
        self.assertTrue(any("field 'office_title'" in p for p in found))


class ResolverTests(unittest.TestCase):
    """Each tier on synthetic rows, plus precedence (c10762)."""

    @classmethod
    def setUpClass(cls):
        cls.resolve = staticmethod(etl.make_agency_resolver(load_map()))

    def r(self, source_file, raw, name="", ba_title=""):
        return self.resolve(source_file, raw, name,
                            {"budget_activity_title": ba_title})

    def test_tier1_row_rule(self):
        self.assertEqual(self.r("00-DHP_Vol_III_PB26.json", "00-DHP",
                                ba_title="Army Medical Readiness"),
                         ("ARMY", "row_rule"))

    def test_tier2_raw_acronym(self):
        self.assertEqual(self.r("OSW_OP-5.json", "OSW"), ("OSD", "raw_acronym"))
        self.assertEqual(self.r("PSYOP_OP-5.json", "PSYOP"), ("OSD", "raw_acronym"))
        self.assertEqual(self.r("MHS_PB27_J-Book-Vol2-SMR.xml", "Navy"),
                         ("NAVY", "raw_acronym"))

    def test_tier3_file_override(self):
        self.assertEqual(self.r("PB_2026_PDW_VOL_1.xml", "PB"),
                         ("DTRA", "file_override"))
        self.assertEqual(self.r("00-DHP_Vols_I_and_II_PB26.json", "00-DHP"),
                         ("DHA", "file_override"))

    def test_tier4_filename_token(self):
        self.assertEqual(self.r("FY2026_DISA_Cyber_OP-5.json", "FY2026"),
                         ("DISA", "filename_token"))
        self.assertEqual(self.r("3-TJS_NDU_OP-5.json", "3-TJS"),
                         ("TJS", "filename_token"))

    def test_tier5_name_alias_and_tier6_default(self):
        doc = load_map()
        doc["name_aliases"] = {"Defense Media Activity": "DMA"}
        resolve = etl.make_agency_resolver(doc)
        self.assertEqual(resolve("Generic.json", "", "Defense Media Activity", {}),
                         ("DMA", "name_alias"))
        self.assertEqual(resolve("Generic.json", "", "Someone Else", {}),
                         ("UNASSIGNED", "default"))

    def test_raw_acronym_beats_file_override(self):
        # A file override can never defeat a row-level acronym (c10762).
        doc = load_map()
        doc["file_overrides"]["MHS_PB27_J-Book-Vol2-SMR.xml"] = {
            "agency_code": "DHA", "basis": "test"}
        resolve = etl.make_agency_resolver(doc)
        self.assertEqual(resolve("MHS_PB27_J-Book-Vol2-SMR.xml", "Army", "", {}),
                         ("ARMY", "raw_acronym"))

    def test_non_identifying_raw_falls_through(self):
        self.assertEqual(self.r("FY2026_UNKNOWNX_OP-5.json", "FY2026"),
                         ("UNASSIGNED", "default"))

    def test_row_rule_file_without_matching_value_falls_through(self):
        # A Vol. III row with another title is not silently given a service.
        self.assertEqual(self.r("00-DHP_Vol_III_PB26.json", "00-DHP",
                                ba_title="Something Else"),
                         ("UNASSIGNED", "default"))

    def test_summary_books_are_non_agency(self):
        for f, raw in (("Cyberspace_Operations_OP-5.json", "Cyberspace"),
                       ("MISO_OP-5.json", "MISO")):
            self.assertEqual(self.r(f, raw), ("NONAGENCY", "raw_acronym"))
        # A summary row with no recognized token still takes the override.
        self.assertEqual(self.r("MISO_OP-5.json", "SOMETHING_NEW"),
                         ("NONAGENCY", "file_override"))
        self.assertEqual(self.r("MISO_OP-5.json", "FY2026"),
                         ("NONAGENCY", "file_override"))

    def test_summary_source_with_recognized_agency_alias_stops(self):
        # Review round 1 (c10801): a named summary source arriving with an
        # already-valid agency token must not bypass the summary
        # classification. Both repro cases, plus every other agency alias.
        for f, raw in (("Cyberspace_Operations_OP-5.json", "USCYBERCOM"),
                       ("MISO_OP-5.json", "OSW")):
            with self.assertRaises(etl.AgencyResolutionConflict):
                self.r(f, raw)
        doc = load_map()
        for code, spec in doc["agencies"].items():
            if code == doc["summary_code"]:
                continue
            for alias in spec.get("aliases") or []:
                for f in ("Cyberspace_Operations_OP-5.json", "MISO_OP-5.json"):
                    with self.assertRaises(etl.AgencyResolutionConflict,
                                           msg=f"{f} {alias}"):
                        self.r(f, alias)

    def test_ordinary_precedence_unchanged_outside_summary_sources(self):
        # Same raw tokens in ordinary books still resolve by raw acronym, and
        # non-summary file overrides still lose to a row-level acronym.
        self.assertEqual(self.r("USCYBERCOM_OP-5.json", "USCYBERCOM"),
                         ("CYBERCOM", "raw_acronym"))
        self.assertEqual(self.r("PB_2026_RDTE_VOL_5.xml", "OSW"),
                         ("OSD", "raw_acronym"))
        self.assertEqual(self.r("00-DHP_Vol_III_PB26.json", "00-DHP",
                                ba_title="Navy Medical Readiness"),
                         ("NAVY", "row_rule"))


class CommittedSetTests(unittest.TestCase):
    """J1-J3, S1-S3 and raw preservation on the committed consumption set."""

    @classmethod
    def setUpClass(cls):
        cls.fact = read_csv("fact_budget_long.csv")
        cls.dim = read_csv("dim_agency.csv")
        with open(CONSUME / "consumption_schema.json", encoding="utf-8") as fh:
            cls.schema = json.load(fh)

    def test_contract_v3(self):
        self.assertEqual(self.schema["_schema"],
                         "odba/dbdp-114/consumption-contract/3")
        self.assertEqual(self.schema["tables"]["dim_agency.csv"]["grain"],
                         ["agency_code"])
        cols = self.schema["tables"]["fact_budget_long.csv"]["columns"]
        self.assertIn("agency_code", cols)
        self.assertIn("agency_resolution", cols)
        self.assertIn("service_agency_acronym", cols)     # raw kept
        rel = self.schema["_relationships"][0]
        self.assertEqual((rel["from"], rel["to"], rel["cardinality"]),
                         ("fact_budget_long.csv[agency_code]",
                          "dim_agency.csv[agency_code]", "many-to-one"))

    def test_s3_grouping_rule_requires_one_submission_and_one_basis(self):
        # Review round 1: a filter on budget_year OR amount_basis is not
        # enough; the emitted rule must require both, forbid cross-submission
        # subtotals, and name agency_code.
        rule = self.schema["_grouping_rule"]
        self.assertEqual(rule, etl.GROUPING_RULE_GUIDANCE)
        self.assertIn("exactly one budget_year (the submission) AND exactly "
                      "one amount_basis: filter on both before summing", rule)
        self.assertIn("A filter on only one of the two is not enough", rule)
        self.assertIn("no subtotal or grand total may add values across "
                      "budget_year or across amount_basis", rule)
        self.assertIn("summing one agency_code over budget_year is undefined",
                      rule)
        self.assertIn("same basis", rule)
        lowered = rule.lower()
        for unsafe in ("budget_year or amount_basis",
                       "budget_year (the submission) or by amount_basis",
                       "or by amount_basis"):
            self.assertNotIn(unsafe, lowered)

    def test_same_basis_spans_two_submissions(self):
        # Why one basis is not enough: (agency_code, funding_fy, amount_basis)
        # groups that carry two submissions' views of the same basis.
        by = {}
        for r in self.fact:
            key = (r["agency_code"], r["funding_fy"], r["amount_basis"])
            totals = by.setdefault(key, {})
            totals[r["budget_year"]] = (totals.get(r["budget_year"], Decimal(0))
                                        + Decimal(r["amount_musd"]))
        multi = {k: v for k, v in by.items() if len(v) > 1}
        self.assertEqual(len(multi), 10)
        self.assertTrue(all(k[2] == "fydp_projection" for k in multi))
        self.assertEqual(multi[("OSD", "2028", "fydp_projection")],
                         {"2026": Decimal("0"), "2027": Decimal("29413.209")})
        # The rule cites this very case, so a consumer can see why.
        self.assertIn("29413.209", self.schema["_grouping_rule"])

    def test_no_lumped_or_default_keys(self):
        codes = {r["agency_code"] for r in self.fact}
        self.assertFalse(codes & {"FY2026", "PB", "UNASSIGNED"})
        self.assertFalse([r for r in self.fact if r["agency_resolution"] == "default"])
        self.assertTrue({r["agency_resolution"] for r in self.fact}
                        <= set(etl.AGENCY_RESOLUTION_TIERS))

    def test_j1_dim_unique(self):
        codes = [r["agency_code"] for r in self.dim]
        self.assertEqual(len(codes), len(set(codes)))

    def test_peter_mapping_applied(self):
        dim = {r["agency_code"]: r for r in self.dim}
        self.assertEqual(dim["OSD"]["agency_name_canonical"], "OSW")
        self.assertEqual(dim["OSD"]["raw_acronyms"], "OSD;OSW;PSYOP")
        self.assertEqual(dim["OSD"]["mission_portfolio"], "OSD Governance & Support")
        self.assertEqual(dim["DCSA"]["mission_portfolio"], "Intelligence & Security")
        self.assertEqual(dim["DCSA"]["mission_portfolio_sort"], "6")
        unassigned_sort = {r["mission_portfolio_sort"] for r in self.dim
                           if r["mission_portfolio"] == etl.UNASSIGNED_BUCKET}
        self.assertEqual(unassigned_sort, {str(max(int(r["mission_portfolio_sort"])
                                                   for r in self.dim))})
        # Service medical readiness stays with the department, row by row.
        svc = {(r["source_file"], r["agency_code"]) for r in self.fact
               if r["source_file"] in ("00-DHP_Vol_III_PB26.json",
                                       "MHS_PB27_J-Book-Vol2-SMR.xml")}
        self.assertEqual({c for _, c in svc}, {"ARMY", "NAVY", "AIR_FORCE"})

    def test_non_agency_bucket_is_not_an_agency_portfolio(self):
        # c10801: the summary bucket is not an assumed additive portfolio.
        port = {r["agency_code"]: r["mission_portfolio"] for r in self.dim}
        nonagency_port = port["NONAGENCY"]
        self.assertEqual([c for c, p in port.items() if p == nonagency_port],
                         ["NONAGENCY"])

    def test_s2_combined_figure_absent_from_artifacts(self):
        for path in sorted(CONSUME.iterdir()):
            text = path.read_text(encoding="utf-8")
            for figure in FORBIDDEN_COMBINED:
                self.assertNotIn(figure, text, f"{figure} in {path.name}")
        fixtures = REPO / "fixtures"
        if fixtures.exists():
            for path in sorted(fixtures.rglob("*")):
                if path.is_file() and path.suffix in (".csv", ".json", ".dax",
                                                      ".tmdl", ".m", ".md"):
                    text = path.read_text(encoding="utf-8", errors="replace")
                    for figure in FORBIDDEN_COMBINED:
                        self.assertNotIn(figure, text, f"{figure} in {path}")


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed (requirements.txt)")
class JoinProofTests(unittest.TestCase):
    """J2, J3 and S1 through the same join Power BI uses (agency_code)."""

    @classmethod
    def setUpClass(cls):
        cls.con = duckdb.connect()
        cls.con.execute(
            "create table fact as select * from read_csv(?, all_varchar=true)",
            [str(CONSUME / "fact_budget_long.csv")])
        cls.con.execute(
            "create table dim as select * from read_csv(?, all_varchar=true)",
            [str(CONSUME / "dim_agency.csv")])

    def q(self, sql):
        return self.con.execute(sql).fetchall()

    def test_j2_one_match_per_fact_row(self):
        n_fact = self.q("select count(*) from fact")[0][0]
        n_join = self.q("select count(*) from fact join dim using (agency_code)")[0][0]
        orphans = self.q("select count(*) from fact anti join dim using (agency_code)")[0][0]
        self.assertEqual(n_fact, FACT_ROWS_AT_BASE)
        self.assertEqual(n_join, n_fact)
        self.assertEqual(orphans, 0)

    def test_s1_merged_codes_equal_sum_of_raw_groups(self):
        mismatch = self.q("""
            with joined as (
              select f.*, cast(amount_musd as decimal(18,6)) amt
              from fact f join dim d using (agency_code)),
            by_code as (
              select agency_code, budget_year, funding_fy, amount_basis,
                     count(*) n, sum(amt) s from joined group by all),
            by_raw as (
              select agency_code, budget_year, funding_fy, amount_basis,
                     sum(n) n, sum(s) s from (
                select agency_code, service_agency_acronym, budget_year,
                       funding_fy, amount_basis, count(*) n, sum(amt) s
                from joined group by all) group by all)
            select * from by_code c full join by_raw r
              using (agency_code, budget_year, funding_fy, amount_basis)
            where c.n is distinct from r.n or c.s is distinct from r.s""")
        self.assertEqual(mismatch, [])

    def _scoped(self, where):
        rows = self.q(f"""
            select budget_year, amount_basis, count(*),
                   sum(cast(amount_musd as decimal(18,6)))
            from fact join dim using (agency_code)
            where funding_fy = '2026' and {where}
            group by all order by all""")
        return {(by, b): (n, Decimal(str(s))) for by, b, n, s in rows}

    def test_s1_pinned_osd_osw_scoped_totals(self):
        self.assertEqual(self._scoped(
            "service_agency_acronym in ('OSD', 'OSW')"), PIN_RAW_OSD_OSW)
        self.assertEqual(self._scoped("agency_code = 'OSD'"), PIN_CODE_OSD)


@unittest.skipUnless(HAVE_PARQUET, "pandas/pyarrow not installed (requirements.txt)")
class RegenerationTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.df = pd.read_parquet(PARQUET)
        cls.manifest = etl.load_source_manifest()
        cls.coverage = etl.load_cost_coverage()

    def build(self, out):
        return etl.build_consumption_set(self.df, self.manifest, self.coverage,
                                         out_dir=out)

    @staticmethod
    def digests(folder):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(Path(folder).iterdir())}

    def test_byte_identical_and_matches_committed(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a" / "consumption", Path(tmp) / "b" / "consumption"
            a.parent.mkdir()
            b.parent.mkdir()
            summary = self.build(a)
            self.build(b)
            self.assertEqual(self.digests(a), self.digests(b))
            self.assertEqual(self.digests(a), self.digests(CONSUME))
            self.assertEqual(summary["default_files"], [])
            self.assertEqual(summary["unused_agency_codes"], [])

    def test_j3_raw_group_conservation_against_wide_table(self):
        # Independent of the generator: recompute (raw acronym, budget_year,
        # funding_fy, amount_basis) count and Decimal total from the wide
        # parquet and compare with the re-keyed long table.
        want = {}
        for row in self.df.itertuples(index=False):
            spec = self.coverage[int(row.budget_year)]
            for col in spec["covered"]:
                value = getattr(row, col)
                if value is None or value != value:
                    continue
                ffy = int(col.removeprefix("cost_fy"))
                key = (row.service_agency_acronym, str(int(row.budget_year)),
                       str(ffy), etl.amount_basis_for(ffy, row.budget_year))
                n, s = want.get(key, (0, Decimal(0)))
                want[key] = (n + 1, s + Decimal(etl._fmt6(value)))
        got = {}
        for r in read_csv("fact_budget_long.csv"):
            key = (r["service_agency_acronym"], r["budget_year"],
                   r["funding_fy"], r["amount_basis"])
            n, s = got.get(key, (0, Decimal(0)))
            got[key] = (n + 1, s + Decimal(r["amount_musd"]))
        self.assertEqual(got, want)

    def assert_build_stops_and_keeps_published(self, df=None, patch_rows=None):
        """Build into a copy of the committed set; it must exit before the
        swap and leave the published files byte-for-byte as they were."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "consumption"
            shutil.copytree(CONSUME, out)
            before = self.digests(out)
            ctx = (mock.patch.object(etl, "_long_rows", patch_rows)
                   if patch_rows else mock.patch.object(etl, "_long_rows",
                                                        etl._long_rows))
            log = io.StringIO()
            with ctx, redirect_stdout(log), self.assertRaises(SystemExit):
                etl.build_consumption_set(
                    self.df if df is None else df, self.manifest,
                    self.coverage, out_dir=out)
            self.assertEqual(self.digests(out), before)
            self.assertFalse((Path(tmp) / "consumption.tmp").exists())
            return log.getvalue()

    def test_j3_gate_stops_on_dropped_row(self):
        real = etl._long_rows

        def drop_one(df, coverage, resolve):
            rows = real(df, coverage, resolve)
            return rows[:-1]
        log = self.assert_build_stops_and_keeps_published(patch_rows=drop_one)
        self.assertIn("J3 raw group", log)

    def test_j3_gate_stops_on_altered_amount(self):
        real = etl._long_rows

        def nudge(df, coverage, resolve):
            rows = real(df, coverage, resolve)
            rows[0] = dict(rows[0], amount_musd=etl._fmt6(
                Decimal(rows[0]["amount_musd"]) + Decimal("0.000001")))
            return rows
        log = self.assert_build_stops_and_keeps_published(patch_rows=nudge)
        self.assertIn("J3 raw group", log)

    def test_j3_gate_stops_on_row_moved_between_raw_groups(self):
        real = etl._long_rows

        def relabel(df, coverage, resolve):
            rows = real(df, coverage, resolve)
            rows[0] = dict(rows[0], service_agency_acronym="NOT_A_RAW_GROUP")
            return rows
        log = self.assert_build_stops_and_keeps_published(patch_rows=relabel)
        self.assertIn("J3 raw group", log)

    def test_summary_conflict_stops_before_publish(self):
        df = self.df.copy()
        idx = df.index[df["source_file"] == "MISO_OP-5.json"]
        self.assertGreater(len(idx), 0)
        df.loc[idx[0], "service_agency_acronym"] = "OSW"
        log = self.assert_build_stops_and_keeps_published(df=df)
        self.assertIn("named summary source", log)

    def test_raw_labels_preserved(self):
        raw = {r.record_id: r.service_agency_acronym
               for r in self.df.itertuples(index=False)}
        diff = [r["record_id"] for r in read_csv("fact_budget_long.csv")
                if r["service_agency_acronym"] != raw[r["record_id"]]]
        self.assertEqual(diff, [])


if __name__ == "__main__":
    unittest.main()
