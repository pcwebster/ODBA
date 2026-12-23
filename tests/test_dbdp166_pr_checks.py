"""The PR preflight must never mistake missing selected inputs for a pass."""
from pathlib import Path
import tempfile
import unittest
from tools import run_pr_checks as runner


class FixtureGateTests(unittest.TestCase):
    def test_fixture_gate_positive_and_missing_negative(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (*runner.REQUIRED, *(f"tests/{x}" for x in runner.MODULES), runner.COVERAGE):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture", encoding="utf-8")
            runner.preflight(root)
            selected = root / "output/fact_budget_line_items.parquet"
            selected.unlink()
            with self.assertRaisesRegex(ValueError, "BLOCKED.*fact_budget_line_items"):
                runner.preflight(root)
            selected.touch()
            with self.assertRaisesRegex(ValueError, "BLOCKED.*fact_budget_line_items"):
                runner.preflight(root)
