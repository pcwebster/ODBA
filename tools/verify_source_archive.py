"""Fail closed before ETL when a DBDP-109 recovery tree differs from its pin."""

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import sys

SHA256 = re.compile(r"[a-f0-9]{64}")
BASELINE_COUNTS = {
    (2026, "parsed"): 88,
    (2026, "control-only"): 3,
    (2027, "parsed"): 84,
}


def sha256_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def load_inventory(path, expected_sha256):
    if not SHA256.fullmatch(expected_sha256):
        raise ValueError("expected inventory SHA-256 must be 64 lowercase hex digits")
    raw = path.read_bytes()
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
        raise ValueError("inventory SHA-256 does not match the independent pin")
    payload = json.loads(raw, object_pairs_hook=unique_json_object)
    if (not isinstance(payload, dict) or payload.get("schema_version") != 1
            or payload.get("file_count") != 175
            or not isinstance(payload.get("files"), list)
            or len(payload["files"]) != 175):
        raise ValueError("inventory is not the expected 175-file v1 baseline")

    expected = {}
    seen_folded = set()
    seen_digests = set()
    counts = {}
    for row in payload["files"]:
        name, digest, size = row["path"], row["sha256"], row["size_bytes"]
        parts = name.split("/")
        if (not name or str(PurePosixPath(name)) != name or PureWindowsPath(name).drive
                or any(p in {"", ".", ".."} or p.endswith((" ", "."))
                       or re.search(r'[\\:<>"|?*\x00-\x1f]', p) for p in parts)):
            raise ValueError(f"unsafe inventory path: {name!r}")
        if name.casefold() in seen_folded:
            raise ValueError(f"duplicate or case-colliding inventory path: {name!r}")
        if not SHA256.fullmatch(digest) or digest in seen_digests:
            raise ValueError(f"invalid or repeated source digest: {name!r}")
        if type(size) is not int or size < 0:
            raise ValueError(f"invalid source size: {name!r}")
        classification = (row["budget_year"], row["ingest_status"])
        if (parts[0] == "FY2026") != (classification[0] == 2026):
            raise ValueError(f"wrong year for inventory path: {name!r}")
        counts[classification] = counts.get(classification, 0) + 1
        seen_folded.add(name.casefold())
        seen_digests.add(digest)
        expected[name] = digest, size
    if counts != BASELINE_COUNTS:
        raise ValueError("inventory year/status counts differ from baseline")
    return expected


def require_directory(path):
    mode = path.lstat()
    if (not stat.S_ISDIR(mode.st_mode)
            or getattr(mode, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"not an ordinary directory: {str(path)!r}")


def list_regular_files(root):
    require_directory(root)
    found = {}

    def raise_error(error):
        raise error

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=raise_error):
        parent = Path(directory)
        for child in dirs:
            require_directory(parent / child)
        for child in files:
            path = parent / child
            attrs = path.lstat()
            if (not stat.S_ISREG(attrs.st_mode)
                    or getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError(f"not an ordinary file: {str(path)!r}")
            found[path.relative_to(root).as_posix()] = (path, attrs.st_size)
    return found


def verify_tree(root, expected):
    found = list_regular_files(root)
    problems = [f"MISSING {name}" for name in sorted(expected.keys() - found.keys())]
    problems += [f"EXTRA {name}" for name in sorted(found.keys() - expected.keys())]
    for name in sorted(expected.keys() & found.keys()):
        digest, size = expected[name]
        path, actual_size = found[name]
        if actual_size != size or not hmac.compare_digest(sha256_file(path), digest):
            problems.append(f"MISMATCH {name}")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="dedicated restored sources directory")
    parser.add_argument("--inventory", type=Path, required=True, help="reviewed inventory JSON")
    parser.add_argument("--expected-inventory-sha256", required=True, help="trusted external pin")
    args = parser.parse_args(argv)
    try:
        expected = load_inventory(args.inventory, args.expected_inventory_sha256)
        problems = verify_tree(args.root, expected)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    print(f"PASS: {len(expected)}/{len(expected)} required paths and SHA-256 digests verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
