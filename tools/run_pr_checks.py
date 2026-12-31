"""DBDP-166 public-only fast PR regression runner (no source replay)."""
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
# Deliberate, tracked fixtures: no downloaded source originals or private archive.
REQUIRED = (
    "requirements.in", "requirements.txt", "Run-ETL.ps1", "Run-Query.ps1",
    "data/source_manifest.json", "data/cost_coverage.json",
    "data/dim_agency_map.json", "data/fy25_anchor_calibration.json",
    "data/o1/op5_o1_crosswalk.csv",
    "data/o1/pb2026_candidate/detail_candidate.csv",
    "data/o1/pb2027_candidate/detail_candidate.csv",
    "data/source_archive/inventory.json", "data/source_archive/inventory.sha256",
    "data/source_archive/capture_plans/fy2026_recovered_links.json",
    "data/source_archive/capture_plans/approvals/fy2026-recovered-links.json",
    "output/fact_budget_line_items.parquet", "output/ODBA_FY2027_Budget_Report.xlsx",
    "output/op5_o1_activity.csv", "output/op32_line_code.csv",
    "output/consumption/fact_budget_long.csv", "output/consumption/dim_agency.csv",
    "output/consumption/dim_budget_cycle.csv", "output/consumption/dim_program_hierarchy.csv",
    "output/consumption/consumption_schema.json",
)
MODULES = (
    "test_dependency_lock.py",
    "test_dbdp97_110_111_query_hardening.py",
    "test_dbdp121_agency.py",
    "test_dbdp143_op5_o1.py",
    "test_dbdp147_source_archive.py",
    "test_dbdp152_additivity.py",
    "test_dbdp154_manifest_rekey.py",
    "test_dbdp160_seam_contract.py",
    "test_dbdp179_seam_profiles.py",
    "test_dbdp167_windows_replay.py",
    "test_dbdp168_workbook_line_endings.py",
    "test_dbdp175_capture_redirects.py",
    "test_dbdp166_pr_checks.py",
)
COVERAGE = "tests/test_coverage_bypass_regressions.py"


def preflight(root):
    selected = (*REQUIRED, *(f"tests/{name}" for name in MODULES), COVERAGE)
    missing = [name for name in selected
               if (root / name).is_symlink() or not (root / name).is_file()
               or not (root / name).stat().st_size]
    if missing:
        raise ValueError("BLOCKED: missing, empty or linked selected fixtures/tests: " + ", ".join(missing))


def load_selected(root):
    suite = unittest.TestSuite()
    loader = unittest.TestLoader()
    for name in MODULES:
        # Exact filename selection, not full discovery; empty discovery is a failure.
        module = loader.discover(str(root / "tests"), pattern=name)
        if not module.countTestCases():
            raise ValueError("BLOCKED: selected suite contains no tests: " + name)
        print(f"SELECTED {name}: {module.countTestCases()} tests", flush=True)
        suite.addTests(module)
    return suite


def main():
    try:
        preflight(ROOT)
        # Explicit direct invocation: the coverage script runs cases in main(),
        # not in unittest.TestCase. Never treat unittest discovery as evidence.
        print("RUN direct coverage-bypass regressions", flush=True)
        coverage = subprocess.run([sys.executable, str(ROOT / COVERAGE)], cwd=ROOT,
                                  capture_output=True, text=True, check=False)
        print(coverage.stdout, end="")
        print(coverage.stderr, end="", file=sys.stderr)
        if coverage.returncode or "All 6 coverage-guard regressions hold." not in coverage.stdout:
            print("FAIL/BLOCKED: direct coverage suite did not prove all six cases", file=sys.stderr)
            return 1
        sys.path.insert(0, str(ROOT))
        result = unittest.TextTestRunner(verbosity=2).run(load_selected(ROOT))
        unexpected_skips = len(result.skipped)
        failed = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
        passed = result.testsRun - failed - unexpected_skips - len(result.expectedFailures)
        print(f"Selected unit tests: {passed} PASS, {failed} FAIL, "
              f"{unexpected_skips} SKIP, {len(result.expectedFailures)} expected failures")
        # Chosen fixtures and dependencies are available on Linux. Any skip
        # or expected failure here is BLOCKED rather than a green check.
        return int(not result.wasSuccessful() or bool(unexpected_skips or result.expectedFailures)
                   or not result.testsRun)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
