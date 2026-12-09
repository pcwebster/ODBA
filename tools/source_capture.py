"""DBDP-149: capture newly registered public sources at download time.

Peter-operated. Three separate steps, each fail-closed:

1. ``capture``  downloads each entry of a reviewed capture plan, hashes the
   untouched bytes into a content-addressed staging folder and appends what
   was observed to an append-only capture ledger. Failed downloads and digest
   changes are reported, never hidden.
2. ``upload``   writes each captured digest create-only to
   ``archive/sha256/<digest>`` with the uploader role (DBDP-148's client).
3. ``verify``   has the read-only restore role list and fetch each exact
   version, rehash it, and only then writes the private receipt.

Observed acquisition evidence (what this tool saw over HTTP) is kept apart
from the plan's URL and its basis (``advertised`` by the publisher or
``reconstructed`` by us). Nothing here edits ``data/source_manifest.json``,
the 175-file inventory, the archive bucket's configuration or any IAM role.
"""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

from verify_source_archive import load_inventory, sha256_file, unique_json_object
from source_archive_recovery import Aws, AwsError, key, outside, parent_exists, version

SHA256 = re.compile(r"[a-f0-9]{64}")
URL_BASES = ("advertised", "reconstructed")
MAX_BYTES = 1 << 30  # 1 GiB: far above any single exhibit, stops runaway downloads
CHUNK = 1 << 20
TIMEOUT_SECONDS = 120
KEPT_HEADERS = ("Content-Type", "Content-Length", "Last-Modified", "ETag")
EXIT_FAILED, EXIT_REVIEW = 1, 2


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_path(name):
    """Same path rules as the 175-file inventory: relative, POSIX, no tricks."""
    parts = name.split("/") if isinstance(name, str) else [""]
    if (not name or str(PurePosixPath(name)) != name or PureWindowsPath(name).drive
            or any(p in {"", ".", ".."} or p.endswith((" ", "."))
                   or re.search(r'[\\:<>"|?*\x00-\x1f]', p) for p in parts)):
        raise ValueError(f"unsafe plan path: {name!r}")
    return name


def check_url(url, allow_loopback_http=False):
    parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    if parsed is None or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"invalid source URL: {url!r}")
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http" and allow_loopback_http:
        try:
            if ipaddress.ip_address(parsed.hostname).is_loopback:
                return url
        except ValueError:
            pass
    raise ValueError(f"source URL must be https: {url!r}")


def read_json(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=unique_json_object)


