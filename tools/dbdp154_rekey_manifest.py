"""DBDP-154 step 1: re-key data/source_manifest.json by submission year + path.

Implements Peter's approval c11151 ("re-key all 188 manifest entries by
submission year plus path, prove the replay and the eight FY27 SOCOM record
IDs unchanged, then register the five recovered FY26 links as a second
step"), on Dot's design notes c11137/c11142 and build assignment c11157.

The legacy manifest was keyed by file basename. Each entry now lives under
the canonical key ``"<budget_year>:<path>"``, where path is the file's
location relative to the ETL data root in the PR #34 replay layout (PB27 at
the root, PB26 under ``FY2026/``). Two fields are added to every entry and
nothing else changes:

  path         the canonical relative path (identity, with budget_year)
  source_file  the legacy basename key, kept as the record-lineage name that
               record_id, data_vintage and every other per-record join use;
               so no record_id, no output and no registered decision moves

SHA-256 stays integrity evidence, not identity (Dot c11137).

Where each path comes from, checked rather than guessed:
  * the 175 archived inputs: data/source_archive/inventory.json, exactly;
  * every PB26 entry: the "local path ..." its provenance note recorded at
    download (DBDP-101); for the 91 PB26 entries in the inventory the note
    must equal the inventory path;
  * the nine PB27 entries outside the archive (aggregate volumes, all
    overlap-skipped): FY27_OUTSIDE_ARCHIVE below, the layout the download
    scripts write and the one in Peter's FY2027_Budget_JSON folder (checked
    against its OneDrive listing on 2026-12-22).

DBDP-173 (step 2) registers the five recovered FY26 links on top of the
re-key. ``check()`` with no registrations is the step-1 rule and refuses any
added entry. ``check(registrations=REGISTRATIONS)`` splits the committed file
into the step-1 re-key, which must still pass every step-1 check, and the
registered additions, each of which must match the exact row Peter approved
(path, SHA-256, budget year), the reviewed plan's URL and the pinned facts in
REGISTRATIONS. The 175-file inventory and its registry pin are never changed.

Usage:
    python tools/dbdp154_rekey_manifest.py --legacy OLD.json --write
    python tools/dbdp154_rekey_manifest.py --check     # committed file is a
                                                        # faithful re-key plus
                                                        # the approved additions
"""
import argparse
import hashlib
import json
import posixpath
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "data" / "source_manifest.json"
INVENTORY = ROOT / "data" / "source_archive" / "inventory.json"
CAPTURE_PLANS = ROOT / "data" / "source_archive" / "capture_plans"

# DBDP-173: each registration names its reviewed plan, the merged approval of
# the exact bytes (pinned by SHA-256, so a later edit to the approval cannot
# widen what is registered), and the facts the approval does not carry.
REGISTRATIONS = (
    {
        "ticket": "DBDP-173",
        "plan": "fy2026_recovered_links.json",
        "approval": "approvals/fy2026-recovered-links.json",
        "approval_sha256": "559bac919f1101f4a1bebc017702b812d6ea5f0fdbc84426c28abfb605e5afa4",
        # operator-attested-same-day download day, from the capture-manual
        # ledger Peter recorded (DBDP-173 c11236)
        "acquisition_date": "2026-12-30",
        "ingest_status": {
            "FY2026/01_Operation_and_Maintenance/O_M_VOL_1_PART_1/O-1_Summary_(Part_1).json": "overlap-skipped",
            "FY2026/01_Operation_and_Maintenance/O_M_VOL_1_PART_1/OP-32A_Summary_(Part_1).json": "overlap-skipped",
            "FY2026/01_Operation_and_Maintenance/O_M_VOL_1_PART_1/Overview_(Part_1).json": "overlap-skipped",
            "FY2026/01_Operation_and_Maintenance/O_M_VOL_1_PART_1/SOCOM_OP-5.json": "parsed",
            "FY2026/02_Procurement/PROC_DTRA_PB_2026.xml": "overlap-skipped",
        },
        # the FY27 entry owns SOCOM_OP-5.json, so the FY26 file gets its own
        # record-lineage name (DBDP-154 c11169, DBDP-173 description)
        "source_file": {
            "FY2026/01_Operation_and_Maintenance/O_M_VOL_1_PART_1/SOCOM_OP-5.json": "FY2026_SOCOM_OP-5.json",
        },
    },
)
REGISTERED_FIELDS = {"acquisition_date", "budget_year", "ingest_status",
                     "lifecycle_stage", "path", "provenance_note", "sha256",
                     "source_file", "source_url"}

