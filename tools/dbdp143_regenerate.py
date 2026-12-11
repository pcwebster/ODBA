"""DBDP-143: re-run the OP-5 fill from the published wide table.

The ETL fills the OP-5 budget-structure columns in etl_budget.main() from the
raw sources. Where those sources are not present (a cloud checkout), this
re-runs the same op5_o1.enrich() step on the published parquet and rewrites
every surface it touches:

    python tools/dbdp143_regenerate.py          # parquet, companion, consumption
    python query_budget.py                      # then the workbook

If output/op5_o1_activity.csv already exists, the published table is first
returned to its pre-fill state with op5_o1.restore(), so a second run is a
byte-identical re-run. It reads no raw source and changes no amount; the
post-run check and the consumption gates still apply and stop on failure.
A full raw-source ETL run must produce the same bytes (build acceptance).
"""
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import etl_budget as etl  # noqa: E402
import op5_o1  # noqa: E402


def main(output_dir=None):
    out_dir = Path(output_dir) if output_dir else etl.OUTPUT_DIR
    parquet = out_dir / etl.OUTPUT_FILE.name
    companion_path = out_dir / op5_o1.FILENAME
    df = pd.read_parquet(parquet)
    if companion_path.exists():
        df = op5_o1.restore(df, companion_path)
    try:
        filled, companion, summary = op5_o1.enrich(df)
    except op5_o1.CrosswalkError as exc:
        sys.exit(f"[FATAL] DBDP-143 O-1 crosswalk: {exc}")
    problems = op5_o1.check(df, filled, companion)
    if problems:
        sys.exit("[FAIL] DBDP-143 OP-5/O-1: " + "; ".join(problems))
    filled.to_parquet(parquet, index=False)
    op5_o1.write_companion(companion_path, companion)
    etl.build_consumption_set(
        filled, etl.load_source_manifest(), etl.load_cost_coverage(),
        out_dir=out_dir / etl.CONSUMPTION_DIR.name,
        op5_status={r["record_id"]: r["o1_match_status"] for r in companion})
    for (by, status), n in summary["counts"].items():
        print(f"{by} {status}: {n}")
    print(f"groups verified: {summary['groups_matched']} of {summary['groups']}")
    return summary


if __name__ == "__main__":
    main()
