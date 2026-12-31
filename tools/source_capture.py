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

DBDP-155 adds ``capture-manual`` for a file Peter downloaded himself in a
browser after the publisher refused scripted download. The tool sends no
request in that path; it reads the saved file, stages its untouched bytes
the same way, and records the acquisition as ``operator-browser`` with an
``attested`` block (Peter's statements) instead of an ``observed`` block (what
the tool saw over HTTP). Every observation carries a sanitized acquisition
record and its SHA-256, and an approval v2 row pins one of them, so a later
download of identical bytes can never move the date that was approved.

Observed acquisition evidence (what this tool saw over HTTP) is kept apart
from the plan's URL and its basis (``advertised`` by the publisher or
``reconstructed`` by us). Repeat and changed-digest observations stay in the
ledger; bytes nobody approved are never archived. Nothing here edits
``data/source_manifest.json``, the 175-file inventory, the archive bucket's
configuration or any IAM role.
"""
import argparse
import base64
from datetime import date, datetime, timezone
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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from verify_source_archive import load_inventory, sha256_file, unique_json_object
from source_archive_recovery import Aws, AwsError, key, outside, parent_exists, version

SHA256 = re.compile(r"[a-f0-9]{64}")
URL_BASES = ("advertised", "reconstructed")
MAX_BYTES = 1 << 30  # 1 GiB: far above any single exhibit, stops runaway downloads
CHUNK = 1 << 20
TIMEOUT_SECONDS = 120
KEPT_HEADERS = ("Content-Type", "Content-Length", "Last-Modified", "ETag")
EXIT_FAILED, EXIT_REVIEW = 1, 2
REPO_ROOT = Path(__file__).resolve().parents[1]
UTC_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
ISO_DATE = re.compile(r"\d{4}-\d\d-\d\d")
TOOL, OPERATOR = "tool-http", "operator-browser"
DATE_BASES = ("operator-attested-same-day", "operator-attested-later")
MARK_OF_WEB = ("matches", "differs", "absent")
NOT_VERIFIED = ["http_status", "response_headers", "final_url", "that these bytes came from url_followed"]
V1_OBSERVATION = {"seq", "path", "sha256", "size_bytes", "plan", "observed", "result"}
TOOL_OBSERVATION = V1_OBSERVATION | {"method", "acquisition", "acquisition_sha256"}
OPERATOR_OBSERVATION = (V1_OBSERVATION - {"observed"}) | {"method", "attested", "acquisition",
                                                         "acquisition_sha256"}
ATTESTED = {"acquired_by", "browser", "url_followed", "downloaded_on_et", "date_basis", "saved_filename",
            "ingested_at_utc", "mark_of_web", "not_verified"}
APPROVAL_V1_ROW = {"path", "sha256", "size_bytes"}
APPROVAL_V2_ROW = APPROVAL_V1_ROW | {"method", "acquisition_sha256"}


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def eastern_zone():
    try:
        return ZoneInfo("America/New_York")
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("cannot load the America/New_York time zone; install the pinned tzdata") from exc


def eastern_date(utc_stamp):
    """Eastern (America/New_York) calendar date of a ``YYYY-MM-DDTHH:MM:SSZ`` time."""
    if not isinstance(utc_stamp, str) or not UTC_STAMP.fullmatch(utc_stamp):
        raise ValueError(f"invalid UTC time: {utc_stamp!r}")
    moment = datetime.strptime(utc_stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return moment.astimezone(eastern_zone()).date().isoformat()


def iso_date(text, what):
    if not isinstance(text, str) or not ISO_DATE.fullmatch(text):
        raise ValueError(f"{what} must be YYYY-MM-DD: {text!r}")
    return date.fromisoformat(text).isoformat()


def canonical_sha256(doc):
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def acquisition_record(obs):
    """Sanitized record of how one observation's bytes were acquired, and its SHA-256.

    Derived only from the observation itself, so it can be recomputed from the
    ledger at any time. An approval v2 row pins the SHA-256 of one of these.
    A v1 observation has no ``method``; it is a tool capture.
    """
    method = obs.get("method", TOOL)
    rec = {"seq": obs["seq"], "path": obs["path"], "sha256": obs["sha256"],
           "size_bytes": obs["size_bytes"], "method": method}
    if method == TOOL:
        rec.update(retrieved_on_et=eastern_date(obs["observed"]["retrieved_at_utc"]),
                   http_status=obs["observed"]["http_status"])
    elif method == OPERATOR:
        att = obs["attested"]
        rec.update(acquired_by=att["acquired_by"], downloaded_on_et=att["downloaded_on_et"],
                   date_basis=att["date_basis"], mark_of_web=att["mark_of_web"])
    else:
        raise ValueError(f"unknown acquisition method: {method!r}")
    return rec, canonical_sha256(rec)


def acquired_on(obs):
    rec, _ = acquisition_record(obs)
    return rec.get("downloaded_on_et") or rec.get("retrieved_on_et")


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
    approval_sha, rows = read_approval(path, plan_id, plan_sha, entries)
    return approval_sha, {name: (row["sha256"], row["size_bytes"]) for name, row in rows.items()}


def read_approval(path, plan_id, plan_sha, entries):
    """Validate a v1 or v2 approval. Returns (approval_sha256, {path: row}).

    v1 rows name path, SHA-256 and size and can approve only tool captures.
    v2 rows (DBDP-155) also name the acquisition ``method`` and pin one
    acquisition record by ``acquisition_sha256``. A v1 row comes back with
    method and pin set to None.
    """
    doc = read_json(path)
    if (not isinstance(doc, dict)
            or set(doc) != {"schema_version", "plan_id", "plan_entries_sha256", "basis", "approved"}
            or type(doc["schema_version"]) is not int or doc["schema_version"] not in (1, 2)
            or not isinstance(doc["basis"], str) or not doc["basis"].strip()
            or not isinstance(doc["approved"], list)):
        raise ValueError("approval is not a v1 or v2 approval")
    row_keys = APPROVAL_V1_ROW if doc["schema_version"] == 1 else APPROVAL_V2_ROW
    if doc["plan_id"] != plan_id or doc["plan_entries_sha256"] != plan_sha:
        raise ValueError("approval belongs to a different source set")
    if doc["basis"].lstrip().upper().startswith("DRAFT"):
        raise ValueError("approval is still a draft; record who approved these exact bytes and when")
    if not doc["approved"]:
        raise ValueError("approval names no files; nothing is approved")
    plan_paths = {e["path"] for e in entries}
    approved = {}
    for row in doc["approved"]:
        if (not isinstance(row, dict) or set(row) != row_keys
                or not isinstance(row["sha256"], str) or not SHA256.fullmatch(row["sha256"])
                or type(row["size_bytes"]) is not int or row["size_bytes"] <= 0
                or (doc["schema_version"] == 2
                    and (row["method"] not in (TOOL, OPERATOR) or not isinstance(row["acquisition_sha256"], str)
                         or not SHA256.fullmatch(row["acquisition_sha256"])))):
            raise ValueError(f"malformed approval row: {row!r}")
        if row["path"] not in plan_paths:
            raise ValueError(f"approval names a path that is not in the plan: {row['path']!r}")
        if row["path"] in approved:
            raise ValueError(f"approval names a path twice: {row['path']!r}")
        approved[row["path"]] = {"sha256": row["sha256"], "size_bytes": row["size_bytes"],
                                 "method": row.get("method"), "acquisition_sha256": row.get("acquisition_sha256")}
    return sha256_file(path), approved


LEDGER_V1 = {"schema_version", "plan_id", "plan_entries_sha256", "observations", "failures"}


def new_ledger(plan_id, plan_sha):
    return {"schema_version": 2, "plan_id": plan_id, "plan_entries_sha256": plan_sha,
            "observations": [], "failures": [], "held": []}


def load_ledger(path, plan_id, plan_sha):
    """Load a v1 or v2 ledger and return it as v2.

    A v1 ledger (DBDP-149) is upgraded in memory: ``held`` is added and the
    schema version raised. Its records are kept exactly as they are; a v1
    observation is read as a tool capture. The upgrade reaches disk only when
    a step next writes the ledger.
    """
    if not path.exists():
        return new_ledger(plan_id, plan_sha)
    ledger = read_json(path)
    if not isinstance(ledger, dict) or not (
            (set(ledger) == LEDGER_V1 and ledger["schema_version"] == 1)
            or (set(ledger) == LEDGER_V1 | {"held"} and ledger["schema_version"] == 2)):
        raise ValueError("capture ledger is not a v1 or v2 ledger")
    if ledger["plan_id"] != plan_id or ledger["plan_entries_sha256"] != plan_sha:
        raise ValueError("capture ledger belongs to a different source set; start a new ledger")
    if ledger["schema_version"] == 1:
        if any(set(o) != V1_OBSERVATION for o in ledger["observations"] if isinstance(o, dict)):
            raise ValueError("malformed ledger observation")
        ledger["schema_version"], ledger["held"] = 2, []
    check_ledger(ledger)
    return ledger


def check_attested(obs):
    att = obs["attested"]
    if (not isinstance(att, dict) or set(att) != ATTESTED
            or not isinstance(att["acquired_by"], str) or not att["acquired_by"].strip()
            or not (att["browser"] is None or isinstance(att["browser"], str))
            or att["url_followed"] != obs["plan"]["url"]
            or att["date_basis"] not in DATE_BASES or att["mark_of_web"] not in MARK_OF_WEB
            or att["not_verified"] != NOT_VERIFIED or not isinstance(att["saved_filename"], str)):
        raise ValueError("malformed operator acquisition record")
    downloaded = iso_date(att["downloaded_on_et"], "downloaded_on_et")
    ingested = eastern_date(att["ingested_at_utc"])
    if downloaded > ingested or att["date_basis"] != date_basis(downloaded, ingested):
        raise ValueError("operator acquisition date does not agree with its ingest time")


def check_ledger(ledger):
    seqs = []
    for obs in ledger["observations"]:
        keys = set(obs) if isinstance(obs, dict) else set()
        method = obs.get("method") if keys else None
        if (not (keys == V1_OBSERVATION or (keys == TOOL_OBSERVATION and method == TOOL)
                 or (keys == OPERATOR_OBSERVATION and method == OPERATOR))
                or not SHA256.fullmatch(obs["sha256"]) or type(obs["size_bytes"]) is not int
                or obs["result"] not in ("new", "repeat", "changed-digest")):
            raise ValueError("malformed ledger observation")
        safe_path(obs["path"])
        if method == OPERATOR:
            check_attested(obs)
        if "acquisition" in obs:
            rec, rec_sha = acquisition_record(obs)
            if obs["acquisition"] != rec or obs["acquisition_sha256"] != rec_sha:
                raise ValueError(f"ledger acquisition record does not match its observation: seq {obs['seq']}")
        seqs.append(obs["seq"])
    for fail in ledger["failures"]:
        if set(fail) != {"seq", "path", "plan", "attempted_at_utc", "error"}:
            raise ValueError("malformed ledger failure")
        seqs.append(fail["seq"])
    for held in ledger["held"]:
        if set(held) != {"seq", "path", "reason", "ingested_at_utc"}:
            raise ValueError("malformed ledger hold")
        safe_path(held["path"])
        seqs.append(held["seq"])
    if sorted(seqs) != list(range(1, len(seqs) + 1)):
        raise ValueError("ledger sequence numbers are not contiguous")


def next_seq(ledger):
    return len(ledger["observations"]) + len(ledger["failures"]) + len(ledger["held"]) + 1


def digest_result(ledger, path, digest):
    """``new``, ``repeat`` or ``changed-digest`` across every earlier observation of a path."""
    prior = {o["sha256"] for o in ledger["observations"] if o["path"] == path}
    if not prior:
        return "new"
    return "repeat" if prior == {digest} else "changed-digest"


RESULT_LABELS = {"new": "CAPTURED", "repeat": "REPEAT (same digest, nothing new to archive)",
                 "changed-digest": "REVIEW changed digest; earlier digest kept"}


def write_ledger(path, ledger):
    """Atomic rewrite so a crash never leaves a half-written ledger."""
    tmp = path.with_name(path.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    with tmp.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(ledger, out, sort_keys=True, indent=2)
        out.write("\n")
    os.replace(tmp, path)


class CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """DBDP-175: hold every redirect target to check_url before it is requested.

    urllib resolves the Location header against the current URL and then asks
    this handler for the next request. A target check_url refuses raises here,
    so no request is sent to it and the redirect response's body is not read.
    """

    def __init__(self, allow_loopback_http=False):
        self.allow_loopback_http = allow_loopback_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            check_url(newurl, self.allow_loopback_http)
        except ValueError as exc:
            fp.close()
            raise ValueError(f"redirect refused before it was followed: {exc}") from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def capture_opener(allow_loopback_http=False, transports=None):
    """Opener for capture: https only, plus plain http when the loopback fixture asks.

    No file, ftp or data handler is installed, so those schemes cannot be
    opened at all, and CheckedRedirects applies check_url to each redirect.
    Proxy settings from the environment are honoured as before. ``transports``
    lets the offline tests stand in for the network.
    """
    if transports is None:
        transports = [urllib.request.HTTPSHandler()]
        if allow_loopback_http:
            transports.append(urllib.request.HTTPHandler())
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), *transports, CheckedRedirects(allow_loopback_http),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(),
                    urllib.request.UnknownHandler()):
        opener.add_handler(handler)
    return opener


def http_fetch(url, sink, allow_loopback_http=False, opener=None):
    """GET url, stream the body to sink(chunk). Returns observed facts only.

    The requested URL and every redirect target pass check_url before a
    request is sent to them (DBDP-175).
    """
    check_url(url, allow_loopback_http)
    if opener is None:
        opener = capture_opener(allow_loopback_http)
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "odba-source-capture/1"})
    with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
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


def capture(entries, stage, ledger, fetch=None, now=utc_now, allow_loopback_http=False,
            report=print, save=None):
    """Capture every plan entry. Returns (failed_count, changed_count)."""
    if fetch is None:
        def fetch(url, sink):
            # Redirect targets get the same loopback rule as the plan URLs.
            return http_fetch(url, sink, allow_loopback_http)
    for sub in ("objects", "tmp"):
        (stage / sub).mkdir(parents=True, exist_ok=True)
    failed = changed = 0
    for entry in entries:
        plan_part = {"url": entry["url"], "url_basis": entry["url_basis"]}
        seq = next_seq(ledger)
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
            result = digest_result(ledger, entry["path"], digest)
            changed += result == "changed-digest"
            obs = {"seq": seq, "path": entry["path"], "sha256": digest, "size_bytes": size,
                   "plan": plan_part, "method": TOOL, "result": result,
                   "observed": {"method": "GET", "requested_url": entry["url"], "final_url": final_url,
                                "http_status": status, "retrieved_at_utc": started,
                                "response_headers": headers}}
            obs["acquisition"], obs["acquisition_sha256"] = acquisition_record(obs)
            ledger["observations"].append(obs)
            report(f"{RESULT_LABELS[result]} {entry['path']} sha256 {digest}")
        if save:
            save(ledger)
    return failed, changed


def date_basis(downloaded_on_et, ingested_on_et):
    """Peter's download date is always his statement; this says when it was written down."""
    return DATE_BASES[0] if downloaded_on_et == ingested_on_et else DATE_BASES[1]


