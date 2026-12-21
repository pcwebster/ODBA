"""DBDP-153: check the 20 O&M file-level records against their original sources.

Peter's c11149 acceptance asks for a 20-of-20 match against the original
source files. For each of the 20 pinned records this:

  1. finds the original by its manifest name (FY2026_ prefix included) or by
     its original_filename under SOURCE_DIR (searched recursively),
  2. checks its SHA-256 against data/source_manifest.json,
  3. runs the live parser (etl_budget.parse_json_metadata) on a staged copy
     under a 01_Operation_and_Maintenance path, as the ETL would see it, and
  4. requires: GeneratedOutput.Type == "Exhibit"; the parsed exhibit_type
     equals the pinned type and the source's own Name (trimmed); record_id and
     line_item_title are unchanged from the pinned ID and the raw Name.

    python -I tools/dbdp153_source_check.py SOURCE_DIR [--only OP-8.json ...]

Prints one line per record and a final "N of 20" line; exits 1 unless every
record checked passes and, without --only, all 20 were found. Reads sources
only; writes nothing outside a temporary directory.
"""
import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import etl_budget as etl  # noqa: E402

# (budget_year, source_file, record_id, exhibit_type) — record IDs as
# published at ab58e5f (output/op5_o1_activity.csv, metadata_record rows).
PINNED = (
    (2026, "FY2026_ENV-30.json",          "bf20bfe5dda913920744", "ENV-30"),
    (2026, "FY2026_OP-31.json",           "26536114089f5391c831", "OP-31"),
    (2026, "FY2026_OP-34.json",           "fa3a4bd37fb53db6efd2", "OP-34"),
    (2026, "FY2026_OP-8.json",            "600258b0e506d0af0239", "OP-8"),
    (2026, "FY2026_PB-15.json",           "5a40157febba9bce691a", "PB-15"),
    (2026, "FY2026_PB-24.json",           "066c51a70e94f342d50c", "PB-24"),
    (2026, "FY2026_PB-28.json",           "3abb440eb6bce3cd5064", "PB-28"),
    (2026, "FY2026_PB-31Q.json",          "1b93570f9ab22826518d", "PB-31Q"),
    (2026, "FY2026_PB-61.json",           "312fa812de34ef70e954", "PB-61"),
    (2026, "FY2026_Service_Support.json", "f4d27ace431827a1046e", "SOF"),
    (2027, "ENV-30.json",                 "3b3c14993b1afabcc480", "ENV-30"),
    (2027, "OP-31.json",                  "cffab3ff1792d6d57b89", "OP-31"),
    (2027, "OP-34.json",                  "05afc239a24cef63ad00", "OP-34"),
    (2027, "OP-8.json",                   "c04ab623be43484235ab", "OP-8"),
    (2027, "PB-15.json",                  "5d0f048e171cc98f6079", "PB-15"),
    (2027, "PB-24.json",                  "d06261e471fe4855dbe8", "PB-24"),
    (2027, "PB-28.json",                  "61fa9ca301206c3aa33a", "PB-28"),
    (2027, "PB-31Q.json",                 "40b3af8547c1ea3b9c8e", "PB-31Q"),
    (2027, "PB-61.json",                  "f4cf8cbbead63fa8e2f7", "PB-61"),
    (2027, "Service_Support.json",        "c98aa70ce33cf5453dc1", "SOF"),
)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def find_original(source_dir, name, manifest_entry):
    """Every file under source_dir whose bytes match the manifest hash, found
    by manifest name or original_filename. Hash, not path, decides."""
    want = manifest_entry["sha256"]
    names = {name, manifest_entry.get("original_filename") or name}
    for cand in sorted(p for n in names for p in Path(source_dir).rglob(n)):
        if cand.is_file() and sha256(cand) == want:
            return cand
    return None


def check_one(path, source_file, record_id, exhibit_type, stage_dir):
    """Problems for one original (empty list = pass) and the parsed record."""
    problems = []
    with open(path, encoding="utf-8-sig") as fh:
        output = json.load(fh).get("GeneratedOutput", {})
    if output.get("Type") != "Exhibit":
        problems.append(f"GeneratedOutput.Type is {output.get('Type')!r}, not 'Exhibit'")
    raw = output.get("Name", "") or output.get("Description", "")
    if (output.get("Name") or "").strip() != exhibit_type:
        problems.append(f"source names {output.get('Name')!r}, pinned {exhibit_type!r}")
    staged = stage_dir / "01_Operation_and_Maintenance" / source_file
    staged.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, staged)
    recs = etl.parse_json_metadata(staged)
    if len(recs) != 1:
        return problems + [f"parser returned {len(recs)} records, expected 1"], None
    rec = recs[0]
    for field, want in (("record_id", record_id), ("exhibit_type", exhibit_type),
                        ("line_item_title", raw), ("source_file", source_file),
                        ("appropriation_type", "O&M")):
        if rec[field] != want:
            problems.append(f"{field} {rec[field]!r} != {want!r}")
    return problems, rec


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("source_dir")
    ap.add_argument("--only", nargs="*", default=None,
                    help="check only these source_file names")
    args = ap.parse_args(argv)
    if args.only is not None:
        # Fail closed on selectors (Dot, PR #43 round 1, item 2): an empty
        # --only, or any name that is not one of the 20, is an error.
        known = {p[1] for p in PINNED}
        unknown = sorted(set(args.only) - known)
        if not args.only or unknown:
            ap.error("--only needs one or more of the 20 pinned source_file "
                     f"names; unknown: {unknown or '(none given)'}")
    manifest = etl.load_source_manifest()
    todo = [p for p in PINNED if args.only is None or p[1] in args.only]
    passed, missing, failed = 0, [], []
    with tempfile.TemporaryDirectory() as tmp:
        for by, source_file, record_id, exhibit_type in todo:
            entry = manifest[source_file]
            path = find_original(args.source_dir, source_file, entry)
            if path is None:
                missing.append(source_file)
                print(f"  [MISS] {by} {source_file:<28} no file matching manifest "
                      f"sha256 {entry['sha256'][:16]}...")
                continue
            problems, _ = check_one(path, source_file, record_id, exhibit_type,
                                    Path(tmp) / str(by))
            if problems:
                failed.append(source_file)
                print(f"  [FAIL] {by} {source_file:<28} {'; '.join(problems)}")
            else:
                passed += 1
                print(f"  [PASS] {by} {source_file:<28} sha256 ok; {exhibit_type:<7} "
                      f"{record_id}")
    print(f"DBDP-153 source check: {passed} of {len(todo)} passed"
          + (f"; missing {len(missing)}" if missing else "")
          + (f"; failed {len(failed)}" if failed else ""))
    ok = passed == len(todo) and (args.only is not None or len(todo) == 20)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
