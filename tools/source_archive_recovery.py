"""Peter-operated DBDP-148 backup and recovery; no credentials in receipts."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo

from verify_source_archive import (
    load_inventory, require_directory, sha256_file, unique_json_object, verify_tree,
)

REGION = "us-east-1"


def key(digest):
    return f"archive/sha256/{digest}"


def version(value):
    if not isinstance(value, str) or value.strip() != value or value in ("", "null") or any(ord(c) < 32 for c in value):
        raise ValueError("invalid S3 version")
    return value


def check_receipt(doc, pin, expected):
    if (set(doc) != {"schema_version", "inventory_sha256", "objects"}
            or type(doc["schema_version"]) is not int or doc["schema_version"] != 1
            or doc["inventory_sha256"] != pin):
        raise ValueError("receipt header does not match the pinned inventory")
    objects = doc["objects"]
    if set(objects) != {digest for digest, _ in expected.values()}:
        raise ValueError("receipt digest set differs from inventory")
    for digest, obj in objects.items():
        if (set(obj) != {"key", "version_id", "verified_sha256", "verified_at_utc"}
                or obj["key"] != key(digest) or obj["verified_sha256"] != digest):
            raise ValueError("receipt key or verified hash differs from inventory")
        version(obj["version_id"])
        timestamp = obj["verified_at_utc"]
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", timestamp):
            raise ValueError("invalid UTC receipt timestamp")
        datetime.fromisoformat(timestamp)
    return objects


def validate(root, expected):
    errors = verify_tree(root, expected)
    if errors:
        raise ValueError("\n".join(errors))


def parent_exists(path):
    # Use a real staging parent, not a symlink or OneDrive reparse point.
    for parent in (path.parent, *path.parent.parents):
        require_directory(parent)


def outside(path, root):
    if path.resolve().is_relative_to(root.resolve()):
        raise ValueError("keep the bundle and receipts outside the source directory")


def stage_sources(fy27, fy26, dest, expected):
    """Copy only pinned paths from the operator's two original locations."""
    outside(dest, fy27)
    outside(dest, fy26)
    parent_exists(dest)
    if not fy27.is_dir() or not fy26.is_dir():
        raise ValueError("both FY27 and FY26 original directories must exist")
    dest.mkdir()
    for name, (digest, size) in sorted(expected.items()):
        rest = name.removeprefix("FY2026/")
        source = fy26 / rest if rest != name else fy27 / name
        if not source.is_file() or source.stat().st_size != size:
            raise ValueError(f"missing or wrong-size original: {name}")
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        if sha256_file(target) != digest:
            raise ValueError(f"original hash mismatch: {name}")
    validate(dest, expected)


def pack(root, expected, inv, pin, bundle):
    outside(bundle, root)
    parent_exists(bundle)
    validate(root, expected)
    with bundle.open("xb") as raw, ZipFile(raw, "w", ZIP_DEFLATED) as out:
        out.writestr("inventory.json", inv.read_bytes())
        out.writestr("inventory.sha256", f"{pin}  inventory.json\n")
        out.write(Path(__file__).with_name("verify_source_archive.py"), "verify_source_archive.py")
        for name in sorted(expected):
            info = ZipInfo("sources/" + name)
            info.compress_type = ZIP_DEFLATED
            with (root / name).open("rb") as source, out.open(info, "w") as dest:
                shutil.copyfileobj(source, dest)


def unpack(bundle, bundle_sha, dest, expected, pin):
    if not re.fullmatch(r"[a-f0-9]{64}", bundle_sha) or sha256_file(bundle) != bundle_sha:
        raise ValueError("downloaded bundle differs from the separate bundle pin")
    wanted = {"sources/" + name: size for name, (_, size) in expected.items()}
    with ZipFile(bundle) as z:
        names = z.namelist()
        if len(names) != len(set(names)) or set(names) != set(wanted) | {"inventory.json", "inventory.sha256", "verify_source_archive.py"}:
            raise ValueError("unexpected, duplicate, or missing archive members")
        if any(z.getinfo(name).file_size != size for name, size in wanted.items()):
            raise ValueError("archive member size differs from inventory")
        if z.getinfo("inventory.json").file_size > 1000000 or hashlib.sha256(z.read("inventory.json")).hexdigest() != pin:
            raise ValueError("bundled inventory does not match the separate pin")
        parent_exists(dest)
        dest.mkdir()
        for name in sorted(expected):
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open("sources/" + name) as source, target.open("xb") as out:
                shutil.copyfileobj(source, out)
        validate(dest, expected)


