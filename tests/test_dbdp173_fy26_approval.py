"""DBDP-173: the committed approval of the five recovered FY26 files is valid.

Reads only tracked files: the 175-file inventory, the capture plan and the
approval. No download, ledger, staging folder or AWS.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import source_capture as cap  # noqa: E402

ARCHIVE = ROOT / "data" / "source_archive"
PLAN = ARCHIVE / "capture_plans" / "fy2026_recovered_links.json"
APPROVAL = ARCHIVE / "capture_plans" / "approvals" / "fy2026-recovered-links.json"


class FY26RecoveredApproval(unittest.TestCase):
    def test_approval_covers_every_plan_path_with_one_pinned_operator_download(self):
        pin = (ARCHIVE / "inventory.sha256").read_text(encoding="utf-8").split()[0]
        baseline = cap.load_inventory(ARCHIVE / "inventory.json", pin)
        plan_sha, plan_id, entries = cap.load_plan(PLAN, baseline, True)
        _, rows = cap.read_approval(APPROVAL, plan_id, plan_sha, entries)
        self.assertEqual(set(rows), {e["path"] for e in entries})
        self.assertEqual(len(rows), 5)
        for path, row in rows.items():
            with self.subTest(path):
                self.assertEqual(row["method"], "operator-browser")
                self.assertRegex(row["acquisition_sha256"], r"^[0-9a-f]{64}$")
        # The FY26 SOCOM OP-5 is approved under its own FY2026 path, not the FY27 file's.
        self.assertIn("FY2026/01_Operation_and_Maintenance/O_M_VOL_1_PART_1/SOCOM_OP-5.json", rows)


if __name__ == "__main__":
    unittest.main()