FY27_OUTSIDE_ARCHIVE = {
    "O-1_Summary.json":       "01_Operation_and_Maintenance/Vol1_Part1/O-1_Summary.json",
    "OM_Volume1_Part1.json":  "01_Operation_and_Maintenance/Vol1_Part1/OM_Volume1_Part1.json",
    "OP-32A_Summary.json":    "01_Operation_and_Maintenance/Vol1_Part1/OP-32A_Summary.json",
    "Overview_Exhibit.json":  "01_Operation_and_Maintenance/Vol1_Part1/Overview_Exhibit.json",
    "Summary_by_Agency.json": "01_Operation_and_Maintenance/Vol1_Part1/Summary_by_Agency.json",
    "OM_Volume1_Part_2.json": "01_Operation_and_Maintenance/Vol1_Part2/OM_Volume1_Part_2.json",
    "Volume_2.json":          "01_Operation_and_Maintenance/Vol2/Volume_2.json",
    "PB_2027_PDW_VOL_1.xml":  "02_Procurement/Vol1/PB_2027_PDW_VOL_1.xml",
    "PB_2027_RDTE_VOL_5.xml": "03_RDT_and_E/Vol5/PB_2027_RDTE_VOL_5.xml",
}
LOCAL_PATH_RE = re.compile(r"local path (.+?\.(?:json|xml));")
ADDED_FIELDS = ("path", "source_file")


def manifest_key(budget_year, path):
    return f"{budget_year}:{path}"


