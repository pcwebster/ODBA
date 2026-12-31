"""Offline public ODBA v1 / v1.1 release handoff. See SEAM_CONTRACT.md."""
import argparse
import csv
import hashlib
import importlib.metadata
import json
import platform
import re
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

if __package__:
    from . import dbdp154_rekey_manifest as rekey
    from .verify_source_archive import load_inventory, list_regular_files, require_directory, unique_json_object
else:
    import dbdp154_rekey_manifest as rekey
    from verify_source_archive import load_inventory, list_regular_files, require_directory, unique_json_object

SCHEMA = "odba/seam-contract/1"
SCHEMA_AUGMENTED = "odba/seam-contract/1.1"
FROZEN_PROFILE = "frozen-175"
AUGMENTED_PROFILE = "fy26-recovered-180"
FROZEN_INVENTORY_SHA256 = "2c7b8b77ca1f1407ca28ade8e3e167ef20ef4cc79047f778e9b242c17124f8b2"
REFERENCE_PYTHON = "3.13.5"
INVENTORY = "data/source_archive/inventory.json"
REGISTRY = "data/source_manifest.json"
CAPTURE_PLANS = "data/source_archive/capture_plans"
PLAN = CAPTURE_PLANS + "/fy2026_recovered_links.json"
APPROVAL = CAPTURE_PLANS + "/approvals/fy2026-recovered-links.json"
REGISTRATION_INPUTS = {INVENTORY, REGISTRY, PLAN, APPROVAL}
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


def registration_metadata(root, inventory_sha):
    """Derive approved additions from explicitly pinned staged inputs, using
    the same helper as registry migration. No stage module is imported.
    """
    if inventory_sha != FROZEN_INVENTORY_SHA256:
        raise ValueError("augmented profile must preserve the frozen inventory SHA-256")
    expected, approvals = rekey.registration_facts(
        rekey.REGISTRATIONS, inventory_path=safe_path(root, INVENTORY),
        inventory_sha256=inventory_sha,
        plan_path=safe_path(root, PLAN), approval_path=safe_path(root, APPROVAL))
    if (len(expected) != 5 or
            sum(row["ingest_status"] == "parsed" for row in expected.values()) != 1 or
            sum(row["ingest_status"] == "overlap-skipped" for row in expected.values()) != 4):
        raise ValueError("augmented profile requires exactly one parsed and four skipped additions")
    return {"profile": AUGMENTED_PROFILE, "registry_count": 193,
            "staged_source_count": 180, "required_mapping_count": 176,
            "approvals": approvals, "registered_entries": expected}


def make_spec(repo, commit, profile=FROZEN_PROFILE):
    """Obtain expected hashes from immutable git objects, not run outputs."""
    if profile not in {FROZEN_PROFILE, AUGMENTED_PROFILE}:
        raise ValueError("unsupported release profile")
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
    spec = {
        "schema": SCHEMA, "engine_commit": commit,
        "reference_python": REFERENCE_PYTHON,
        "inventory_registry_commit": source["source_manifest_commit"],
        "inventory_registry_sha256": source["source_manifest_sha256"],
        "tracked_inputs": {p: fingerprint(blob(p)) for p in sorted(inputs)},
        "outputs": {p: fingerprint(blob(p)) for p in sorted(OUTPUTS)},
        "consumption_schema": read_json(blob("output/consumption/consumption_schema.json"))["_schema"],
    }

    if profile == AUGMENTED_PROFILE:
        if not REGISTRATION_INPUTS <= inputs:
            raise ValueError("selected commit lacks required registration inputs")
        # Read these four files from immutable Git blobs, not a checkout
        # or the verifier's own inventory. The same stage validator is used.
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            for name in REGISTRATION_INPUTS:
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(blob(name))
            spec["schema"] = SCHEMA_AUGMENTED
            spec["registration"] = registration_metadata(
                stage, spec["tracked_inputs"][INVENTORY]["sha256"])
            verify_registry(stage, spec)
    return spec


