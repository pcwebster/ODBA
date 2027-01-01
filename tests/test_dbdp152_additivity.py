"""DBDP-152: raw facts retained; fixed BY26 OP-5 source groups counted once."""
from pathlib import Path
from decimal import Decimal
from collections import Counter
import csv
import copy
import unittest

import etl_budget as etl
import query

ROOT = Path(__file__).resolve().parents[1]
FACT = ROOT / "output/consumption/fact_budget_long.csv"
EXCLUDED = {"2e88d384c3de75920116", "3c701b7f8242e358313d",
            "1877c322d5e853e98ef1", "5fdbefef7b79693042ca",
            "ab60d9acd21f0024ffb6", "f171c47616f417ffdd31"}


class AdditivityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with FACT.open(encoding="utf-8", newline="") as fh:
            cls.facts = list(csv.DictReader(fh))

    def test_exact_ids_and_two_lanes(self):
        excluded = [r for r in self.facts if r["is_additive"] == "0"]
        self.assertEqual(len(self.facts), 4385 + 8)   # DBDP-173 FY26 SOCOM requests
        self.assertEqual(Counter(r["record_id"] for r in excluded),
                         Counter({i: 2 for i in EXCLUDED}))
        self.assertTrue(all(r["budget_year"] == "2026" for r in excluded))
        self.assertEqual(Counter((r["funding_fy"], r["amount_basis"]) for r in excluded),
                         Counter({("2025", "estimate"): 6, ("2026", "request"): 6}))
        self.assertTrue(all(r["is_additive"] in {"0", "1"} for r in self.facts))

    def test_raw_and_reconciled_controls(self):
        for fy, basis, raw, counted, excluded in (
            ("2025", "estimate", "100275.664", "97394.082", "2881.582"),
            # DBDP-173 adds the eight FY26 SOCOM requests, $9,872.656M,
            # all additive; nothing else in either lane moves.
            ("2026", "request", "109976.607", "106787.385", "3189.222"),
        ):
            rows = [r for r in self.facts if r["budget_year"] == "2026"
                    and r["funding_fy"] == fy and r["amount_basis"] == basis]
            summed = lambda rr: sum(Decimal(r["amount_musd"]) for r in rr)
            self.assertEqual(summed(rows), Decimal(raw))
            self.assertEqual(summed(r for r in rows if r["is_additive"] == "1"), Decimal(counted))
            self.assertEqual(summed(r for r in rows if r["is_additive"] == "0"), Decimal(excluded))
            cyber = [r for r in rows if r["agency_code"] == "CYBERCOM"
                     and r["record_id"] in {"445e9f94fdbc9f7ee8ed", "c70cda03fc5fec3b2cd2"}
                     and r["is_additive"] == "1"]
            self.assertEqual(summed(cyber), Decimal("1629.518" if fy == "2025" else "1614.668"))
        self.assertTrue(all(r["is_additive"] == "1" for r in self.facts
                            if r["budget_year"] == "2027"))

    def test_group_validation_and_unchanged_raw_values(self):
        rows = copy.deepcopy(self.facts)
        original = [{k: v for k, v in r.items() if k != "is_additive"} for r in rows]
        etl.classify_additivity(rows, require_all=True)
        self.assertEqual(original, [{k: v for k, v in r.items() if k != "is_additive"} for r in rows])

    def test_mutations_fail_closed(self):
        index = next(i for i, r in enumerate(self.facts)
                     if r["record_id"] == "03d7e52fffccd3922edf" and r["funding_fy"] == "2025")
        for field, value in (("amount_musd", "0.000001"), ("agency_code", "NONAGENCY"),
                             ("record_id", "changed"), ("amount_basis", "request"),
                             ("source_file", "moved.json")):
            with self.subTest(field=field):
                rows = copy.deepcopy(self.facts)
                rows[index][field] = value
                with self.assertRaisesRegex(ValueError, "DBDP-152"):
                    etl.classify_additivity(rows, require_all=True)
        for rows in (self.facts[:index] + self.facts[index+1:], self.facts + [self.facts[index]], []):
            with self.assertRaisesRegex(ValueError, "DBDP-152"):
                etl.classify_additivity(copy.deepcopy(rows), require_all=True)

    def test_raw_query_and_additive_view(self):
        with query.connect() as con:
            raw = con.execute("SELECT record_id FROM budget").fetchall()
            additive = con.execute("SELECT record_id FROM budget_additive").fetchall()
            self.assertEqual(len(raw), 1414 + 8)        # DBDP-173 FY26 SOCOM
            self.assertEqual(len(additive), 1408 + 8)
            self.assertEqual({x[0] for x in raw} - {x[0] for x in additive}, EXCLUDED)
            for col, expected in (("cost_fy2025", "2881.582"), ("cost_fy2026", "3189.222")):
                a = con.execute("SELECT round(sum(" + col + "),3) FROM budget WHERE budget_year=2026").fetchone()[0]
                b = con.execute("SELECT round(sum(" + col + "),3) FROM budget_additive WHERE budget_year=2026").fetchone()[0]
                self.assertEqual(round(a-b, 3), float(expected))
            self.assertEqual(con.execute("SELECT count(*) FROM budget_additive WHERE budget_year=2027").fetchone(),
                             con.execute("SELECT count(*) FROM budget WHERE budget_year=2027").fetchone())


if __name__ == "__main__":
    unittest.main()