def dump(doc):
    """The manifest's on-disk form: sorted keys, two-space indent, UTF-8."""
    return (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n").encode("utf-8")


def inventory_paths(inventory_path=INVENTORY):
    inv = json.loads(Path(inventory_path).read_bytes())
    return {posixpath.basename(f["path"]): f for f in inv["files"]}, inv


def derive_path(name, entry, archived):
    """Canonical relative path for one legacy entry (see module docstring)."""
    note = LOCAL_PATH_RE.search(entry.get("provenance_note", ""))
    noted = note.group(1) if note else None
    if name in archived:
        path = archived[name]["path"]
        if noted is not None and noted != path:
            raise ValueError(f"{name}: provenance path {noted} != inventory {path}")
        if archived[name]["sha256"] != entry["sha256"]:
            raise ValueError(f"{name}: sha256 differs from the inventory")
        return path
    if entry["budget_year"] == 2026:
        if noted is None:
            raise ValueError(f"{name}: PB26 entry records no local path")
        return noted
    if name in FY27_OUTSIDE_ARCHIVE:
        return FY27_OUTSIDE_ARCHIVE[name]
    raise ValueError(f"{name}: no recorded path for a PB27 entry outside the archive")


def rekey(legacy, inventory_path=INVENTORY):
    """Re-key a legacy {basename: entry} manifest. Every decision carries
    forward byte for byte; only path and source_file are added."""
    archived, _ = inventory_paths(inventory_path)
    out = {}
    for name, entry in legacy.items():
        if any(f in entry for f in ADDED_FIELDS):
            raise ValueError(f"{name}: already carries {ADDED_FIELDS}")
        path = derive_path(name, entry, archived)
        if posixpath.basename(path) != name:
            raise ValueError(f"{name}: path {path} ends in another name")
        key = manifest_key(entry["budget_year"], path)
        if key in out:
            raise ValueError(f"duplicate canonical key {key}")
        out[key] = dict(entry, path=path, source_file=name)
    return out


def legacy_projection(rekeyed):
    """The {source_file: entry} manifest the re-key came from: drop the two
    added fields and key by source_file. Byte-identical to the legacy file
    when serialised with dump()."""
    out = {}
    for key, entry in rekeyed.items():
        name = entry["source_file"]
        if name in out:
            raise ValueError(f"source_file {name} appears twice")
        out[name] = {k: v for k, v in entry.items() if k not in ADDED_FIELDS}
    return out


def expected_registrations(registrations=REGISTRATIONS, plans_dir=CAPTURE_PLANS,
                           inventory_path=INVENTORY):
    """{key: expected facts} for every approved registration, validated with
    the reviewed capture tool's own plan and approval readers."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import source_capture as cap
    pin = (Path(inventory_path).parent / "inventory.sha256").read_text(
        encoding="utf-8").split()[0]
    baseline = cap.load_inventory(Path(inventory_path), pin)
    out = {}
    for reg in registrations:
        plan_path = Path(plans_dir) / reg["plan"]
        approval_path = Path(plans_dir) / reg["approval"]
        plan_sha, plan_id, entries = cap.load_plan(plan_path, baseline)
        approval_sha, rows = cap.read_approval(approval_path, plan_id, plan_sha, entries)
        if approval_sha != reg["approval_sha256"]:
            raise ValueError(f"{reg['ticket']}: approval {reg['approval']} sha256 "
                             f"{approval_sha} is not the pinned {reg['approval_sha256']}")
        urls = {e["path"]: (e["url"], e["budget_year"]) for e in entries}
        if set(reg["ingest_status"]) != set(rows):
            raise ValueError(f"{reg['ticket']}: ingest decisions do not cover "
                             f"exactly the approved paths")
        for path, row in sorted(rows.items()):
            url, year = urls[path]
            key = manifest_key(year, path)
            if key in out:
                raise ValueError(f"{key} registered by two approvals")
            out[key] = {
                "acquisition_date": reg["acquisition_date"], "budget_year": year,
                "ingest_status": reg["ingest_status"][path],
                "lifecycle_stage": "Budget Request", "path": path,
                "sha256": row["sha256"],
                "source_file": reg.get("source_file", {}).get(path, posixpath.basename(path)),
                "source_url": url, "size_bytes": row["size_bytes"],
            }
    return out


def split_registered(doc, expected):
    """(step-1 re-key, registered additions) of a committed manifest."""
    base = {k: v for k, v in doc.items() if k not in expected}
    added = {k: v for k, v in doc.items() if k in expected}
    return base, added


def check_registrations(added, expected, base):
    """Problems with the registered additions (DBDP-173)."""
    problems = []
    for key in sorted(set(expected) - set(added)):
        problems.append(f"{key}: approved but not registered")
    names = {e["source_file"] for e in base.values()}
    paths = {e["path"].casefold() for e in base.values()}
    for key, entry in sorted(added.items()):
        want = expected[key]
        if set(entry) != REGISTERED_FIELDS:
            problems.append(f"{key}: fields {sorted(entry)} are not {sorted(REGISTERED_FIELDS)}")
        for field, value in want.items():
            if field != "size_bytes" and entry.get(field) != value:
                problems.append(f"{key}: {field} {entry.get(field)!r} is not the approved {value!r}")
        note = entry.get("provenance_note", "")
        for fact in (f"{want['size_bytes']} bytes", "operator-attested",
                     "approvals/fy2026-recovered-links.json"):
            if fact not in note:
                problems.append(f"{key}: provenance_note does not record {fact!r}")
        if entry.get("source_file") in names:
            problems.append(f"{key}: source_file {entry.get('source_file')!r} is "
                            f"already a step-1 lineage name")
        if entry.get("path", "").casefold() in paths:
            problems.append(f"{key}: path collides with a step-1 entry")
    return problems


def check(manifest_path=MANIFEST, inventory_path=INVENTORY, registrations=None):
    """Problems with the committed re-key; an empty list means it is exact.

    With no ``registrations`` this is the step-1 rule: every entry must be the
    re-key of the reviewed registry. With registrations (DBDP-173), the
    approved additions are checked against their approvals and everything
    else must still pass the step-1 rule unchanged."""
    raw = Path(manifest_path).read_bytes().replace(b"\r\n", b"\n")
    doc = json.loads(raw)
    _, inv = inventory_paths(inventory_path)
    problems = []
    base = doc
    if registrations:
        expected = expected_registrations(registrations, inventory_path=inventory_path)
        base, added = split_registered(doc, expected)
        problems += check_registrations(added, expected, base)
    legacy = legacy_projection(base)
    legacy_sha = hashlib.sha256(dump(legacy)).hexdigest()
    if legacy_sha != inv["source_manifest_sha256"]:
        problems.append(f"legacy projection sha256 {legacy_sha} is not the "
                        f"reviewed registry {inv['source_manifest_sha256']}")
    try:
        rebuilt = dump(rekey(legacy, inventory_path))
    except ValueError as exc:
        rebuilt = None
        problems.append(f"committed manifest is not a step-1 re-key: {exc}")
    if rebuilt is not None and rebuilt != dump(base):
        problems.append("committed manifest is not the re-key of its own "
                        "legacy projection")
    if dump(doc) != raw:
        problems.append("committed manifest is not in canonical form")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--legacy", type=Path, help="legacy basename-keyed manifest")
    ap.add_argument("--write", action="store_true",
                    help="write the re-keyed manifest to data/source_manifest.json")
    ap.add_argument("--check", action="store_true",
                    help="verify the committed manifest is an exact re-key")
    args = ap.parse_args(argv)
    if args.check:
        problems = check(registrations=REGISTRATIONS)
        for p in problems:
            print(f"[FAIL] {p}")
        if not problems:
            print("PASS: 188-entry re-key reproduces the reviewed registry "
                  "byte for byte; "
                  f"{len(expected_registrations())} approved registration(s) "
                  "match their approvals")
        return 1 if problems else 0
    if not args.legacy:
        ap.error("--legacy is required unless --check")
    legacy = json.loads(args.legacy.read_bytes())
    out = rekey(legacy)
    if dump(legacy_projection(out)) != args.legacy.read_bytes().replace(b"\r\n", b"\n"):
        print("[FAIL] re-key does not project back to the legacy bytes")
        return 1
    if args.write:
        MANIFEST.write_bytes(dump(out))
        print(f"wrote {len(out)} entries to {MANIFEST.relative_to(ROOT)}")
    else:
        sys.stdout.write(dump(out).decode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
