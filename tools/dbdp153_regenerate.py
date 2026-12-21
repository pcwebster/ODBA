"""DBDP-153: retype the O&M file-level records in the published outputs.

The fix lives in etl_budget.parse_json_metadata(): a raw-source ETL run types
each O&M file-level record as the exhibit its source names. Where those
sources are not present (a cloud checkout), this applies the same change to
the published wide table and rewrites every surface it touches, the same way
tools/dbdp143_regenerate.py re-runs the OP-5 fill:

    python tools/dbdp153_regenerate.py      # parquet, companion, consumption
    python query_budget.py                  # then the workbook

Steps: return the table to its pre-fill state (op5_o1.restore), take the
OP-5 records that carry no amount (the DBDP-143 metadata_record set), require
each to be one of the 20 pinned records in tools/dbdp153_source_check.py with
its raw-Name record_id, set exhibit_type to the pinned source exhibit, re-run
the DBDP-143 fill, and run both post-run checks. It changes no record_id, no
label and no amount. A second run is a byte-identical re-run.
"""
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
import etl_budget as etl  # noqa: E402
import op5_o1  # noqa: E402
from dbdp153_source_check import PINNED  # noqa: E402


def retype(df):
    """Return (df with the file-level records retyped, number retyped)."""
    out = df.copy()
    pinned = {(by, sf, rid): ex for by, sf, rid, ex in PINNED}
    cost = [c for c in etl.COLUMNS if c.startswith("cost_") and c != "cost_units"]
    op5 = out.index[(out["exhibit_type"] == op5_o1.EXHIBIT)
                    & out[cost].isna().all(axis=1)]
    for i in op5:
        key = (int(out.at[i, "budget_year"]), out.at[i, "source_file"],
               out.at[i, "record_id"])
        if key not in pinned:
            sys.exit(f"[FATAL] DBDP-153: OP-5 record with no amount is not one "
                     f"of the 20 pinned file-level records: {key}")
        if out.at[i, "record_id"] != etl.make_id(out.at[i, "source_file"],
                                                 out.at[i, "line_item_title"], 0):
            sys.exit(f"[FATAL] DBDP-153: {key} record_id is not the raw-Name key")
        if out.at[i, "line_item_title"].strip() != pinned[key]:
            sys.exit(f"[FATAL] DBDP-153: {key} label {out.at[i, 'line_item_title']!r} "
                     f"does not name {pinned[key]!r}")
        out.at[i, "exhibit_type"] = pinned[key]
    return out, len(op5)


def main(output_dir=None):
    out_dir = Path(output_dir) if output_dir else etl.OUTPUT_DIR
    parquet = out_dir / etl.OUTPUT_FILE.name
    companion_path = out_dir / op5_o1.FILENAME
    df = pd.read_parquet(parquet)
    if companion_path.exists():
        df = op5_o1.restore(df, companion_path)
    df, n = retype(df)
    try:
        filled, companion, summary = op5_o1.enrich(df)
    except op5_o1.CrosswalkError as exc:
        sys.exit(f"[FATAL] DBDP-143 O-1 crosswalk: {exc}")
    problems = op5_o1.check(df, filled, companion)
    problems += etl.check_om_file_level(filled, companion)
    bad_types = set(filled["exhibit_type"]) - etl.VALID_EXHIBIT_TYPES
    if bad_types:
        problems.append(f"unexpected exhibit_type values {sorted(bad_types)}")
    if problems:
        sys.exit("[FAIL] DBDP-153: " + "; ".join(problems))
    filled.to_parquet(parquet, index=False)
    op5_o1.write_companion(companion_path, companion)
    etl.build_consumption_set(
        filled, etl.load_source_manifest(), etl.load_cost_coverage(),
        out_dir=out_dir / etl.CONSUMPTION_DIR.name,
        op5_status=op5_o1.statuses_from_rows(companion))
    print(f"retyped this run: {n}; file-level records now: "
          f"{int(filled['exhibit_type'].isin(etl.OM_FILE_LEVEL_EXHIBITS).sum())}")
    for (by, status), k in summary["counts"].items():
        print(f"{by} {status}: {k}")
    print(f"companion rows: {len(companion)}")
    return summary


if __name__ == "__main__":
    main()