def read_mark_of_web(path):
    """Raw ``Zone.Identifier`` stream Windows attached to a download, or None.

    Only NTFS on Windows has it. It can be missing (InPrivate, copied off NTFS,
    synced through OneDrive) and anyone can edit it, so it is corroboration,
    never proof of origin.
    """
    if os.name != "nt":
        return None
    try:
        with open(f"{path}:Zone.Identifier", "rb") as stream:
            raw = stream.read(64 * 1024)
    except OSError:
        return None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8-sig", errors="replace")


def mark_of_web_result(zone_identifier, plan_url):
    """Compare the stream's HostUrl with the plan URL on scheme, host and path.

    Returns only ``matches``, ``differs`` or ``absent``; the raw URLs are never
    stored. ReferrerUrl is never read: a referrer is not a download URL. The
    query and fragment are not compared; ports and percent-encoding are
    normalized before the path is compared. Edge ends the HostUrl value with a
    NUL terminator (DBDP-178), so trailing NULs are dropped. A missing or empty
    HostUrl is ``absent``; a nonempty one that is only NULs, or that still has
    a NUL anywhere after the trailing ones are dropped, ``differs``.
    """
    host_url = None
    for line in (zone_identifier or "").splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip().casefold() == "hosturl":
            host_url = value.strip()
    if not host_url:
        return "absent"
    host_url = host_url.rstrip("\x00").strip()
    if not host_url or "\x00" in host_url:
        return "differs"

    def parts(url):
        split = urllib.parse.urlsplit(url)
        scheme = split.scheme.lower()
        port = split.port or {"https": 443, "http": 80}.get(scheme)
        return scheme, split.hostname, port, urllib.parse.unquote(split.path)
    try:
        return "matches" if parts(host_url) == parts(plan_url) else "differs"
    except ValueError:
        return "differs"


