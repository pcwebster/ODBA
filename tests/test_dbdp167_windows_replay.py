"""DBDP-167: replay portability without changing Linux output bytes."""

import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import subprocess
import sys
import tempfile
import unittest

import etl_budget


class WindowsReplayTests(unittest.TestCase):
    def test_mixed_case_order_matches_posix_component_order(self):
        names = ["z/DWIA_OP-5.json", "z/DoWDE_OP-5.json",
                 "z/DPAA_OP-5.json", "z-a/Control.json"]
        expected = ["z/DPAA_OP-5.json", "z/DWIA_OP-5.json",
                    "z/DoWDE_OP-5.json", "z-a/Control.json"]
        for cls in (PurePosixPath, PureWindowsPath):
            root = cls("data")
            paths = [root / name for name in names]
            actual = sorted(paths, key=lambda p: etl_budget.source_file_order_key(p, root))
            self.assertEqual([p.relative_to(root).as_posix() for p in actual], expected)

    def test_cli_progress_survives_cp1252_and_reports_the_real_error(self):
        # No budget inputs, no outputs outside the fixture. The real entry
        # point must reach its no-records guard after writing the progress lines.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for module in ("etl_budget.py", "op32_codes.py", "op5_o1.py"):
                (repo / module).write_bytes((etl_budget.SCRIPT_DIR / module).read_bytes())
            (repo / "data").mkdir()
            (repo / "data/source_manifest.json").write_text("{}", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "etl_budget.py"], cwd=repo, capture_output=True,
                env={**os.environ, "PYTHONIOENCODING": "cp1252:strict"}, check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn(b"ODBA", proc.stdout)
            self.assertIn(b"Parsing XML files", proc.stdout)
            self.assertIn(b"No records parsed.", proc.stdout)
            self.assertNotIn(b"UnicodeEncodeError", proc.stderr)


if __name__ == "__main__":
    unittest.main()