def load_plan(path, baseline_paths, allow_loopback_http=False):
    """Validate a reviewed capture plan. Returns (entries_sha256, plan_id, status, entries).

    A ``candidate`` plan may be captured so its exact bytes can be checked;
    only an ``approved`` plan (a reviewed change Peter accepts) may be archived.
    """
    plan = read_json(path)
    if (not isinstance(plan, dict)
            or set(plan) != {"schema_version", "plan_id", "status", "basis", "entries"}
            or plan["schema_version"] != 1 or not isinstance(plan["entries"], list)
            or not plan["entries"] or not isinstance(plan["plan_id"], str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", plan["plan_id"])
            or plan["status"] not in ("candidate", "approved")
            or not isinstance(plan["basis"], str) or not plan["basis"].strip()):
        raise ValueError("capture plan is not a v1 plan")
    folded_baseline = {p.casefold() for p in baseline_paths}
    seen = set()
    entries = []
    for row in plan["entries"]:
        if not isinstance(row, dict) or set(row) != {"path", "url", "url_basis", "budget_year"}:
            raise ValueError(f"malformed plan entry: {row!r}")
        name = safe_path(row["path"])
        if type(row["budget_year"]) is not int or (name.split("/")[0] == "FY2026") != (row["budget_year"] == 2026):
            raise ValueError(f"wrong year for plan path: {name!r}")
        if row["url_basis"] not in URL_BASES:
            raise ValueError(f"url_basis must be one of {URL_BASES}: {name!r}")
        check_url(row["url"], allow_loopback_http)
        if name.casefold() in folded_baseline:
            raise ValueError(f"plan path is in the 175-file baseline; not new scope: {name!r}")
        if name.casefold() in seen:
            raise ValueError(f"duplicate or case-colliding plan path: {name!r}")
        seen.add(name.casefold())
        entries.append({"path": name, "url": row["url"], "url_basis": row["url_basis"],
                        "budget_year": row["budget_year"]})
    # Pin the source set, not the status line, so approving a plan keeps its ledger valid.
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest(), plan["plan_id"], plan["status"], entries


def new_ledger(plan_id, plan_sha):
    return {"schema_version": 1, "plan_id": plan_id, "plan_entries_sha256": plan_sha,
            "observations": [], "failures": []}


def load_ledger(path, plan_id, plan_sha):
    if not path.exists():
        return new_ledger(plan_id, plan_sha)
    ledger = read_json(path)
    if (not isinstance(ledger, dict)
            or set(ledger) != {"schema_version", "plan_id", "plan_entries_sha256", "observations", "failures"}
            or ledger["schema_version"] != 1):
        raise ValueError("capture ledger is not a v1 ledger")
    if ledger["plan_id"] != plan_id or ledger["plan_entries_sha256"] != plan_sha:
        raise ValueError("capture ledger belongs to a different source set; start a new ledger")
    check_ledger(ledger)
    return ledger


def missing_paths(ledger, entries):
    """Plan paths with no successful capture yet."""
    captured = {o["path"] for o in ledger["observations"]}
    return [e["path"] for e in entries if e["path"] not in captured]


def check_ledger(ledger):
    seqs = []
    for obs in ledger["observations"]:
        if (set(obs) != {"seq", "path", "sha256", "size_bytes", "plan", "observed", "result"}
                or not SHA256.fullmatch(obs["sha256"]) or type(obs["size_bytes"]) is not int
                or obs["result"] not in ("new", "repeat", "changed-digest")):
            raise ValueError("malformed ledger observation")
        safe_path(obs["path"])
        seqs.append(obs["seq"])
    for fail in ledger["failures"]:
        if set(fail) != {"seq", "path", "plan", "attempted_at_utc", "error"}:
            raise ValueError("malformed ledger failure")
        seqs.append(fail["seq"])
    if sorted(seqs) != list(range(1, len(seqs) + 1)):
        raise ValueError("ledger sequence numbers are not contiguous")


def write_ledger(path, ledger):
    """Atomic rewrite so a crash never leaves a half-written ledger."""
    tmp = path.with_name(path.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    with tmp.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(ledger, out, sort_keys=True, indent=2)
        out.write("\n")
    os.replace(tmp, path)


def ledger_digests(ledger):
    """Every distinct captured digest with its size (a digest has one size)."""
    sizes = {}
    for obs in ledger["observations"]:
        if sizes.setdefault(obs["sha256"], obs["size_bytes"]) != obs["size_bytes"]:
            raise ValueError(f"one digest recorded with two sizes: {obs['sha256']}")
    return sizes


def http_fetch(url, sink):
    """GET url, stream the body to sink(chunk). Returns observed facts only."""
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "odba-source-capture/1"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        status = response.status
        headers = {name: response.headers.get(name) for name in KEPT_HEADERS}
        final_url = response.geturl()
        if status == 200:
            while chunk := response.read(CHUNK):
                sink(chunk)
    return status, final_url, headers


def looks_like_error_page(path, first_bytes):
    """A publisher soft-404 (an HTML page with status 200) is not a source file."""
    head = first_bytes.lstrip(b"\xef\xbb\xbf \t\r\n")[:64].lower()
    suffix = PurePosixPath(path).suffix.lower()
    if suffix == ".json":
        return not head.startswith((b"{", b"["))
    if suffix == ".xml":
        return not head.startswith(b"<") or head.startswith((b"<!doctype html", b"<html"))
    return head.startswith((b"<!doctype html", b"<html"))


def capture_one(entry, stage, fetch, allow_loopback_http):
    """Download one plan entry into stage/objects/<digest>. Raises on any failure."""
    tmp_dir = stage / "tmp"
    tmp = tmp_dir / f"download-{os.getpid()}.part"
    if tmp.exists():
        tmp.unlink()
    digest = hashlib.sha256()
    state = {"size": 0, "head": b""}
    try:
        with tmp.open("xb") as out:
            def sink(chunk):
                state["size"] += len(chunk)
                if state["size"] > MAX_BYTES:
                    raise ValueError("download exceeds the size cap")
                if len(state["head"]) < 512:
                    state["head"] += chunk[:512]
                digest.update(chunk)
                out.write(chunk)
            status, final_url, headers = fetch(entry["url"], sink)
        if status != 200:
            raise ValueError(f"HTTP {status}")
        check_url(final_url, allow_loopback_http)
        if state["size"] == 0:
            raise ValueError("empty response body")
        declared = headers.get("Content-Length")
        if declared is not None and (not declared.isdigit() or int(declared) != state["size"]):
            raise ValueError(f"Content-Length {declared} differs from {state['size']} bytes received")
        if looks_like_error_page(entry["path"], state["head"]):
            raise ValueError("body looks like an HTML error page, not the expected source format")
        hexdigest = digest.hexdigest()
        target = stage / "objects" / hexdigest
        if target.exists():
            if sha256_file(target) != hexdigest or target.stat().st_size != state["size"]:
                raise ValueError(f"staged object is corrupt: {hexdigest}")
            tmp.unlink()
        else:
            if sha256_file(tmp) != hexdigest:
                raise ValueError("bytes changed on disk while staging")
            os.replace(tmp, target)
        return hexdigest, state["size"], status, final_url, headers
    finally:
        if tmp.exists():
            tmp.unlink()


def capture(entries, stage, ledger, fetch=http_fetch, now=utc_now, allow_loopback_http=False,
            report=print, save=None):
    """Capture every plan entry. Returns (failed_count, changed_count)."""
    for sub in ("objects", "tmp"):
        (stage / sub).mkdir(parents=True, exist_ok=True)
    failed = changed = 0
    for entry in entries:
        plan_part = {"url": entry["url"], "url_basis": entry["url_basis"]}
        seq = len(ledger["observations"]) + len(ledger["failures"]) + 1
        started = now()
        try:
            digest, size, status, final_url, headers = capture_one(entry, stage, fetch, allow_loopback_http)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            failed += 1
            if isinstance(exc, urllib.error.HTTPError):
                reason = f"HTTP {exc.code}"
            elif isinstance(exc, urllib.error.URLError):
                reason = f"network error: {exc.reason}"
            else:
                reason = f"{type(exc).__name__}: {exc}" if isinstance(exc, http.client.HTTPException) else exc
            ledger["failures"].append({"seq": seq, "path": entry["path"], "plan": plan_part,
                                       "attempted_at_utc": started, "error": str(reason)[:300]})
            report(f"FAILED {entry['path']}: {reason}")
        else:
            prior = {o["sha256"] for o in ledger["observations"] if o["path"] == entry["path"]}
            if not prior:
                result = "new"
            elif prior == {digest}:
                result = "repeat"
            else:
                result = "changed-digest"
                changed += 1
            ledger["observations"].append({
                "seq": seq, "path": entry["path"], "sha256": digest, "size_bytes": size,
                "plan": plan_part, "result": result,
                "observed": {"method": "GET", "requested_url": entry["url"], "final_url": final_url,
                             "http_status": status, "retrieved_at_utc": started,
                             "response_headers": headers}})
            label = {"new": "CAPTURED", "repeat": "REPEAT (same digest, nothing new to archive)",
                     "changed-digest": "REVIEW changed digest; earlier digest kept"}[result]
            report(f"{label} {entry['path']} sha256 {digest}")
        if save:
            save(ledger)
    return failed, changed


def staged_object(stage, digest, size):
    path = stage / "objects" / digest
    if not path.is_file() or path.stat().st_size != size or sha256_file(path) != digest:
        raise ValueError(f"staged object missing or corrupt: {digest}")
    return path


def upload(writer, ledger, stage, report=print):
    """Create-only upload of every captured digest. Never a substitute for verify."""
    for digest, size in sorted(ledger_digests(ledger).items()):
        path = staged_object(stage, digest, size)
        try:
            result = writer.put(digest, path)
        except AwsError as exc:
            if exc.code not in {"PreconditionFailed", "412"}:
                raise
            report(f"Already archived, pending independent read-back: {digest}")
            continue
        ver = version(result.get("VersionId"))
        if result.get("ChecksumSHA256") != base64.b64encode(bytes.fromhex(digest)).decode("ascii"):
            raise ValueError(f"S3 upload checksum differs: {digest}")
        report(f"Created {digest} version {ver}; pending independent read-back")


def check_receipt(doc, ledger_sha, digests):
    if (not isinstance(doc, dict) or set(doc) != {"schema_version", "ledger_sha256", "objects"}
            or type(doc["schema_version"]) is not int or doc["schema_version"] != 1
            or doc["ledger_sha256"] != ledger_sha):
        raise ValueError("receipt header does not match this capture ledger")
    if set(doc["objects"]) != set(digests):
        raise ValueError("receipt digest set differs from the capture ledger")
    for digest, obj in doc["objects"].items():
        if (set(obj) != {"key", "version_id", "verified_sha256", "verified_at_utc"}
                or obj["key"] != key(digest) or obj["verified_sha256"] != digest):
            raise ValueError("receipt key or verified hash differs from the ledger")
        version(obj["version_id"])
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", obj["verified_at_utc"]):
            raise ValueError("invalid UTC receipt timestamp")
        datetime.fromisoformat(obj["verified_at_utc"])
    return doc["objects"]


def verify(reader, ledger, ledger_sha, dest, known=None, now=utc_now, report=print):
    """Exact-version read-back of every captured digest. Returns the receipt document."""
    digests = ledger_digests(ledger)
    if not digests:
        raise ValueError("nothing captured; no receipt to write")
    parent_exists(dest)
    dest.mkdir()
    objects = {}
    for digest, size in sorted(digests.items()):
        ver = known[digest]["version_id"] if known is not None else reader.exact_current(digest)
        reader.get(digest, ver, dest / digest, size)
        objects[digest] = {"key": key(digest), "version_id": ver, "verified_sha256": digest,
                           "verified_at_utc": now()}
        report(f"VERIFIED {digest}")
    doc = {"schema_version": 1, "ledger_sha256": ledger_sha, "objects": objects}
    check_receipt(doc, ledger_sha, digests)
    return doc


def main(argv=None, store=Aws):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--plan", type=Path, required=True, help="reviewed capture plan JSON")
    p.add_argument("--inventory", type=Path, required=True, help="175-file inventory, to refuse overlap")
    p.add_argument("--pin", required=True, help="independent inventory SHA-256")
    p.add_argument("--ledger", type=Path, required=True, help="capture ledger (kept with the operator)")
    subs = p.add_subparsers(dest="step", required=True)
    for step in ("capture", "upload", "verify"):
        sub = subs.add_parser(step)
        if step in ("capture", "upload"):
            sub.add_argument("--stage", type=Path, required=True, help="content-addressed staging folder")
        if step in ("upload", "verify"):
            sub.add_argument("--profile", required=True)
            sub.add_argument("--owner", required=True)
            sub.add_argument("--bucket", required=True)
        if step == "verify":
            sub.add_argument("--dest", type=Path, required=True, help="new empty read-back folder")
            sub.add_argument("--receipt-out", type=Path, required=True)
            sub.add_argument("--receipt-in", type=Path)
            sub.add_argument("--receipt-sha")
        if step == "capture":
            sub.add_argument("--allow-loopback-http", action="store_true", help=argparse.SUPPRESS)
    a = p.parse_args(argv)
    try:
        baseline = load_inventory(a.inventory, a.pin)
        # Only capture touches the network; later steps never fetch a plan URL.
        loopback = a.allow_loopback_http if a.step == "capture" else True
        plan_sha, plan_id, status, entries = load_plan(a.plan, baseline, loopback)
        if a.step != "capture" and status != "approved":
            raise ValueError("plan is still a candidate; archive only after Peter approves the captured set")
        if a.step == "capture":
            if a.ledger.resolve().is_relative_to((a.stage / "objects").resolve()):
                raise ValueError("keep the ledger outside the staging objects folder")
            parent_exists(a.ledger)
            ledger = load_ledger(a.ledger, plan_id, plan_sha)
            failed, changed = capture(entries, a.stage, ledger, allow_loopback_http=loopback,
                                      save=lambda doc: write_ledger(a.ledger, doc))
            print(f"Ledger SHA-256 {sha256_file(a.ledger)}; record it separately before upload")
            if failed:
                print(f"STOP: {failed} capture(s) FAILED; see FAILED lines. Nothing failed was staged.",
                      file=sys.stderr)
                return EXIT_FAILED
            if changed:
                print(f"REVIEW: {changed} path(s) changed digest. Both digests are kept; tell Peter "
                      "before registering either.", file=sys.stderr)
                return EXIT_REVIEW
            print(f"PASS captured {len(entries)}/{len(entries)}; upload and verify still required")
            return 0
        if not a.ledger.exists():
            raise ValueError("no capture ledger; run capture first")
        ledger = load_ledger(a.ledger, plan_id, plan_sha)
        if {o["path"] for o in ledger["observations"]} - {e["path"] for e in entries}:
            raise ValueError("ledger names a path that is not in the plan")
        ledger_sha = sha256_file(a.ledger)
        for name in missing_paths(ledger, entries):
            print(f"NOT CAPTURED {name}: not archived; capture it again or tell Peter", file=sys.stderr)
        if a.step == "upload":
            upload(store(a.profile, a.owner, "odba-archive-uploader", a.bucket), ledger, a.stage)
            print("Uploads complete; exact-version read-back still required")
            return 0
        outside(a.receipt_out, a.dest)
        parent_exists(a.receipt_out)
        if a.receipt_out.exists():
            raise ValueError("receipt already exists")
        if (a.receipt_in is None) != (a.receipt_sha is None):
            raise ValueError("supply both an input receipt and its independent SHA-256, or neither")
        known = None
        if a.receipt_in is not None:
            if not SHA256.fullmatch(a.receipt_sha) or not hmac.compare_digest(
                    sha256_file(a.receipt_in), a.receipt_sha):
                raise ValueError("input receipt differs from independent SHA-256")
            known = check_receipt(read_json(a.receipt_in), ledger_sha, ledger_digests(ledger))
        doc = verify(store(a.profile, a.owner, "odba-archive-restore", a.bucket), ledger, ledger_sha,
                     a.dest, known)
        with a.receipt_out.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(doc, out, sort_keys=True, indent=2)
            out.write("\n")
        print(f"PASS {len(doc['objects'])}/{len(doc['objects'])} exact S3 versions verified")
        print(f"Record separately: receipt SHA-256 {sha256_file(a.receipt_out)}")
        return 0
    except (AwsError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"STOP: {exc}. Keep the ledger and logs; register nothing.", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
