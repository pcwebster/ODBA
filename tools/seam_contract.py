"""Offline public ODBA v1 release handoff. See SEAM_CONTRACT.md."""
import argparse
import csv
import hashlib
import importlib.metadata
import json
import platform
import re
import subprocess
import sys
import zlib
from pathlib import Path

if __package__:
    from . import dbdp154_rekey_manifest as rekey
    from .verify_source_archive import load_inventory, list_regular_files, require_directory, unique_json_object
else:
    import dbdp154_rekey_manifest as rekey
    from verify_source_archive import load_inventory, list_regular_files, require_directory, unique_json_object

SCHEMA = "odba/seam-contract/1"
REFERENCE_PYTHON = "3.13.5"
INVENTORY = "data/source_archive/inventory.json"
REGISTRY = "data/source_manifest.json"
LOCK = "requirements.txt"
ENGINE_FILES = {"etl_budget.py", "query_budget.py", "op5_o1.py", "op32_codes.py", LOCK}
OUTPUTS = {
    "output/fact_budget_line_items.parquet",
    "output/ODBA_FY2027_Budget_Report.xlsx",
    "output/op5_o1_activity.csv",
    "output/op32_line_code.csv",
    "output/consumption/consumption_schema.json",
    *("output/consumption/" + name + ".csv" for name in
      ("dim_agency", "dim_budget_cycle", "dim_program_hierarchy", "fact_budget_long")),
}
SOURCE_FOLDERS = {
    "01_Operation_and_Maintenance", "02_Procurement", "03_RDT_and_E",
    "06_Defense_Working_Capital_Fund", "09_Defense_Health_Program",
    "09_Military_Health_System",
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def fingerprint(raw):
    return {"sha256": digest(raw), "size_bytes": len(raw)}


def encode(doc):
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")


def read_json(raw):
    return json.loads(raw, object_pairs_hook=unique_json_object)


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])


def safe_path(root, name):
    parts = name.split("/")
    if any(not p or p in (".", "..") or "\\" in p or ":" in p for p in parts):
        raise ValueError(f"unsafe path {name!r}")
    require_directory(root)
    for part in parts[:-1]:
        root = root / part
        require_directory(root)
    path = root / parts[-1]
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or nonregular file: {name}")
    return path


def make_spec(repo, commit):
    """Obtain expected hashes from immutable git objects, not run outputs."""
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("full engine commit SHA required")
    if git(repo, "rev-parse", commit + "^{commit}").decode().strip() != commit:
        raise ValueError("not an exact commit")
    files = git(repo, "ls-tree", "-r", "--name-only", "-z", commit).decode().split("\0")
    inputs = ENGINE_FILES | {p for p in files if p.startswith("data/")}
    actual_outputs = {p for p in files if p.startswith("output/")}
    if actual_outputs != OUTPUTS or not inputs <= set(files):
        raise ValueError("release input/output set violates contract v1")
    def blob(path):
        return git(repo, "show", f"{commit}:{path}")
    source = read_json(blob(INVENTORY))
    # The historical registry identifies the recovery gate, not the active registry.
    return {
        "schema": SCHEMA, "engine_commit": commit,
        "reference_python": REFERENCE_PYTHON,
        "inventory_registry_commit": source["source_manifest_commit"],
        "inventory_registry_sha256": source["source_manifest_sha256"],
        "tracked_inputs": {p: fingerprint(blob(p)) for p in sorted(inputs)},
        "outputs": {p: fingerprint(blob(p)) for p in sorted(OUTPUTS)},
        "consumption_schema": read_json(blob("output/consumption/consumption_schema.json"))["_schema"],
    }


def load_spec(path, expected_digest):
    raw = path.read_bytes()
    if digest(raw) != expected_digest:
        raise ValueError("release spec SHA-256 differs from trusted pin")
    spec = read_json(raw)
    if (spec["schema"] != SCHEMA or spec["reference_python"] != REFERENCE_PYTHON
            or not re.fullmatch("[0-9a-f]{40}", spec["engine_commit"])
            or set(spec["outputs"]) != OUTPUTS
            or not ENGINE_FILES | {INVENTORY, REGISTRY} <= set(spec["tracked_inputs"])):
        raise ValueError("invalid release spec or unsupported contract")
    for fingerprints in (spec["tracked_inputs"], spec["outputs"]):
        for entry in fingerprints.values():
            if (type(entry["size_bytes"]) is not int or entry["size_bytes"] < 0
                    or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])):
                raise ValueError("invalid size or digest in release spec")
    for path in spec["tracked_inputs"]:
        if path not in ENGINE_FILES and not path.startswith("data/"):
            raise ValueError(f"unexpected tracked input: {path}")
    return spec


def verify_pins(root, pins):
    for name, expected in pins.items():
        if fingerprint(safe_path(root, name).read_bytes()) != expected:
            raise ValueError(f"size or SHA-256 mismatch: {name}")