class AwsError(Exception):
    def __init__(self, op, code):
        super().__init__(f"AWS {op}: {code}")
        self.code = code


class Aws:
    def __init__(self, profile, owner, role, bucket):
        if not profile or profile.lower() == "default" or not re.fullmatch(r"\d{12}", owner):
            raise ValueError("supply a named profile and the intended 12-digit bucket owner")
        if not re.fullmatch(r"odba-source-archive-[a-z0-9-]+", bucket):
            raise ValueError("not an ODBA source archive bucket")
        self.bucket = bucket
        self.profile = profile
        self.owner = owner
        ident = self.call("sts", "get-caller-identity")
        arn = ident.get("Arn", "")
        if ident.get("Account") != owner or not re.fullmatch(
                rf"arn:aws:sts::{owner}:assumed-role/{role}/[^/]+", arn):
            raise ValueError("AWS profile is not the intended archive role and account")

    def call(self, service, operation, *args):
        cmd = ["aws", "--profile", self.profile, "--region", REGION, "--no-cli-pager",
               "--output", "json", "--no-cli-auto-prompt", service, operation, *map(str, args)]
        if service == "s3api":
            cmd += ["--bucket", self.bucket, "--expected-bucket-owner", self.owner]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False,
                                env={**os.environ, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"})
        if result.returncode:
            match = re.search(r"^[ \t]*(?:aws: \[ERROR\]:[ \t]*)?An error occurred \(([A-Za-z0-9_.-]+)\) when calling the [A-Za-z0-9]+ operation:",
                              result.stderr, re.MULTILINE)
            raise AwsError(operation, match[1] if match else f"CLI exit {result.returncode}")
        return json.loads(result.stdout, object_pairs_hook=unique_json_object)

    def put(self, digest, path):
        return self.call("s3api", "put-object", "--key", key(digest), "--body", path,
                         "--if-none-match", "*", "--checksum-sha256",
                         base64.b64encode(bytes.fromhex(digest)).decode("ascii"))

    def exact_current(self, digest):
        listing = self.call("s3api", "list-object-versions", "--prefix", key(digest))
        versions = [v for v in listing.get("Versions", []) if v["Key"] == key(digest)]
        if (len(versions) != 1 or versions[0].get("IsLatest") is not True
                or any(v["Key"] == key(digest) for v in listing.get("DeleteMarkers", []))):
            raise ValueError(f"expected one current version, no delete marker: {digest}")
        return version(versions[0]["VersionId"])

    def get(self, digest, ver, target, size):
        if target.exists():
            raise ValueError("restore target already exists")
        meta = self.call("s3api", "get-object", "--key", key(digest), "--version-id", ver, target)
        if meta.get("VersionId") != ver or target.stat().st_size != size or sha256_file(target) != digest:
            raise ValueError(f"restored exact version, size or checksum failed: {digest}")


def deny_probe(reader, fixture, fixture_digest, fixture_version):
    version(fixture_version)
    if sha256_file(fixture) != fixture_digest or fixture.stat().st_size != 31:
        raise ValueError("wrong setup fixture")
    if reader.exact_current(fixture_digest) != fixture_version:
        raise ValueError("setup fixture version changed")
    try:
        reader.put(fixture_digest, fixture)
    except AwsError as e:
        if e.code in {"AccessDenied", "403"}:
            if reader.exact_current(fixture_digest) != fixture_version:
                raise ValueError("setup fixture changed after denial")
            return
        raise ValueError(f"expected restore-role access denial, got {e.code}") from e
    raise ValueError("restore role unexpectedly allowed a write")


def upload(writer, expected, root):
    validate(root, expected)
    for path, (digest, _) in sorted(expected.items()):
        try:
            result = writer.put(digest, root / path)
        except AwsError as e:
            if e.code not in {"PreconditionFailed", "412"}:
                raise
            print(f"Already exists, pending independent read-back: {digest}", flush=True)
        else:
            ver = version(result.get("VersionId"))
            if result.get("ChecksumSHA256") != base64.b64encode(bytes.fromhex(digest)).decode("ascii"):
                raise ValueError(f"S3 upload checksum differs: {digest}")
            print(f"Created {digest} version {ver}; pending independent read-back", flush=True)


def restore_s3(reader, expected, pin, dest, known=None):
    parent_exists(dest)
    dest.mkdir()
    objects = {}
    for path, (digest, size) in sorted(expected.items()):
        ver = known[digest]["version_id"] if known is not None else reader.exact_current(digest)
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        reader.get(digest, ver, target, size)
        objects[digest] = {"key": key(digest), "version_id": ver, "verified_sha256": digest,
                           "verified_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    validate(dest, expected)
    doc = {"schema_version": 1, "inventory_sha256": pin, "objects": objects}
    check_receipt(doc, pin, expected)
    return doc


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--inventory", type=Path, required=True)
    p.add_argument("--pin", required=True)
    subs = p.add_subparsers(dest="step", required=True)
    for step in ("stage", "pack", "unpack", "deny-probe", "upload", "restore-s3"):
        sub = subs.add_parser(step)
        if step == "stage":
            sub.add_argument("--fy27-root", type=Path, required=True)
            sub.add_argument("--fy26-root", type=Path, required=True)
        if step in ("pack", "upload"):
            sub.add_argument("--source", type=Path, required=True)
        if step in ("pack", "unpack"):
            sub.add_argument("--bundle", type=Path, required=True)
        if step == "unpack":
            sub.add_argument("--bundle-sha", required=True)
        if step in ("stage", "unpack", "restore-s3"):
            sub.add_argument("--dest", type=Path, required=True)
        if step in ("deny-probe", "upload", "restore-s3"):
            sub.add_argument("--profile", required=True)
            sub.add_argument("--owner", required=True)
            sub.add_argument("--bucket", required=True)
        if step == "deny-probe":
            sub.add_argument("--fixture", type=Path, required=True)
            sub.add_argument("--fixture-sha", required=True)
            sub.add_argument("--fixture-version", required=True)
        if step == "restore-s3":
            sub.add_argument("--receipt-out", type=Path, required=True)
            sub.add_argument("--receipt-in", type=Path)
            sub.add_argument("--receipt-sha")
    a = p.parse_args(argv)
    try:
        expected = load_inventory(a.inventory, a.pin)
        if a.step == "stage":
            stage_sources(a.fy27_root, a.fy26_root, a.dest, expected)
            print(f"PASS staged {len(expected)}/{len(expected)} exact source paths and hashes")
        elif a.step == "pack":
            pack(a.source, expected, a.inventory, a.pin, a.bundle)
            print(f"Record separately: bundle SHA-256 {sha256_file(a.bundle)}")
        elif a.step == "unpack":
            unpack(a.bundle, a.bundle_sha, a.dest, expected, a.pin)
            print(f"PASS {len(expected)}/{len(expected)} exact source paths and hashes")
        elif a.step == "deny-probe":
            deny_probe(Aws(a.profile, a.owner, "odba-archive-restore", a.bucket), a.fixture, a.fixture_sha, a.fixture_version)
            print("PASS existing fixture write denied; version unchanged")
        elif a.step == "upload":
            upload(Aws(a.profile, a.owner, "odba-archive-uploader", a.bucket), expected, a.source)
            print("Uploads complete; exact-version read-back still required")
        else:
            outside(a.receipt_out, a.dest)
            parent_exists(a.receipt_out)
            if a.receipt_out.exists():
                raise ValueError("receipt already exists")
            known = None
            if (a.receipt_in is None) != (a.receipt_sha is None):
                raise ValueError("supply both an input receipt and its independent SHA-256, or neither")
            if a.receipt_in is not None:
                if sha256_file(a.receipt_in) != a.receipt_sha:
                    raise ValueError("input receipt differs from independent SHA-256")
                with a.receipt_in.open(encoding="utf-8") as stream:
                    known = check_receipt(json.load(stream, object_pairs_hook=unique_json_object), a.pin, expected)
            doc = restore_s3(Aws(a.profile, a.owner, "odba-archive-restore", a.bucket), expected, a.pin, a.dest, known)
            with a.receipt_out.open("x", encoding="utf-8", newline="\n") as out:
                json.dump(doc, out, sort_keys=True, indent=2)
                out.write("\n")
            print(f"PASS {len(expected)}/{len(expected)} exact S3 versions, paths and hashes")
            print(f"Record separately: receipt SHA-256 {sha256_file(a.receipt_out)}")
    except (AwsError, BadZipFile, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"STOP: {exc}. Keep logs; do not run ETL or commit outputs.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