def load_spec(path, expected_digest):
    raw = path.read_bytes()
    if digest(raw) != expected_digest:
        raise ValueError("release spec SHA-256 differs from trusted pin")
    spec = read_json(raw)
    if (spec["schema"] not in {SCHEMA, SCHEMA_AUGMENTED} or spec["reference_python"] != REFERENCE_PYTHON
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
    if spec["schema"] == SCHEMA_AUGMENTED:
        reg = spec["registration"]
        if (not REGISTRATION_INPUTS <= set(spec["tracked_inputs"])
                or reg["profile"] != AUGMENTED_PROFILE
                or reg["registry_count"] != 193
                or reg["staged_source_count"] != 180
                or reg["required_mapping_count"] != 176
                or spec["tracked_inputs"][INVENTORY]["sha256"] != FROZEN_INVENTORY_SHA256):
            raise ValueError("invalid augmented release profile")
    elif "registration" in spec:
        raise ValueError("v1 spec cannot carry an augmented registration")
    return spec


def verify_pins(root, pins):
    for name, expected in pins.items():
        if fingerprint(safe_path(root, name).read_bytes()) != expected:
            raise ValueError(f"size or SHA-256 mismatch: {name}")


def verify_registry(root, spec):
    """Validate active registry/projection and return exact physical pins."""
    inventory_path = safe_path(root, INVENTORY)
    inventory = read_json(inventory_path.read_bytes())
    if (inventory["source_manifest_commit"] != spec["inventory_registry_commit"]
            or inventory["source_manifest_sha256"] != spec["inventory_registry_sha256"]):
        raise ValueError("historical registry pin mismatch")
    inventory_sha = spec["tracked_inputs"][INVENTORY]["sha256"]
    expected = load_inventory(inventory_path, inventory_sha)
    registry_path = safe_path(root, REGISTRY)
    registry = read_json(registry_path.read_bytes())
    required = {key: value[0] for key, value in expected.items()}
    if spec["schema"] == SCHEMA_AUGMENTED:
        metadata = registration_metadata(root, inventory_sha)
        if metadata != spec["registration"]:
            raise ValueError("staged approved registration differs from release spec")
        additions = metadata["registered_entries"]
        problems = rekey.check_projection(registry_path, inventory_path, additions)
        if len(registry) != metadata["registry_count"]:
            raise ValueError("augmented registry count mismatch")
        for row in additions.values():
            path, sha, size = row["path"], row["sha256"], row["size_bytes"]
            if path in expected:
                raise ValueError("approved addition collides with historical inventory")
            expected[path] = sha, size
            if row["ingest_status"] == "parsed":
                required[path] = sha
        if len(expected) != 180 or len(required) != 176:
            raise ValueError("augmented physical or required mapping count mismatch")
    elif spec["schema"] == SCHEMA and "registration" not in spec:
        problems = rekey.check(registry_path, inventory_path)
    else:
        raise ValueError("unsupported release profile")
    if problems:
        raise ValueError("; ".join(problems))
    active = {row["path"]: row["sha256"] for row in registry.values()
              if row["ingest_status"] in {"parsed", "control-only"}}
    if active != required:
        raise ValueError("active required source mappings differ from profile")
    return expected


def verify_inputs(root, spec, *, clean=True):
    verify_pins(root, spec["tracked_inputs"])
    expected = verify_registry(root, spec)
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
    source_count = verify_inputs(root, spec)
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
    if spec["schema"] == SCHEMA_AUGMENTED:
        result["registration"] = spec["registration"]
        result["staged_source_count"] = source_count
        result["schema"] = SCHEMA_AUGMENTED
    with receipt.open("xb") as stream:
        stream.write(encode(result))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("pin")
    create.add_argument("--repo", type=Path, required=True)
    create.add_argument("--commit", required=True)
    create.add_argument("--spec", type=Path, required=True)
    create.add_argument("--profile", choices=(FROZEN_PROFILE, AUGMENTED_PROFILE),
                        default=FROZEN_PROFILE)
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
            raw = encode(make_spec(args.repo, args.commit, args.profile))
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