def edge_name_matches(saved, expected):
    """The plan's file name, or that name with the `` (N)`` Edge adds when a name is taken."""
    if saved == expected:
        return True
    plan_name = PurePosixPath(expected)
    pattern = re.escape(plan_name.stem) + r" \(\d{1,4}\)" + re.escape(plan_name.suffix)
    return re.fullmatch(pattern, saved) is not None


def plan_folders(entries):
    """Every folder a plan path names, as case-folded component tuples."""
    folders = set()
    for entry in entries:
        parts = PurePosixPath(entry["path"]).parts[:-1]
        folders.update(tuple(p.casefold() for p in parts[:n]) for n in range(1, len(parts) + 1))
    return folders


def check_saved_location(source, stage, entries):
    """Refuse a saved file inside the checkout, the stage or any plan folder.

    Checked on both the path as given and the fully resolved path (``..`` and
    symlinks followed), so a link cannot carry a working-tree file in.
    """
    given = Path(os.path.abspath(source))
    resolved = Path(source).resolve(strict=True)
    if not resolved.is_file():
        raise ValueError(f"saved file is not a regular file: {source}")
    folders = plan_folders(entries)
    for candidate in (given, resolved):
        if candidate.is_relative_to(REPO_ROOT):
            raise ValueError("saved file is inside the repository checkout; save downloads outside it")
        if candidate.is_relative_to(stage.resolve()):
            raise ValueError("saved file is inside the staging folder; save downloads outside it")
        dirs = [p.casefold() for p in candidate.parent.parts]
        for end in range(1, len(dirs) + 1):
            for start in range(end):
                if tuple(dirs[start:end]) in folders:
                    raise ValueError(f"saved file is inside a folder named in the plan ({'/'.join(dirs[start:end])}); "
                                     "save downloads to a separate inbox")
    return resolved