def verify_inputs(root, spec, *, clean=True):
    verify_pins(root, spec["tracked_inputs"])
    inventory_path = safe_path(root, INVENTORY)
    inventory = read_json(inventory_path.read_bytes())
    if (inventory["source_manifest_commit"] != spec["inventory_registry_commit"]
            or inventory["source_manifest_sha256"] != spec["inventory_registry_sha256"]):
        raise ValueError("historical registry pin mismatch")
    expected = load_inventory(inventory_path, spec["tracked_inputs"][INVENTORY]["sha256"])
    # Validate the active registry against the historical gate. For phase-one
    # rekey only, also prove the lossless projection and canonical reconstruction.
    registry = read_json(safe_path(root, REGISTRY).read_bytes())
    problems = rekey.check(safe_path(root, REGISTRY), inventory_path)
    if problems:
        raise ValueError("; ".join(problems))
    required = {row["path"]: row["sha256"] for row in registry.values()
                if row["ingest_status"] in {"parsed", "control-only"}}
    if required != {key: value[0] for key, value in expected.items()}:
        raise ValueError("active required source mappings differ from inventory")
    found = set()
    for year_root in ("", "FY2026"):
        base = root / year_root
        if base.exists() or base.is_symlink():
            require_directory(base)
        for folder in SOURCE_FOLDERS:
            directory = base / folder
            if directory.exists() or directory.is_symlink():
                found.update((directory / name).relative_to(root).as_posix()
                             for name in list_regular_files(directory))
    if found != set(expected):
        raise ValueError(f"source set mismatch: missing={sorted(set(expected)-found)}; extra={sorted(found-set(expected))}")
    verify_pins(root, {name: {"sha256": sha, "size_bytes": size}
                       for name, (sha, size) in expected.items()})
    output = root / "output"
    if clean and (output.exists() or output.is_symlink()) and list_regular_files(output):
        raise ValueError("output directory must start empty, including companion CSVs")
    return len(expected)


def verify_outputs(root, spec):
    found = {"output/" + name for name in list_regular_files(root / "output")}
    if found != OUTPUTS:
        raise ValueError(f"output set mismatch: missing={sorted(OUTPUTS-found)}; extra={sorted(found-OUTPUTS)}")
    verify_pins(root, spec["outputs"])
    schema = read_json(safe_path(root, "output/consumption/consumption_schema.json").read_bytes())
    expected_tables = {Path(p).name for p in OUTPUTS if p.startswith("output/consumption/") and p.endswith(".csv")}
    if schema["_schema"] != spec["consumption_schema"] or set(schema["tables"]) != expected_tables:
        raise ValueError("consumption schema mismatch")
    for name, table in schema["tables"].items():
        with safe_path(root, "output/consumption/" + name).open(encoding="utf-8", newline="") as stream:
            if next(csv.reader(stream), None) != list(table["columns"]):
                raise ValueError(f"consumption header mismatch: {name}")


def run(root, spec, spec_sha, receipt):
    if platform.system() != "Linux" or platform.python_implementation() != "CPython" or platform.python_version() != REFERENCE_PYTHON:
        raise ValueError("reference run requires Linux CPython " + REFERENCE_PYTHON)
    if receipt.resolve().is_relative_to(root.resolve()) or receipt.exists() or receipt.is_symlink():
        raise ValueError("use a new receipt path outside the staged repository")
    verify_inputs(root, spec)
    for name in ("etl_budget.py", "query_budget.py"):
        subprocess.run([sys.executable, name], cwd=root, check=True)
    verify_outputs(root, spec)
    verify_inputs(root, spec, clean=False)
    result = {
        "release_spec_sha256": spec_sha, "engine_commit": spec["engine_commit"],
        "status": "PASS", "runtime": {"python": platform.python_version(),
        "platform": platform.platform(), "zlib": zlib.ZLIB_RUNTIME_VERSION,
        "resolved_versions": sorted({(d.metadata["Name"], d.version) for d in importlib.metadata.distributions()})},
        "lock_sha256": spec["tracked_inputs"][LOCK]["sha256"],
        "inventory_sha256": spec["tracked_inputs"][INVENTORY]["sha256"],
        "registry_sha256": spec["tracked_inputs"][REGISTRY]["sha256"],
        "inventory_registry_commit": spec["inventory_registry_commit"],
        "inventory_registry_sha256": spec["inventory_registry_sha256"],
        "outputs": spec["outputs"],
    }
    with receipt.open("xb") as stream:
        stream.write(encode(result))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("pin")
    create.add_argument("--repo", type=Path, required=True)
    create.add_argument("--commit", required=True)
    create.add_argument("--spec", type=Path, required=True)
    for command in ("preflight", "verify-outputs", "run"):
        p = commands.add_parser(command)
        p.add_argument("--root", type=Path, required=True)
        p.add_argument("--spec", type=Path, required=True)
        p.add_argument("--spec-sha256", required=True)
        if command == "run":
            p.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "pin":
            raw = encode(make_spec(args.repo, args.commit))
            with args.spec.open("xb") as stream:
                stream.write(raw)
            print("Record separately: release spec SHA-256", digest(raw))
        else:
            spec = load_spec(args.spec, args.spec_sha256)
            if args.command == "preflight":
                verify_inputs(args.root, spec)
            elif args.command == "verify-outputs":
                verify_outputs(args.root, spec)
            else:
                run(args.root, spec, args.spec_sha256, args.receipt)
            print("PASS", args.command)
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
