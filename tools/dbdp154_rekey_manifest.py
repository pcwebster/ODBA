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

Usage:
    python tools/dbdp154_rekey_manifest.py --legacy OLD.json --write
    python tools/dbdp154_rekey_manifest.py --check     # committed file is a
                                                        # faithful re-key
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


def check(manifest_path=MANIFEST, inventory_path=INVENTORY):
    """Problems with the committed re-key; an empty list means it is exact."""
    raw = Path(manifest_path).read_bytes().replace(b"\r\n", b"\n")
    doc = json.loads(raw)
    _, inv = inventory_paths(inventory_path)
    problems = []
    legacy = legacy_projection(doc)
    legacy_sha = hashlib.sha256(dump(legacy)).hexdigest()
    if legacy_sha != inv["source_manifest_sha256"]:
        problems.append(f"legacy projection sha256 {legacy_sha} is not the "
                        f"reviewed registry {inv['source_manifest_sha256']}")
    if dump(rekey(legacy, inventory_path)) != raw:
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
        problems = check()
        for p in problems:
            print(f"[FAIL] {p}")
        if not problems:
            print("PASS: 188-entry re-key reproduces the reviewed registry "
                  "byte for byte")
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