def clean_text(value, what, required):
    if value is None and not required:
        return None
    if (not isinstance(value, str) or not value.strip() or len(value) > 100
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError(f"{what} must be plain text of 1 to 100 characters")
    return value.strip()


def capture_manual(entry, entries, ledger, stage, source, acquired_by, downloaded_on, browser=None,
                   now=utc_now, read_motw=read_mark_of_web, report=print):
    """Bring one file Peter downloaded himself into the stage and the ledger.

    Never sends a request. Every refusal raises ValueError (or OSError) before
    any bytes reach ``objects/`` and before the ledger changes. A mark-of-the-web
    URL that differs from the plan URL is held: recorded under ``held``, not
    staged, never approval-eligible. Returns 0 (new or identical repeat) or
    EXIT_REVIEW (changed digest, or held).
    """
    path = entry["path"]
    acquired_by = clean_text(acquired_by, "--acquired-by", True)
    browser = clean_text(browser, "--browser", False)
    downloaded = iso_date(downloaded_on, "--downloaded-on")
    resolved = check_saved_location(source, stage, entries)
    expected_name = PurePosixPath(path).name
    if not edge_name_matches(resolved.name, expected_name):
        raise ValueError(f"saved file name {resolved.name!r} is not {expected_name!r} "
                         "(or that name with an Edge ' (N)' suffix); was the wrong file picked?")
    if not any(f["path"] == path for f in ledger["failures"]):
        raise ValueError(f"no recorded tool failure for {path}; run capture first and record why a "
                         "manual download is needed")
    ingested = now()
    ingested_et = eastern_date(ingested)
    if downloaded > ingested_et:
        raise ValueError(f"download date {downloaded} is after today's Eastern date {ingested_et}")
    zone_identifier = read_motw(resolved)

    for sub in ("objects", "tmp"):
        (stage / sub).mkdir(parents=True, exist_ok=True)
    tmp = stage / "tmp" / f"manual-{os.getpid()}.part"
    if tmp.exists():
        tmp.unlink()
    digest, size, head = hashlib.sha256(), 0, b""
    try:
        before = resolved.stat().st_size
        with resolved.open("rb") as src, tmp.open("xb") as out:
            while chunk := src.read(CHUNK):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("saved file exceeds the size cap")
                if len(head) < 512:
                    head += chunk[:512]
                digest.update(chunk)
                out.write(chunk)
        if size == 0:
            raise ValueError("saved file is empty")
        if resolved.stat().st_size != before or before != size:
            raise ValueError("saved file changed while it was being read")
        if looks_like_error_page(path, head):
            raise ValueError("saved file looks like an HTML page, not the expected source format")
        hexdigest = digest.hexdigest()
        if sha256_file(tmp) != hexdigest:
            raise ValueError("bytes changed on disk while staging")
        mark = mark_of_web_result(zone_identifier, entry["url"])
        if mark == "differs":
            ledger["held"].append({"seq": next_seq(ledger), "path": path, "ingested_at_utc": ingested,
                                   "reason": "mark-of-the-web download URL differs from the plan URL "
                                             "(scheme, host or path)"})
            report(f"HELD mark-of-web differs {path}: not staged and not approval-eligible; "
                   "download it again from the plan URL")
            return EXIT_REVIEW
        target = stage / "objects" / hexdigest
        if target.exists():
            if sha256_file(target) != hexdigest or target.stat().st_size != size:
                raise ValueError(f"staged object is corrupt: {hexdigest}")
        else:
            os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()
    result = digest_result(ledger, path, hexdigest)
    obs = {"seq": next_seq(ledger), "path": path, "sha256": hexdigest, "size_bytes": size,
           "plan": {"url": entry["url"], "url_basis": entry["url_basis"]}, "method": OPERATOR,
           "result": result,
           "attested": {"acquired_by": acquired_by, "browser": browser, "url_followed": entry["url"],
                        "downloaded_on_et": downloaded, "date_basis": date_basis(downloaded, ingested_et),
                        "saved_filename": resolved.name, "ingested_at_utc": ingested,
                        "mark_of_web": mark, "not_verified": list(NOT_VERIFIED)}}
    obs["acquisition"], obs["acquisition_sha256"] = acquisition_record(obs)
    ledger["observations"].append(obs)
    label = "CAPTURED (operator download)" if result == "new" else RESULT_LABELS[result]
    report(f"{label} {path} sha256 {hexdigest} downloaded {downloaded} ({obs['attested']['date_basis']}, "
           f"mark-of-web {mark})")
    return EXIT_REVIEW if result == "changed-digest" else 0


def staged_object(stage, digest, size):
    path = stage / "objects" / digest
    if not path.is_file() or path.stat().st_size != size or sha256_file(path) != digest:
        raise ValueError(f"staged object missing or corrupt: {digest}")
    return path


def approved_objects(ledger, rows, entries, report=print):
    """Check the approval against the ledger before any AWS role is opened.

    Returns {digest: size} for the approved bytes only. Fails closed when an
    approved path was never captured with exactly its approved digest and size.
    A v1 row can approve only a tool capture. A v2 row must pin, by its
    ``acquisition_sha256`` recomputed from the ledger, one acquisition of
    exactly that path, digest, size and method.
    Repeat or changed observations stay in the ledger; they are never eligible.
    """
    pins = {acquisition_record(o)[1]: o for o in ledger["observations"]}
    problems = []
    for name, row in sorted(rows.items()):
        digest, size = row["sha256"], row["size_bytes"]
        same = [o for o in ledger["observations"]
                if o["path"] == name and o["sha256"] == digest and o["size_bytes"] == size]
        if row["acquisition_sha256"] is None:
            if not same:
                problems.append(f"approved bytes never captured: {name} sha256 {digest}")
            elif not any(o.get("method", TOOL) == TOOL for o in same):
                problems.append(f"a v1 approval cannot approve an operator download: {name}; "
                                "use a v2 row that pins the acquisition")
            continue
        pinned = pins.get(row["acquisition_sha256"])
        if pinned is None:
            problems.append(f"approval pin matches no acquisition in the ledger: {name}"
                            + ("" if same else f"; approved bytes never captured: sha256 {digest}"))
        elif (pinned["path"], pinned["sha256"], pinned["size_bytes"], pinned.get("method", TOOL)) != (
                name, digest, size, row["method"]):
            problems.append(f"approval pin points to a different path, digest, size or method: {name}")
    if problems:
        raise ValueError("; ".join(problems))
    approved = {name: (row["sha256"], row["size_bytes"]) for name, row in rows.items()}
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
    so a person decides. Every draft is v2 (DBDP-155 rev2 Change 2, confirmed
    by Dot in c11032): each row also names its method and pins its one
    acquisition, for tool and operator rows alike, and a path whose digest was
    acquired more than once is left out with the candidate dates, so a person
    picks which acquisition's date stands. v1 approvals issued earlier stay
    readable and usable for tool captures.
    Returns (draft, left_out_count).
    """
    pinned = True
    rows, left_out = [], 0
    for entry in entries:
        found = [o for o in ledger["observations"] if o["path"] == entry["path"]]
        seen = {(o["sha256"], o["size_bytes"]) for o in found}
        if len(seen) == 1 and (not pinned or len(found) == 1):
            digest, size = seen.pop()
            row = {"path": entry["path"], "sha256": digest, "size_bytes": size}
            if pinned:
                row.update(method=found[0].get("method", TOOL), acquisition_sha256=acquisition_record(found[0])[1])
            rows.append(row)
        else:
            left_out += 1
            if not seen:
                why = "never captured"
            elif len(seen) > 1:
                why = f"{len(seen)} different digests; choose one"
            else:
                why = "choose acquisition; same digest acquired " + "; ".join(
                    f"seq {o['seq']} {o.get('method', TOOL)} on {acquired_on(o)} "
                    f"acquisition_sha256 {acquisition_record(o)[1]}" for o in found)
            report(f"LEFT OUT {entry['path']}: {why}")
    draft = {"schema_version": 2, "plan_id": plan_id, "plan_entries_sha256": plan_sha,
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
    for step in ("capture", "capture-manual", "propose-approval", "upload", "verify"):
        sub = subs.add_parser(step)
        if step in ("capture", "capture-manual", "upload"):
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
        if step == "capture-manual":
            sub.add_argument("--path", required=True, help="the plan path this download is for")
            sub.add_argument("--file", type=Path, required=True,
                             help="the file Peter saved, outside the repo, the stage and OneDrive")
            sub.add_argument("--acquired-by", required=True, help="who downloaded it")
            sub.add_argument("--downloaded-on", required=True, help="Eastern calendar date, YYYY-MM-DD")
            sub.add_argument("--browser", help="browser and version, as typed")
    a = p.parse_args(argv)
    try:
        eastern_zone()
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
        if a.step == "capture-manual":
            if a.ledger.resolve().is_relative_to(a.stage.resolve()):
                raise ValueError("keep the ledger outside the staging folder")
            parent_exists(a.ledger)
            if not a.ledger.exists():
                raise ValueError("no capture ledger; a manual download needs a recorded tool failure first")
            ledger = load_ledger(a.ledger, plan_id, plan_sha)
            entry = next((e for e in entries if e["path"] == a.path), None)
            if entry is None:
                raise ValueError(f"--path is not a plan path: {a.path!r}")
            code = capture_manual(entry, entries, ledger, a.stage, a.file, a.acquired_by, a.downloaded_on,
                                  a.browser, now=utc_now, read_motw=read_mark_of_web)
            write_ledger(a.ledger, ledger)
            print(f"Ledger SHA-256 {sha256_file(a.ledger)}")
            if code:
                print("REVIEW: see the REVIEW or HELD line. Nothing is archived until Peter approves "
                      "exact bytes.", file=sys.stderr)
            else:
                print("PASS operator download recorded; nothing is archived until Peter approves these "
                      "exact bytes")
            return code
        if not a.ledger.exists():
            raise ValueError("no capture ledger; run capture first")
        ledger = load_ledger(a.ledger, plan_id, plan_sha)
        if {o["path"] for o in ledger["observations"] + ledger["held"]} - {e["path"] for e in entries}:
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
        approval_sha, rows = read_approval(a.approval, plan_id, plan_sha, entries)
        approved = {name: (row["sha256"], row["size_bytes"]) for name, row in rows.items()}
        objects = approved_objects(ledger, rows, entries)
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
