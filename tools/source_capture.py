"""DBDP-149: capture newly registered public sources at download time.

Peter-operated. Four separate steps, each fail-closed:

1. ``capture``  downloads each entry of a reviewed capture plan, hashes the
   untouched bytes into a content-addressed staging folder and appends what
   was observed to an append-only capture ledger. Failed downloads and digest
   changes are reported, never hidden.
2. ``propose-approval`` drafts an approval file from the ledger: one row of
   path, SHA-256 and size per plan path with exactly one captured digest.
   It approves nothing. Peter reviews it, and its SHA-256 is recorded apart.
3. ``upload``   checks the approval against the ledger and the staged bytes
   before any AWS role is opened, then writes only the approved digests
   create-only to ``archive/sha256/<digest>`` with the uploader role.
4. ``verify``   repeats those checks, has the read-only restore role list and
   fetch each approved exact version, rehash it, and only then writes the
   private receipt, which names every approved path and distinct digest.

Observed acquisition evidence (what this tool saw over HTTP) is kept apart
from the plan's URL and its basis (``advertised`` by the publisher or
``reconstructed`` by us). Repeat and changed-digest observations stay in the
ledger; bytes nobody approved are never archived. Nothing here edits
``data/source_manifest.json``, the 175-file inventory, the archive bucket's
configuration or any IAM role.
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
    """Validate a reviewed capture plan. Returns (entries_sha256, plan_id, entries).

    A plan only says what to fetch. Approval to archive is a separate file that
    names the exact bytes (path, SHA-256, size) Peter accepted; see load_approval.
    """
    plan = read_json(path)
    if (not isinstance(plan, dict)
            or set(plan) != {"schema_version", "plan_id", "basis", "entries"}
            or plan["schema_version"] != 1 or not isinstance(plan["entries"], list)
            or not plan["entries"] or not isinstance(plan["plan_id"], str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", plan["plan_id"])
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
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest(), plan["plan_id"], entries


def load_approval(path, plan_id, plan_sha, entries):
    """Validate an approval of exact captured bytes. Returns (approval_sha256, {path: (sha256, size)}).

    The approval is bound to one plan's source set. It must name at least one
    path; every path must be in the plan, once. Plan paths it leaves out are
    outside the approved scope and are never archived by this approval.
    """
    doc = read_json(path)
    if (not isinstance(doc, dict)
            or set(doc) != {"schema_version", "plan_id", "plan_entries_sha256", "basis", "approved"}
            or type(doc["schema_version"]) is not int or doc["schema_version"] != 1
            or not isinstance(doc["basis"], str) or not doc["basis"].strip()
            or not isinstance(doc["approved"], list)):
        raise ValueError("approval is not a v1 approval")
    if doc["plan_id"] != plan_id or doc["plan_entries_sha256"] != plan_sha:
        raise ValueError("approval belongs to a different source set")
    if doc["basis"].lstrip().upper().startswith("DRAFT"):
        raise ValueError("approval is still a draft; record who approved these exact bytes and when")
    if not doc["approved"]:
        raise ValueError("approval names no files; nothing is approved")
    plan_paths = {e["path"] for e in entries}
    approved = {}
    for row in doc["approved"]:
        if (not isinstance(row, dict) or set(row) != {"path", "sha256", "size_bytes"}
                or not isinstance(row["sha256"], str) or not SHA256.fullmatch(row["sha256"])
                or type(row["size_bytes"]) is not int or row["size_bytes"] <= 0):
            raise ValueError(f"malformed approval row: {row!r}")
        if row["path"] not in plan_paths:
            raise ValueError(f"approval names a path that is not in the plan: {row['path']!r}")
        if row["path"] in approved:
            raise ValueError(f"approval names a path twice: {row['path']!r}")
        approved[row["path"]] = (row["sha256"], row["size_bytes"])
    return sha256_file(path), approved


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


def approved_objects(ledger, approved, entries, report=print):
    """Check the approval against the ledger before any AWS role is opened.

    Returns {digest: size} for the approved bytes only. Fails closed when an
    approved path was never captured with exactly its approved digest and size.
    Repeat or changed observations stay in the ledger; they are never eligible.
    """
    problems = []
    for name, (digest, size) in sorted(approved.items()):
        if not any(o["path"] == name and o["sha256"] == digest and o["size_bytes"] == size
                   for o in ledger["observations"]):
            problems.append(f"approved bytes never captured: {name} sha256 {digest}")
    if problems:
        raise ValueError("; ".join(problems))
    approved_pairs = {(name, digest) for name, (digest, _) in approved.items()}
    for obs in ledger["observations"]:
        if (obs["path"], obs["sha256"]) not in approved_pairs:
            report(f"NOT APPROVED, will not be archived: {obs['path']} sha256 {obs['sha256']}")
    for entry in entries:
        if entry["path"] not in approved:
            report(f"OUTSIDE APPROVED SCOPE, not archived: {entry['path']}")
    objects = {}
    for digest, size in approved.values():
        if objects.setdefault(digest, size) != size:
            raise ValueError(f"approval gives one digest two sizes: {digest}")
    return objects


def upload(writer, objects, stage, report=print):
    """Create-only upload of the approved digests only. Never a substitute for verify."""
    for digest, size in sorted(objects.items()):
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


def check_receipt(doc, approval_sha, approved):
    """The receipt must cover exactly the approved paths and their distinct digests."""
    if (not isinstance(doc, dict) or set(doc) != {"schema_version", "approval_sha256", "paths", "objects"}
            or type(doc["schema_version"]) is not int or doc["schema_version"] != 1
            or doc["approval_sha256"] != approval_sha):
        raise ValueError("receipt header does not match this approval")
    if doc["paths"] != {name: digest for name, (digest, _) in approved.items()}:
        raise ValueError("receipt paths differ from the approved paths")
    if set(doc["objects"]) != {digest for digest, _ in approved.values()}:
        raise ValueError("receipt digest set differs from the approved digests")
    for digest, obj in doc["objects"].items():
        if (set(obj) != {"key", "version_id", "verified_sha256", "verified_at_utc"}
                or obj["key"] != key(digest) or obj["verified_sha256"] != digest):
            raise ValueError("receipt key or verified hash differs from the approval")
        version(obj["version_id"])
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", obj["verified_at_utc"]):
            raise ValueError("invalid UTC receipt timestamp")
        datetime.fromisoformat(obj["verified_at_utc"])
    return doc["objects"]


def verify(reader, objects, approval_sha, approved, dest, known=None, now=utc_now, report=print):
    """Exact-version read-back of every approved digest. Returns the receipt document."""
    parent_exists(dest)
    dest.mkdir()
    verified = {}
    for digest, size in sorted(objects.items()):
        ver = known[digest]["version_id"] if known is not None else reader.exact_current(digest)
        reader.get(digest, ver, dest / digest, size)
        verified[digest] = {"key": key(digest), "version_id": ver, "verified_sha256": digest,
                            "verified_at_utc": now()}
        report(f"VERIFIED {digest}")
    doc = {"schema_version": 1, "approval_sha256": approval_sha,
           "paths": {name: digest for name, (digest, _) in approved.items()}, "objects": verified}
    check_receipt(doc, approval_sha, approved)
    return doc


def propose_approval(ledger, plan_id, plan_sha, entries, report=print):
    """Draft an approval for review: one row per plan path with exactly one captured digest.

    Paths with no capture or with more than one digest are left out and named,
    so a person decides. Returns (draft, left_out_count).
    """
    rows, left_out = [], 0
    for entry in entries:
        seen = {(o["sha256"], o["size_bytes"]) for o in ledger["observations"] if o["path"] == entry["path"]}
        if len(seen) == 1:
            digest, size = seen.pop()
            rows.append({"path": entry["path"], "sha256": digest, "size_bytes": size})
        else:
            left_out += 1
            why = "never captured" if not seen else f"{len(seen)} different digests; choose one"
            report(f"LEFT OUT {entry['path']}: {why}")
    draft = {"schema_version": 1, "plan_id": plan_id, "plan_entries_sha256": plan_sha,
             "basis": "DRAFT for review: replace this line with who approved these exact bytes and when.",
             "approved": rows}
    return draft, left_out


def main(argv=None, store=Aws):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--plan", type=Path, required=True, help="reviewed capture plan JSON")
    p.add_argument("--inventory", type=Path, required=True, help="175-file inventory, to refuse overlap")
    p.add_argument("--pin", required=True, help="independent inventory SHA-256")
    p.add_argument("--ledger", type=Path, required=True, help="capture ledger (kept with the operator)")
    subs = p.add_subparsers(dest="step", required=True)
    for step in ("capture", "propose-approval", "upload", "verify"):
        sub = subs.add_parser(step)
        if step in ("capture", "upload"):
            sub.add_argument("--stage", type=Path, required=True, help="content-addressed staging folder")
        if step == "propose-approval":
            sub.add_argument("--out", type=Path, required=True, help="new draft approval file")
        if step in ("upload", "verify"):
            sub.add_argument("--approval", type=Path, required=True, help="reviewed approval of exact bytes")
            sub.add_argument("--approval-sha", required=True, help="independently recorded approval SHA-256")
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
        plan_sha, plan_id, entries = load_plan(a.plan, baseline, loopback)
        if a.step == "capture":
            if a.ledger.resolve().is_relative_to((a.stage / "objects").resolve()):
                raise ValueError("keep the ledger outside the staging objects folder")
            parent_exists(a.ledger)
            ledger = load_ledger(a.ledger, plan_id, plan_sha)
            failed, changed = capture(entries, a.stage, ledger, allow_loopback_http=loopback,
                                      save=lambda doc: write_ledger(a.ledger, doc))
            print(f"Ledger SHA-256 {sha256_file(a.ledger)}")
            if failed:
                print(f"STOP: {failed} capture(s) FAILED; see FAILED lines. Nothing failed was staged.",
                      file=sys.stderr)
                return EXIT_FAILED
            if changed:
                print(f"REVIEW: {changed} path(s) changed digest. Both digests are kept; Peter "
                      "chooses which bytes to approve.", file=sys.stderr)
                return EXIT_REVIEW
            print(f"PASS captured {len(entries)}/{len(entries)}; nothing is archived until Peter "
                  "approves these exact bytes")
            return 0
        if not a.ledger.exists():
            raise ValueError("no capture ledger; run capture first")
        ledger = load_ledger(a.ledger, plan_id, plan_sha)
        if {o["path"] for o in ledger["observations"]} - {e["path"] for e in entries}:
            raise ValueError("ledger names a path that is not in the plan")
        if a.step == "propose-approval":
            parent_exists(a.out)
            draft, left_out = propose_approval(ledger, plan_id, plan_sha, entries)
            with a.out.open("x", encoding="utf-8", newline="\n") as out:
                json.dump(draft, out, sort_keys=True, indent=2)
                out.write("\n")
            print(f"Draft approval lists {len(draft['approved'])}/{len(entries)} plan paths. "
                  "It approves nothing until reviewed and its SHA-256 recorded.")
            return EXIT_REVIEW if left_out else 0
        # Upload and verify: every check runs before either AWS role is opened.
        if not SHA256.fullmatch(a.approval_sha) or not hmac.compare_digest(sha256_file(a.approval), a.approval_sha):
            raise ValueError("approval differs from its independently recorded SHA-256")
        approval_sha, approved = load_approval(a.approval, plan_id, plan_sha, entries)
        objects = approved_objects(ledger, approved, entries)
        if a.step == "upload":
            for digest, size in objects.items():
                staged_object(a.stage, digest, size)
            upload(store(a.profile, a.owner, "odba-archive-uploader", a.bucket), objects, a.stage)
            print(f"Uploads complete for {len(approved)} approved path(s), {len(objects)} distinct "
                  "object(s); exact-version read-back still required")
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
            known = check_receipt(read_json(a.receipt_in), approval_sha, approved)
        doc = verify(store(a.profile, a.owner, "odba-archive-restore", a.bucket), objects, approval_sha,
                     approved, a.dest, known)
        with a.receipt_out.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(doc, out, sort_keys=True, indent=2)
            out.write("\n")
        print(f"PASS {len(doc['paths'])}/{len(approved)} approved paths verified; "
              f"{len(doc['objects'])} distinct S3 object version(s)")
        print(f"Record separately: receipt SHA-256 {sha256_file(a.receipt_out)}")
        return 0
    except (AwsError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"STOP: {exc}. Keep the ledger and logs; register nothing.", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
