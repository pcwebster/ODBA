# =============================================================================
# ODBA — Open Defense Budget Analytics
# FY2027 Budget ETL Script
# =============================================================================
# Parses DoD Comptroller budget files and outputs a unified Parquet dataset.
#
# Handles:
#   XML — Procurement (P-1)  :  02_Procurement/
#   XML — RDT&E (R-1)        :  03_RDT_and_E/
#   JSON — O&M (O-1)         :  01_Operation_and_Maintenance/
#   JSON — DWCF (RF-1)       :  06_Defense_Working_Capital_Fund/
#   JSON — DHP               :  09_Defense_Health_Program/
#
# JSON parsing:
#   JSON files parsed at line-item level via Grid/Rows structure.
#   Values in source JSON are in thousands; converted to millions here.
#   Aggregate volume files (OM_Volume1_Part1.json etc.) are skipped to
#   avoid double-counting individual agency files.
#
# Output: output/fact_budget_line_items.parquet
# =============================================================================

import os
import re
import sys
import csv
import json
import shutil
import hashlib
import unicodedata
import defusedxml.ElementTree as ET  # DBDP-39: defense-in-depth against XXE/entity-expansion
from decimal import Decimal
from pathlib import Path

import pandas as pd

from op32_codes import FIELDS as OP32_FIELDS, FILENAME as OP32_FILENAME, SOURCE as OP32_SOURCE
import op5_o1  # DBDP-143: OP-5 budget activity and SAG from the O-1

# ── Paths ─────────────────────────────────────────────────────────────────────
SCRIPT_DIR   = Path(__file__).parent.resolve()
DATA_DIR     = SCRIPT_DIR
OUTPUT_DIR   = SCRIPT_DIR / "output"
OUTPUT_FILE  = OUTPUT_DIR / "fact_budget_line_items.parquet"
MANIFEST_FILE = SCRIPT_DIR / "data" / "source_manifest.json"
COVERAGE_FILE = SCRIPT_DIR / "data" / "cost_coverage.json"

# ── XML Namespaces ────────────────────────────────────────────────────────────
JB_NS   = "http://www.dtic.mil/comptroller/xml/schema/022009/jb"
PROC_NS = "http://www.dtic.mil/comptroller/xml/schema/20100219/procurement"

# ── Column order (matches Project Charter schema) ────────────────────────────
COLUMNS = [
    "record_id",
    "budget_year", "budget_cycle", "submission_date",
    "service_agency_name", "service_agency_acronym",
    "appropriation_code", "appropriation_name", "appropriation_type",
    "exhibit_type",
    "source_file", "file_format",
    "data_lifecycle_stage",
    "line_item_number", "line_item_title",
    "budget_activity_number", "budget_activity_title",
    "budget_sub_activity_number", "budget_sub_activity_title",
    "program_element",
    "cost_all_prior_years", "cost_prior_year", "cost_current_year",
    "cost_fy2027", "cost_fy2028", "cost_fy2029", "cost_fy2030", "cost_fy2031",
    "cost_units",
    "description", "justification",
    "usaspending_federal_account", "program_activity_code", "treasury_account_symbol",
    # DBDP-94 schema-foundation batch (c10315): appended at end, 34 -> 37
    "funding_type", "funding_type_signal", "data_vintage",
    # DBDP-102 B1-1 (c10365 §2, AR c10430): additive FY2026 request-year
    # figure, appended per the c10315 precedent (37 -> 38). Originally forced
    # 100%-null on FY27 rows by the coverage assertion; that exclusion is
    # SUPERSEDED by DBDP-118 (c10576 §2, amendment text ratified in AR c10619)
    # — it now also carries FY27's current-year estimate of FY2026.
    "cost_fy2026",
    # DBDP-118 B-FY25 (c10576 §2; AR PASS c10619): additive FY2025 anchor,
    # appended per the same precedent (38 -> 39). Populated by the BACKWARD
    # legs of the submission-anchored mapping — FY27 rows via py (actuals),
    # FY26 rows via cy (estimates) — never by a parser writing it directly.
    "cost_fy2025",
]

# ── DBDP-102 cost-column coverage (c10365 §2; AR c10430) ─────────────────────
# Absolute (year-named) cost columns governed by data/cost_coverage.json.
# Structural absence is DECLARED there and VERIFIED uniform by the coverage
# assertion — never inferred from nulls. Relative columns (cost_prior_year,
# cost_current_year, …) keep per-submission semantics and are not governed.
ABSOLUTE_COST_COLUMNS = [
    "cost_fy2025",                                    # DBDP-118 (c10576 §2)
    "cost_fy2026", "cost_fy2027", "cost_fy2028",
    "cost_fy2029", "cost_fy2030", "cost_fy2031",
]

# ── DBDP-118 declared FY coverage window (c10576 §3; AR c10619 note c) ────────
# A fiscal year earns an ABSOLUTE column iff it lies within the platform's
# declared coverage window. The floor cites the COMMITTED "FY25–FY27" Phase 2
# objective; the ceiling is the FY27 FYDP horizon. These are SCOPE constants:
# extending the floor is Peter's scope decision, never an implementer edit.
#
# The window makes the c10529 hard-fail rule and the stopping rule two
# DISTINCT, DECLARED branches (AR c10619 binding note c) — see map_year_slots:
#   (i)  in-window  + target column missing from COLUMNS -> HARD-FAIL (schema bug)
#   (ii) below-floor                                     -> declared policy NO-OP
# Never a general "swallow missing targets" path: the two cases are
# distinguishable in code, which is what TC-118-G2 / Amendment 118-E test.
FY_COVERAGE_FLOOR   = 2025
FY_COVERAGE_CEILING = 2031

# ── DBDP-94 enums / fixed maps (c10315 §1, c10321; DBDP-86 c10274 grammar) ────
# Six-value lifecycle enum (c10321: Apportioned lands ahead of its data).
LIFECYCLE_STAGES = {
    "Budget Request", "Enacted", "Apportioned",
    "Reprogrammed", "Obligated", "Outlayed",
}
# funding_type domain (DBDP-86 c10274 §1) — all rows NULL until the B5
# classifier lands; no default, ever.
FUNDING_TYPES = {"discretionary", "mandatory", "reconciliation"}
# funding_type_signal grammar (c10274 §2) — enforced by the resident
# TC-FT guards; vacuous while all signals are NULL.
SIGNAL_METHODS     = {"red_text", "section_header", "account_marker", "none_found"}
SIGNAL_CONFIDENCES = {"high", "medium", "low"}
# Fixed confidence map (c10274; revisable ONLY via an approved DBDP-86
# AC amendment per DBDP-85 c10299 A3 — never by implementer judgment).
SIGNAL_CONFIDENCE_MAP = {
    "red_text": "high", "section_header": "high",
    "account_marker": "medium", "none_found": "medium",
}
# method -> funding_type (c10274 §3); account_marker resolves per the
# marker table, which must exist + be validated before that method ships.
SIGNAL_METHOD_VALUE_MAP = {
    "red_text": "reconciliation", "section_header": "mandatory",
    "none_found": "discretionary",
}

# ── JSON aggregate files to skip (they duplicate individual agency files) ─────
JSON_AGGREGATE_FILES = {
    "OM_Volume1_Part1.json",
    "OM_Volume1_Part_2.json",
    "Volume_2.json",
    "O-1_Summary.json",
    "Summary_by_Agency.json",
    "Overview_Exhibit.json",
    "OP-32A_Summary.json",
}

# ── DBDP-153: exhibits that O&M file-level metadata records come from ─────────
# Peter c11149: each of the 20 file-level records under 01_Operation_and_
# Maintenance is typed as the exhibit its original source names, never OP-5.
# The source names it in GeneratedOutput.Name (Type "Exhibit"); trailing
# spaces in the source ("ENV-30 ") are trimmed for the type only, while
# record_id and line_item_title keep the raw Name byte for byte. Service_
# Support.json names itself "SOF" (Code OP34Cover; its PDF is "Service-
# Provided Support and Enabling Capabilities to United States Special
# Operations Forces"), so "SOF" is the source's own label, not an invented
# numbered code (Dot c11145). Anything else fails the post-run enum check.
OM_FILE_LEVEL_EXHIBITS = frozenset({
    "ENV-30", "OP-31", "OP-34", "OP-8", "PB-15", "PB-24", "PB-28", "PB-31Q",
    "PB-61", "SOF",
})

# Post-run enum (DBDP-68), widened by DBDP-153 with the file-level exhibits.
VALID_EXHIBIT_TYPES = frozenset(
    {"P-40", "R-2", "OP-5", "RF-1", "DHP", "DHP-J-Book", "DHP-SMR"}
    | OM_FILE_LEVEL_EXHIBITS)


def om_file_level_exhibit(output):
    """DBDP-153: the exhibit an O&M file-level source names for itself.

    Returns the trimmed Name only when the source is an Exhibit and the name
    is one of OM_FILE_LEVEL_EXHIBITS; anything else, including a name that is
    valid for another parser (R-2, OP-5, ...), is "Unknown", which the
    post-run enum check rejects (Dot, PR #43 round 1, item 1).
    """
    if not isinstance(output, dict) or output.get("Type") != "Exhibit":
        return "Unknown"
    name = output.get("Name")
    if not isinstance(name, str) or name.strip() not in OM_FILE_LEVEL_EXHIBITS:
        return "Unknown"
    return name.strip()


# ── Grid codes that contain line-item data in JSON exhibits ───────────────────
JSON_TARGET_GRIDS = {"Op5Part1", "OP53a"}

# DBDP-103 c10469 §1 (AR-cleared c10488a): FY26 DHP arrives as consolidated
# grid-JSON volumes on the SAME engine as OP-5 — no new parser, and the MHS
# SpreadsheetML path is not invoked (zero MHS files exist in FY26).
# File-scoped extra targets: Vol III's record source is OP32AGrid (object-
# class grain). Vols I–II needs no addition — its OP53a rows are already a
# target. Every other DHP grid (SAG*, FinaSumm, PersSumm, DHPPB11 …)
# re-presents the same dollars and is deliberately NOT targeted — that is
# the anti-double-count.
DHP_FILE_TARGET_GRIDS = {
    "00-DHP_Vol_III_PB26.json": {"OP32AGrid"},
}

# DBDP-103 AC-3 (c10380/c10469): DHPPB11 is a CONTROL-ONLY grid living inside a
# `parsed` file. It is an all-years PY/CY/BY matrix and must never be a record
# source nor summed across years — it is column-filtered to the FY26 request
# column (By1), whose identity is anchored by the published In-House Care
# subtotal. Its own "DHP Operations and Maintenance" subtotal is the
# independent same-universe cross-check against the OP53a parse.
DHP_CONTROL_GRID = {
    "00-DHP_Vols_I_and_II_PB26.json": {
        "grid": "DHPPB11",
        "request_column": "By1",
        "anchor_row_contains": "Subtotal In-House Care",
        "anchor_value_k": 10731135.0,      # pins By1 as the FY26 request column
        "matrix_column_total_k": 55032835.0,
        "om_subtotal_row_contains": "Subtotal DHP Operations and Maintenance",
    },
}


# =============================================================================
# Shared Helpers
# =============================================================================

def local_name(tag):
    """Strip XML namespace from a tag: '{ns}foo' → 'foo'."""
    return tag.split("}")[1] if "}" in tag else tag


def elem_text(element, tag, ns=None):
    """Return stripped text of a direct child element, or '' if absent."""
    child = element.find(f"{{{ns}}}{tag}") if ns else element.find(tag)
    if child is not None and child.text:
        return child.text.strip()
    return ""


def to_float(val):
    """Parse a string to float; return None on failure."""
    if not val:
        return None
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return None


def make_id(*parts):
    """Generate a short stable record ID from key fields.

    DBDP-72 (via DBDP-94 c10315): 20-hex leading truncation (80 bits) of the
    same MD5 over the same inputs as at cc5a594 — so every new ID's first 12
    hex equal the old ID (the SB3 prefix-equality migration property).
    usedforsecurity=False: non-cryptographic use (Bandit B324 / FIPS).
    """
    key = "|".join(str(p) for p in parts)
    return hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()[:20]


def norm_key(v):
    """Normalize one discriminator component (DBDP-106 c10434 §3).

    None/NaN -> ""; else str -> Unicode NFC -> collapse internal whitespace
    runs to a single space -> strip. NO case folding (case is content).
    """
    if v is None or (isinstance(v, float) and v != v):
        return ""
    s = unicodedata.normalize("NFC", str(v))
    return re.sub(r"\s+", " ", s).strip()


def make_content_id(*parts):
    """Content-derived record ID for the re-keyed families (DBDP-106 c10434).

    Same hash/output contract as make_id (DBDP-72: MD5 usedforsecurity=False,
    20-hex leading truncation, "|" join) over NORMALIZED components with NO
    positional input of any kind. A component containing "|" is ambiguous key
    material -> hard-fail (c10434 §3; none exist at base — future-data guard).
    """
    normed = [norm_key(p) for p in parts]
    for n in normed:
        if "|" in n:
            print(f"  [FATAL] record-id key component contains '|' — ambiguous "
                  f"key material (DBDP-106 c10434 §3): {n!r} in {normed!r}")
            sys.exit(1)
    key = "|".join(normed)
    return hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()[:20]


ANCHOR_CALIBRATION_FILE = SCRIPT_DIR / "data" / "fy25_anchor_calibration.json"

# Populated by map_year_slots(); reported by main() so a run always states how
# many backward anchors it wrote, skipped below floor, or withheld for want of
# a verified calibration entry. Silence is never an option (c10576 §5).
ANCHOR_EVENTS = {}


def load_anchor_calibration(path=None):
    """Load the DBDP-118 backward-anchor calibration ledger (Amendment 118-F).

    Returns {source_file: {"py": bool, "cy": bool, "entry": key}} — the
    per-file, per-leg activation decision, derived ONLY from entries the
    calibration tool marked verified. Hard-fails on a missing or malformed
    ledger: backward anchoring without a calibration receipt is exactly the
    assume-then-anchor failure the gate exists to prevent, so "no ledger"
    must stop the run rather than quietly fall back to relative-only.
    """
    path = Path(path) if path else ANCHOR_CALIBRATION_FILE
    if not path.exists():
        print(f"  [FATAL] backward-anchor calibration ledger not found: {path}"
              f" — DBDP-118 anchoring requires a committed verification receipt "
              f"(c10576 §5 / Amendment 118-F); rebuild with "
              f"tools/build_anchor_calibration.py")
        sys.exit(1)
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if doc.get("_schema") != "odba/dbdp-118/anchor-calibration/1":
        print(f"  [FATAL] calibration ledger {path.name}: unexpected _schema "
              f"{doc.get('_schema')!r}")
        sys.exit(1)
    activation = {}
    for entry in doc.get("entries", []):
        required = {"format_variant", "budget_year", "expected_py_target",
                    "expected_cy_target", "py_leg_outcome", "cy_leg_outcome",
                    "source_files", "verified_files"}
        missing = sorted(required - set(entry))
        if missing:
            print(f"  [FATAL] calibration ledger: entry missing field(s) {missing}")
            sys.exit(1)
        key = f"{entry['format_variant']}|{entry['budget_year']}"
        verified = set(entry["verified_files"])
        for fname in entry["source_files"]:
            # a file activates a leg only if the ENTRY verified that leg AND
            # the file's own label reading agreed with the entry
            ok = fname in verified
            activation[fname] = {
                "py": ok and entry["py_leg_outcome"] == "verified",
                "cy": ok and entry["cy_leg_outcome"] == "verified",
                "entry": key,
                "budget_year": int(entry["budget_year"]),
            }
    return activation


def _anchor_note(kind):
    ANCHOR_EVENTS[kind] = ANCHOR_EVENTS.get(kind, 0) + 1


def map_year_slots(records, manifest, calibration=None):
    """Submission-anchored year mapping (DBDP-103 c10529 §1; AR CONCUR c10531).

    Every absolute year slot is anchored by the row's manifest budget_year Y:
        by1 -> cost_fy(Y)    by2 -> cost_fy(Y+1)   ...   by5 -> cost_fy(Y+4)
    replacing the former FY27-anchored slot constants. Parsers emit raw slot
    values in `_by_slots`; this single callable — the ONLY placement path in
    production, so a test hook exercising it exercises what production does
    (c10533 leg 4) — assigns them.

    Properties that matter:
      • Regression safety is STRUCTURAL, not tested-in: for Y=2027 the rule
        reproduces the old constants exactly (by1→fy2027 … by5→fy2031), so
        FY27 rows stay byte-identical and AC-4 needs no further amendment.
      • A populated slot whose target column is absent from COLUMNS is a
        HARD-FAIL naming year/slot/column — never a silent drop or fallback
        (a missing column is a schema+declaration event, c10529 §1).
      • Absent source elements arrive as None and are skipped; an EXPLICIT
        source zero arrives as 0.0 and is captured as 0.0 — nulling it would
        fabricate structural absence (c10529 §2; c10533 CV-01 leg 4).
      • Relative columns (cost_prior_year / cost_current_year /
        cost_all_prior_years) keep per-submission semantics — untouched. The
        DBDP-118 backward anchors are COPIES of them, so conservation is an
        IDENTITY (TC-118-ID1), not a tolerance.

    DBDP-118 (c10576 §2; AR PASS c10619) adds the two BACKWARD legs, making
    the mapping bidirectional:
        cy -> cost_fy(Y-1)      py -> cost_fy(Y-2)
    Each backward leg passes two independent gates before it writes:
      1. THE WINDOW (AR c10619 note c) — two declared branches, never one
         swallow-everything path:
           • target FY below FY_COVERAGE_FLOOR -> NOT ATTEMPTED by declared
             policy; the value stays in its relative column, no error.
           • target FY inside the window but its column absent from COLUMNS
             -> HARD-FAIL naming year, slot and column (the c10529 rule).
      2. THE CALIBRATION GATE (c10576 §5; Amendment 118-F) — the row's source
         file must resolve to a ledger entry that VERIFIED this leg against
         published source labels. Unverified => relative-only, zero anchors.
    """
    calibration = {} if calibration is None else calibration
    for r in records:
        slots = r.pop("_by_slots", None)
        source = r.get("source_file")
        entry = source_entry(manifest, source)
        if entry is None:
            if slots is None and not any(
                    r.get(c) is not None for c in ("cost_prior_year",
                                                   "cost_current_year")):
                continue
            print(f"  [FATAL] year mapping: {source!r} has no "
                  f"manifest entry — cannot anchor its year slots (DBDP-103)")
            sys.exit(1)
        year = int(entry["budget_year"])

        # ── forward legs (DBDP-103 c10529 §1) — unchanged ──────────────────
        for n, value in enumerate(slots or (), start=1):
            if value is None:
                continue          # absent element — not a published value
            col = f"cost_fy{year + n - 1}"
            if col not in COLUMNS:
                print(f"  [FATAL] year mapping: submission year {year} slot "
                      f"BY{n} maps to column {col!r}, which does not exist in "
                      f"COLUMNS — a new year requires an additive column plus "
                      f"its coverage declaration, never a silent drop "
                      f"(DBDP-103 c10529 §1)")
                sys.exit(1)
            r[col] = value

        # ── backward legs (DBDP-118 c10576 §2) ────────────────────────────
        act = calibration.get(source)
        for leg, rel_col, target_fy in (("cy", "cost_current_year", year - 1),
                                        ("py", "cost_prior_year",  year - 2)):
            value = r.get(rel_col)
            if value is None:
                continue          # authentic absence — nothing published
            # gate 1, branch (ii): below the declared floor — policy no-op
            if target_fy < FY_COVERAGE_FLOOR:
                _anchor_note(f"below_floor_{leg}")
                continue
            if target_fy > FY_COVERAGE_CEILING:
                print(f"  [FATAL] year mapping: submission year {year} slot "
                      f"{leg.upper()} maps to FY{target_fy}, above the declared "
                      f"ceiling FY{FY_COVERAGE_CEILING} — extending the window "
                      f"is a scope decision, never a silent drop (c10576 §3)")
                sys.exit(1)
            # gate 2: per-family/variant/year calibration (verify-then-anchor)
            if not (act and act.get(leg)):
                _anchor_note(f"uncalibrated_{leg}")
                continue
            # gate 1, branch (i): in-window, column must exist
            col = f"cost_fy{target_fy}"
            if col not in COLUMNS:
                print(f"  [FATAL] year mapping: submission year {year} slot "
                      f"{leg.upper()} maps to column {col!r} (FY{target_fy}, "
                      f"inside the declared window FY{FY_COVERAGE_FLOOR}–"
                      f"FY{FY_COVERAGE_CEILING}), which does not exist in "
                      f"COLUMNS — an in-window year requires an additive column "
                      f"plus its coverage declaration, never a silent drop "
                      f"(DBDP-103 c10529 §1; AR c10619 note c branch i)")
                sys.exit(1)
            if r.get(col) is not None:
                print(f"  [FATAL] year mapping: backward leg {leg.upper()} for "
                      f"submission year {year} would overwrite {col!r} — a "
                      f"forward and a backward leg must never collide on one row")
                sys.exit(1)
            r[col] = value
            _anchor_note(f"anchored_{leg}")
    return records


def check_discriminator_collisions(all_records):
    """DBDP-106 c10434 §4 collision rule — hard-fail, no silent collapse.

    Groups the three re-keyed families' records by their normalized
    discriminator tuple (stashed at parse time as _disc_key/_disc_family).
    Any group with >1 row is a genuine natural-key duplicate: print the
    family, source_file, full key tuple, and one identifying line per
    colliding row, then abort. NO ordinal or positional tiebreaker exists
    in any form — a future content-identical pair stops the pipeline and
    names itself (the c10431 latent needs-peter trigger; Peter's call,
    never the code's).
    Returns the list of collision messages (empty = pass) so tests can
    exercise the same callable; main() aborts on non-empty.
    """
    groups = {}
    for r in all_records:
        fam = r.get("_disc_family")
        if fam:
            groups.setdefault((fam, r["_disc_key"]), []).append(r)
    msgs = []
    for (fam, key), rows in groups.items():
        if len(rows) > 1:
            lines = "; ".join(
                f"title={r.get('line_item_title')!r} cost_fy2027={r.get('cost_fy2027')!r}"
                for r in rows)
            msgs.append(f"{fam} collision in {rows[0].get('source_file')}: "
                        f"key={key!r} -> {len(rows)} rows [{lines}]")
    return msgs


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# ── DBDP-103 B1-2: manifest registry contract (c10469 §3; AR c10488(c)) ──────
# The manifest carries FIVE file-grain facts under one enforcement pattern:
# {acquisition_date, lifecycle_stage, budget_year, ingest_status, sha256} —
# required at registration, hard-fail on missing entry/field, each consumed
# by a named assertion.
#   budget_year    — int; the ONLY source of a row's budget_year from B1-2
#                    forward. FY26 file headers are proven unreliable
#                    (recycled BY=2024/2025 templates, c10373) — never trust
#                    file metadata (AR c10430 note b, discharged here).
#   ingest_status  — parsed          : a record source
#                    control-only    : opened for control totals only
#                    overlap-skipped : aggregate; skipped to avoid double-count
#                    unsupported-taggedpdf : adobe:ns pseudo-XML (B4-class)
#                  Only `parsed` files may emit records — asserted post-parse.
INGEST_STATUSES = {"parsed", "control-only", "overlap-skipped",
                   "unsupported-taggedpdf"}
RECORD_EMITTING_STATUS = "parsed"

# ── DBDP-154: the registry is keyed by submission year + path ────────────────
# Peter c11151 (design: Dot c11137/c11142; build c11157). Each entry lives
# under "<budget_year>:<path>", path relative to the ETL data root (PB27 at
# the root, PB26 under FY2026/). Identity is (budget_year, path); SHA-256 is
# integrity evidence, never identity. Every entry also names its
# `source_file`: the record-lineage name that record_id, data_vintage and
# every per-record join have always used (the legacy basename key, carried
# forward unchanged by tools/dbdp154_rekey_manifest.py). Two rules keep that
# name safe:
#   * it is unique across the registry (load-time hard stop), so a record's
#     source_file reaches exactly one entry;
#   * a LEGACY lookup by a bare file name (manifest[name]) refuses a name that
#     is also the on-disk basename of a different entry: that reference is
#     ambiguous and fails explicitly instead of picking one (c11142).
# File discovery and the integrity gate resolve on-disk files by path, never
# by basename; parsers still name records after the file they open, and the
# ETL hard-stops if that name is not the entry's registered source_file.
MANIFEST_KEY_RE = re.compile(r"^(\d{4}):(.+)$")
MANIFEST_IDENTITY_FIELDS = ("path", "source_file")


class ManifestError(Exception):
    """The registry breaks the DBDP-154 identity contract."""


class AmbiguousSourceReference(ManifestError):
    """A legacy file-name reference that more than one entry could mean."""


def manifest_key(budget_year, path):
    """Canonical registry key: submission year + canonical relative path."""
    return f"{budget_year}:{path}"


def manifest_path_problem(path):
    """Why `path` is not a canonical registry path, or None if it is."""
    if not isinstance(path, str) or not path:
        return "empty or not text"
    if ("\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path)
            or any(part in ("", ".", "..") for part in path.split("/"))):
        return "not a relative POSIX path inside the data root"
    if any(part != part.strip() for part in path.split("/")):
        return "a path segment starts or ends with whitespace"
    if unicodedata.normalize("NFC", path) != path:
        return "not NFC-normalised"
    return None


def _no_duplicate_keys(pairs):
    """json object_pairs_hook: a repeated key is a hard stop, never the
    silent last-wins of json.load (c11137: reject duplicate canonical keys)."""
    out = {}
    for key, value in pairs:
        if key in out:
            raise ManifestError(f"duplicate key {key!r} in the registry")
        out[key] = value
    return out


def data_root_relative(filepath, root=None):
    """POSIX path of `filepath` relative to the data root, or None if it is
    outside. Lexical first (a junction or symlinked folder inside the root
    keeps its in-tree path), then fully resolved."""
    p, base = Path(filepath), Path(root if root is not None else DATA_DIR)
    for a, b in ((p.absolute(), base.absolute()), (p.resolve(), base.resolve())):
        try:
            return a.relative_to(b).as_posix()
        except ValueError:
            continue
    return None


class SourceManifest:
    """The loaded registry (DBDP-154).

    Read-only views:
      by_key(key) / by_path(path)    canonical identity lookups
      entry_for_file(filepath)       the entry for an on-disk file, by its
                                     path under the data root
      by_source_file(name)           strict record-lineage lookup (unique)
      manifest[name], .get(name)     LEGACY file-name lookup, by source_file;
                                     raises AmbiguousSourceReference when the
                                     name is also another entry's basename
    Iteration, len(), keys()/values()/items() run over source_file names in
    sorted order, so existing per-record callers read it as before.
    """

    def __init__(self, entries):
        self._entries = dict(entries)
        self._by_path, self._by_source = {}, {}
        self._by_basename = {}
        for key, entry in sorted(self._entries.items()):
            path, name = entry["path"], entry["source_file"]
            if path in self._by_path:
                raise ManifestError(f"path {path!r} registered twice "
                                    f"({self._by_path[path]} and {key})")
            if name in self._by_source:
                raise ManifestError(
                    f"source_file {name!r} registered twice "
                    f"({manifest_key(self._by_source[name]['budget_year'], self._by_source[name]['path'])} "
                    f"and {key}): records from the two files would share a "
                    f"lineage name, so rule selection, amount controls and "
                    f"record_id could not keep them apart")
            self._by_path[path] = key
            self._by_source[name] = entry
            self._by_basename.setdefault(path.rsplit("/", 1)[-1], []).append(key)

    # canonical identity
    def canonical_items(self):
        return sorted(self._entries.items())

    def by_key(self, key):
        return self._entries.get(key)

    def by_path(self, path):
        key = self._by_path.get(path)
        return None if key is None else self._entries[key]

    def entry_for_file(self, filepath, root=None):
        rel = data_root_relative(filepath, root)
        return None if rel is None else self.by_path(rel)

    # record lineage
    def by_source_file(self, name):
        return self._by_source.get(name)

    # legacy mapping view
    def _legacy(self, name):
        entry = self._by_source.get(name)
        others = [k for k in self._by_basename.get(name, ())
                  if self._entries[k] is not entry]
        if others and (entry is not None or len(others) > 1):
            mine = ([manifest_key(entry["budget_year"], entry["path"])]
                    if entry is not None else [])
            raise AmbiguousSourceReference(
                f"legacy file-name reference {name!r} is ambiguous: it could "
                f"mean {sorted(mine + others)}; resolve by (budget_year, path) "
                f"or by the registered source_file (DBDP-154 c11142)")
        return entry

    def __getitem__(self, name):
        entry = self._legacy(name)
        if entry is None:
            raise KeyError(name)
        return entry

    def get(self, name, default=None):
        entry = self._legacy(name)
        return default if entry is None else entry

    def __contains__(self, name):
        return self._legacy(name) is not None

    def __iter__(self):
        return iter(sorted(self._by_source))

    def __len__(self):
        return len(self._by_source)

    def keys(self):
        return sorted(self._by_source)

    def values(self):
        return [self._by_source[n] for n in sorted(self._by_source)]

    def items(self):
        return [(n, self._by_source[n]) for n in sorted(self._by_source)]


def build_source_manifest(raw):
    """Validate the DBDP-154 identity contract; return a SourceManifest.
    Raises ManifestError naming the first offending entries."""
    if not isinstance(raw, dict):
        raise ManifestError("registry is not a JSON object")
    bad = []
    for key, entry in raw.items():
        m = MANIFEST_KEY_RE.match(key)
        if not isinstance(entry, dict):
            bad.append(f"{key}: entry is not an object")
            continue
        missing = [f for f in MANIFEST_IDENTITY_FIELDS if not entry.get(f)]
        if m is None or missing:
            bad.append(f"{key}: not a '<budget_year>:<path>' key or missing "
                       f"{missing or MANIFEST_IDENTITY_FIELDS}")
            continue
        problem = manifest_path_problem(entry["path"])
        if problem:
            bad.append(f"{key}: path {entry['path']!r} {problem}")
        elif key != manifest_key(entry.get("budget_year"), entry["path"]):
            bad.append(f"{key}: key is not budget_year {entry.get('budget_year')!r}"
                       f" + path {entry['path']!r}")
        name = entry["source_file"]
        if not isinstance(name, str) or "/" in name or "\\" in name \
                or name != name.strip():
            bad.append(f"{key}: source_file {name!r} is not a bare file name")
    if bad:
        raise ManifestError(f"{len(bad)} entry(ies) break the year+path key "
                            f"contract: {bad[:5]}{' ...' if len(bad) > 5 else ''}")
    return SourceManifest(raw)


def source_entry(manifest, name):
    """Strict record-lineage lookup: the entry whose source_file is `name`.
    Accepts a plain {name: entry} dict (unit-test doubles)."""
    if isinstance(manifest, SourceManifest):
        return manifest.by_source_file(name)
    return manifest.get(name)


def file_entry(manifest, filepath):
    """The entry for an on-disk file: by path under the data root. A file
    outside the data root (a test's temp copy) falls back to the LEGACY
    name lookup, which refuses an ambiguous name."""
    if isinstance(manifest, SourceManifest):
        if data_root_relative(filepath) is not None:
            return manifest.entry_for_file(filepath)   # None = unregistered
    return manifest.get(Path(filepath).name)


def check_record_lineage(records, entry, filepath):
    """Problems if a parser named records after anything but the file's
    registered source_file (DBDP-154): the name feeds record_id and every
    per-record join, so a mismatch would cross-wire two registry entries."""
    want = entry["source_file"]
    got = sorted({r.get("source_file") for r in records} - {want}, key=str)
    if got:
        return [f"{Path(filepath).as_posix()}: parser named records {got} but "
                f"the registry names this file {want!r} "
                f"({manifest_key(entry['budget_year'], entry['path'])})"]
    return []


def load_source_manifest():
    """Load the source acquisition manifest (DBDP-87/48 via c10315;
    DBDP-73 c10479/c10487: sha256 is the manifest's fifth file-grain fact;
    DBDP-154: keyed by submission year + path).

    The manifest is the ONLY source for data_vintage, data_lifecycle_stage,
    and sha256 — never datetime.now(), never file mtimes. Every entry MUST
    carry a required sha256 (64 lowercase hex); hard-fails on load if any
    entry is missing it or it is malformed (DBDP-73 c10479: "the manifest
    loader hard-fails on a missing or malformed sha256"). DBDP-154: a
    duplicate key, a key that is not budget_year + path, an unsafe path, or a
    path or source_file registered twice is a hard stop too.
    """
    if not MANIFEST_FILE.exists():
        print(f"  [FATAL] source manifest not found: {MANIFEST_FILE}")
        sys.exit(1)
    try:
        with open(MANIFEST_FILE, encoding="utf-8") as fh:
            manifest = json.load(fh, object_pairs_hook=_no_duplicate_keys)
    except ManifestError as exc:
        print(f"  [FATAL] source manifest: {exc} (DBDP-154)")
        sys.exit(1)
    bad = [f for f, entry in manifest.items()
           if not SHA256_RE.fullmatch(entry.get("sha256", ""))]
    if bad:
        print(f"  [FATAL] {len(bad)} manifest entry(ies) missing or malformed "
              f"'sha256' (required 64 lowercase hex, DBDP-73): {bad[:5]}"
              f"{' ...' if len(bad) > 5 else ''}")
        sys.exit(1)
    # DBDP-103: budget_year + ingest_status are required registry facts
    bad_year = [f for f, e in manifest.items()
                if not isinstance(e.get("budget_year"), int)
                or isinstance(e.get("budget_year"), bool)]
    if bad_year:
        print(f"  [FATAL] {len(bad_year)} manifest entry(ies) missing or "
              f"non-integer 'budget_year' (required, DBDP-103): {bad_year[:5]}"
              f"{' ...' if len(bad_year) > 5 else ''}")
        sys.exit(1)
    bad_status = [f for f, e in manifest.items()
                  if e.get("ingest_status") not in INGEST_STATUSES]
    if bad_status:
        print(f"  [FATAL] {len(bad_status)} manifest entry(ies) with missing or "
              f"invalid 'ingest_status' (must be one of "
              f"{sorted(INGEST_STATUSES)}, DBDP-103): {bad_status[:5]}"
              f"{' ...' if len(bad_status) > 5 else ''}")
        sys.exit(1)
    try:
        return build_source_manifest(manifest)
    except ManifestError as exc:
        print(f"  [FATAL] source manifest: {exc} (DBDP-154)")
        sys.exit(1)


def sha256_of(filepath):
    """SHA-256 of a file's on-disk bytes, streamed (DBDP-73 c10479)."""
    h = hashlib.sha256()
    with open(filepath, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# TC-B1-CO-01 ordering instrumentation (DBDP-103 c10501/c10504): every
# successful verification and every consuming read appends here, so a test
# can prove verification precedes each file's first consuming read and that
# the control-consumed set == the control-verified set. Recording is a
# side-effect of the production path — there is no separate "test mode",
# so the evidence cannot diverge from what production actually did.
VERIFICATION_EVENTS = []   # (seq, filename)
CONSUMING_READ_EVENTS = []  # (seq, filename, kind)
_EVENT_SEQ = [0]


def _next_seq():
    _EVENT_SEQ[0] += 1
    return _EVENT_SEQ[0]


def note_consuming_read(filepath, kind):
    """Record a consuming read (parse or control-total) for the ordering proof."""
    CONSUMING_READ_EVENTS.append((_next_seq(), Path(filepath).name, kind))


def verify_file_integrity(filepath, manifest):
    """Pre-parse integrity gate (DBDP-73 c10479/c10487).

    Hard-fails naming the file if it has no manifest entry (missing entry)
    or its on-disk bytes don't match the manifest's committed sha256 (hash
    mismatch) — loud stop in both cases, before the file is parsed. This is
    the ETL's only source of protective power for the integrity control;
    a downstream copy of the hash could never catch anything this gate
    didn't (c10479 §2).

    DBDP-103 c10501: this gate governs EVERY file the ETL opens — parsed
    sources AND control-only aggregate reads. Successful verifications are
    recorded (VERIFICATION_EVENTS) so the ordering invariant "verified
    before consumed" is provable rather than asserted.

    DBDP-154: the entry is found by the file's path under the data root
    (budget_year + path identity), never by basename, so a same-named file
    from another submission can never lend it its hash. Returns the entry.
    """
    fname = Path(filepath).name
    try:
        entry = file_entry(manifest, filepath)
    except AmbiguousSourceReference as exc:
        print(f"  [FATAL] integrity: {exc}")
        sys.exit(1)
    if entry is None:
        print(f"  [FATAL] integrity: {fname} has no source_manifest.json "
              f"entry — cannot verify before parsing (DBDP-73)")
        sys.exit(1)
    actual = sha256_of(filepath)
    expected = entry["sha256"]
    if actual != expected:
        print(f"  [FATAL] integrity: {fname} sha256 mismatch — "
              f"expected {expected}, got {actual} (DBDP-73 tamper/corruption "
              f"gate — the file's on-disk bytes no longer match the "
              f"committed manifest hash)")
        sys.exit(1)
    VERIFICATION_EVENTS.append((_next_seq(), fname))
    return entry


def read_control_totals(control_files, manifest):
    """Read declared control totals from `control-only` files (DBDP-103).

    Every file is verified through the SAME pre-parse gate before a single
    byte is consumed for a control value (c10501 ordering invariant; the
    c10487 "verifies every file it opens" invariant carried to the SHA
    where control-only reads actually exist). Control-only files are never
    record sources — they are read here and nowhere else.

    Returns {filename: {grid_code: summed_By1_in_$K}}.
    """
    totals = {}
    for fp in control_files:
        verify_file_integrity(fp, manifest)          # ALWAYS before the read
        note_consuming_read(fp, "control-total")     # ...then consume
        with open(fp, encoding="utf-8") as fh:
            doc = json.load(fh)
        grids = {}
        stack = [doc]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            if node.get("Type") == "Grid" and isinstance(node.get("Rows"), list):
                code = node.get("Code", "") or "<nocode>"
                acc = grids.setdefault(code, 0.0)
                for row in node["Rows"]:
                    if row.get("Type") != "data":
                        continue
                    for cell in row.get("Cells", []):
                        if cell.get("ColumnCode") == "By1":
                            v = to_float(cell.get("Value"))
                            if v is not None:
                                acc += v
                grids[code] = acc
            stack.extend(node.values())
        totals[Path(fp).name] = {k: round(v, 3) for k, v in grids.items()}
    return totals


def read_dhp_control_matrix(filepath, manifest):
    """DHPPB11 control-only cross-check (DBDP-103 AC-3; c10469 §1, c10501/c10504).

    DHPPB11 is a control-only GRID inside a `parsed` file, so it reaches its
    control reader through this distinct path — which therefore performs its
    OWN pre-read verification through the same gate (c10504: a distinct
    file-opening/verification path gets its own tamper coverage). The grid is
    NEVER a record source (it is absent from every target set) and is NEVER
    summed across years: only the FY26 request column is read, and that
    column's identity is pinned by the published In-House Care subtotal.

    Returns {column_total_k, anchor_k, om_subtotal_k} in $K, or None if this
    file declares no control grid.
    """
    spec = DHP_CONTROL_GRID.get(Path(filepath).name)
    if spec is None:
        return None
    verify_file_integrity(filepath, manifest)          # ALWAYS before the read
    note_consuming_read(filepath, "control-total")     # ...then consume
    with open(filepath, encoding="utf-8") as fh:
        doc = json.load(fh)

    grid = None
    stack = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        if node.get("Type") == "Grid" and node.get("Code") == spec["grid"]:
            grid = node
        stack.extend(node.values())
    if grid is None:
        print(f"  [FATAL] DHP control: grid {spec['grid']!r} not found in "
              f"{Path(filepath).name} — the AC-3 cross-check cannot be "
              f"performed (DBDP-103)")
        sys.exit(1)

    col = spec["request_column"]

    def cells(row):
        return {c.get("ColumnCode"): c.get("Value") for c in row.get("Cells", [])}

    total = 0.0
    anchor = om_subtotal = None
    for row in grid.get("Rows", []):
        cs = cells(row)
        v = to_float(cs.get(col))
        label = str(cs.get("RowText") or "")
        if row.get("Type") == "data" and v is not None:
            total += v                      # data rows only — no double count
        if spec["anchor_row_contains"] in label:
            anchor = v
        if spec["om_subtotal_row_contains"] in label:
            om_subtotal = v
    return {"column_total_k": round(total, 3),
            "anchor_k": anchor,
            "om_subtotal_k": om_subtotal}


def check_dhp_control(filepath, manifest, parsed_records):
    """Assert the DHPPB11 cross-check (AC-3). Returns failure strings."""
    res = read_dhp_control_matrix(filepath, manifest)
    if res is None:
        return []
    spec = DHP_CONTROL_GRID[Path(filepath).name]
    fails = []
    # (a) column identity: the anchor pins By1 as the FY26 request column
    if res["anchor_k"] is None or abs(res["anchor_k"] - spec["anchor_value_k"]) > 1.0:
        fails.append(f"DHPPB11 column anchor: {spec['anchor_row_contains']} "
                     f"{spec['request_column']} = {res['anchor_k']}, expected "
                     f"{spec['anchor_value_k']:,.0f}K — the request column "
                     f"cannot be identified, so the cross-check is void")
    # (b) matrix total on the FY26 column (never summed across years)
    if abs(res["column_total_k"] - spec["matrix_column_total_k"]) > 1.0:
        fails.append(f"DHPPB11 matrix total: {res['column_total_k']:,.0f}K != "
                     f"{spec['matrix_column_total_k']:,.0f}K (±$1M)")
    # (c) same-universe cross-check against the OP53a parse
    parsed_k = round(sum((r.get("cost_fy2026") or 0.0) for r in parsed_records) * 1000.0, 0)
    if res["om_subtotal_k"] is None:
        fails.append("DHPPB11: DHP O&M subtotal row not found — no cross-check")
    elif abs(res["om_subtotal_k"] - parsed_k) > 1000.0:   # ±$1M in $K
        fails.append(f"DHPPB11 vs OP53a parse: matrix O&M subtotal "
                     f"{res['om_subtotal_k']:,.0f}K != parsed "
                     f"{parsed_k:,.0f}K (±$1M)")
    # (d) control-only: the grid must never be a record source
    targets = JSON_TARGET_GRIDS | DHP_FILE_TARGET_GRIDS.get(Path(filepath).name, set())
    if spec["grid"] in targets:
        fails.append(f"DHPPB11 is in the effective target set for "
                     f"{Path(filepath).name} — a control grid must emit zero records")
    return fails


def load_cost_coverage(path=None):
    """Load data/cost_coverage.json (DBDP-102, c10365 §2).

    Year keys are normalized to int (AC-2). Validates structure STRICTLY:
    a year spec carries exactly the keys "covered" and "excluded" — any
    other key (e.g. a resurrected "positive_leg_exceptions") hard-fails,
    per the DBDP-102 delta ruling on Codex c10455 finding 1: the positive
    leg admits no configured exceptions. If a genuine exception case ever
    arises, that is an ETL Designer design item, not a JSON edit.
    Covered lists ⊆ ABSOLUTE_COST_COLUMNS; every excluded column carries a
    reason note. Hard-fails on a missing or malformed file.
    """
    path = Path(path) if path else COVERAGE_FILE
    if not path.exists():
        print(f"  [FATAL] cost coverage file not found: {path}")
        sys.exit(1)
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    coverage = {}
    for year_key, spec in raw.items():
        year = int(year_key)
        unknown = sorted(set(spec) - {"covered", "excluded"})
        if unknown:
            print(f"  [FATAL] cost_coverage[{year}]: unknown key(s) {unknown} — "
                  f"a year spec carries exactly 'covered' and 'excluded'; the "
                  f"positive leg admits no configured exceptions (c10455 f.1)")
            sys.exit(1)
        covered = spec.get("covered", [])
        excluded = spec.get("excluded", {})
        bad = [c for c in covered if c not in ABSOLUTE_COST_COLUMNS]
        if bad:
            print(f"  [FATAL] cost_coverage[{year}]: covered columns not in "
                  f"ABSOLUTE_COST_COLUMNS: {bad}")
            sys.exit(1)
        missing_reason = [c for c in ABSOLUTE_COST_COLUMNS
                          if c not in covered and not excluded.get(c)]
        if missing_reason:
            print(f"  [FATAL] cost_coverage[{year}]: excluded columns without "
                  f"a reason note: {missing_reason}")
            sys.exit(1)
        coverage[year] = {"covered": covered, "excluded": excluded}
    return coverage


def check_cost_coverage(df, coverage):
    """Coverage assertion (DBDP-102; AC-2 as amended c10387; AR c10430).

    This is the SINGLE callable the production run and any test exercise
    against the same in-memory dataframe (Codex c10382 executable-path rule).
    Returns a list of failure strings; empty list = pass.

    Legs:
      validity — budget_year is non-null, numeric, and integral on EVERY
                 row, so every row belongs to exactly one checked group
                 (c10455 finding 2: null/non-integral years must hard-fail,
                 never escape — manifest hard-fail philosophy);
      closure  — every data year has a coverage entry (coverage may carry
                 future years with no rows yet, e.g. 2026 before B1-2);
      negative — a declared-absent column is 100% null within its year group
                 (structural absence is declared + verified, never inferred);
      positive — a declared-covered column has ≥1 non-null value in its
                 year group (c10430 binding note c: required, not optional;
                 NO configured exceptions — c10455 finding 1). The sanctioned
                 handling for legitimate cases like RF-1 is the per-line-null
                 carve-out below, never a column-level exemption.
    Per-line nulls INSIDE coverage are legal gaps (RF-1 case) — untouched.
    """
    failures = []

    # validity leg — runs first; grouping with bad years would be wrong
    by_num = pd.to_numeric(df["budget_year"], errors="coerce")
    null_rows = df.index[df["budget_year"].isna()]
    if len(null_rows) > 0:
        failures.append(
            f"budget_year validity: {len(null_rows):,} row(s) with null "
            f"budget_year (first row index {null_rows[0]}) — every row must "
            f"belong to exactly one coverage group")
    nonnum_rows = df.index[df["budget_year"].notna() & by_num.isna()]
    if len(nonnum_rows) > 0:
        failures.append(
            f"budget_year validity: {len(nonnum_rows):,} non-numeric "
            f"budget_year value(s) (first row index {nonnum_rows[0]})")
    nonint_rows = df.index[by_num.notna() & (by_num % 1 != 0)]
    if len(nonint_rows) > 0:
        failures.append(
            f"budget_year validity: {len(nonint_rows):,} non-integral "
            f"budget_year value(s) (first row index {nonint_rows[0]}, value "
            f"{df['budget_year'][nonint_rows[0]]!r}) — coverage groups are "
            f"integer fiscal years")
    if failures:
        return failures

    # normalize ONCE; from here every row has exactly one integer year
    # (the group-assignment invariant at the end proves it — no assert,
    # which would vanish under python -O; Bandit B101)
    year_of = by_num.astype(int)
    data_years = sorted(year_of.unique())

    for year in data_years:
        if year not in coverage:
            failures.append(f"closure: budget_year {year} has no cost_coverage entry")
    grouped_total = 0
    for year in data_years:
        grp = df[year_of == year]
        grouped_total += len(grp)
        if year not in coverage:
            continue
        spec = coverage[year]
        for col in ABSOLUTE_COST_COLUMNS:
            if col in spec["covered"]:
                if grp[col].notna().sum() == 0:
                    failures.append(
                        f"positive-leg: year {year} column {col} is declared "
                        f"covered but 100% null ({len(grp):,} rows) — silent "
                        f"coverage lie (no exception mechanism exists)")
            else:
                offenders = grp.index[grp[col].notna()]
                if len(offenders) > 0:
                    failures.append(
                        f"declared-absent violation: year {year} column {col} "
                        f"carries {len(offenders):,} non-null value(s) "
                        f"(first row index {offenders[0]}) but is not in "
                        f"{year}'s coverage list")
    # every-row-assigned invariant (c10455 finding 2 closure)
    if grouped_total != len(df):
        failures.append(
            f"group-assignment invariant: {grouped_total:,} rows grouped of "
            f"{len(df):,} — some rows belong to no checked group")
    return failures


# =============================================================================
# DBDP-114 — Standardized Consumption Layer (design c10575; AR PASS c10618)
# =============================================================================
# A READ-ONLY star-schema export produced BESIDE the analytical parquet and
# strictly DOWNSTREAM of the post-run assertion block: it only ever runs on
# data that passed. The wide fact table remains the system of record; nothing
# here feeds back upstream.
#
# CSV + a committed type contract is the Decimal-safety answer (the ticket's
# original failure): a DuckDB DECIMAL never reaches the DAX boundary, floats
# are written at the parse precision, and consumption_schema.json declares each
# column's BI type so Power Query applies the CONTRACT rather than inferring.
#
# Publication is ATOMIC (Amendment 114-D): the set is built in a temp directory
# and swapped into place only after every row is generated and asserted, so a
# hard-fail can never leave a partial set published.

CONSUMPTION_DIR   = OUTPUT_DIR / "consumption"
DIM_AGENCY_MAP    = SCRIPT_DIR / "data" / "dim_agency_map.json"
UNASSIGNED_BUCKET = "Unassigned — pending curation"

# amount_basis is a function of (funding_fy - budget_year), and is defined ONLY
# for Budget-Request rows (c10575; AR c10618 binding note 1). A non-BR row
# reaching the generator is a HARD-FAIL, never a silently BR-labelled basis.
BASIS_LIFECYCLE_SCOPE = "Budget Request"

# The grouping rule travels with the artifact the consumer actually opens
# (AR c10618 binding note 3 / c10531).
GROUPING_RULE_GUIDANCE = (
    "A scalar total of amount_musd is defined only within exactly one "
    "budget_year (the submission) AND exactly one amount_basis: filter on "
    "both before summing. A filter on only one of the two is not enough. "
    "One absolute fiscal year can carry several submissions' views of "
    "itself, with different bases (e.g. FY2026 is the FY26 request and the "
    "FY27 current-year estimate) or with the same basis (e.g. FY2028 "
    "fydp_projection is in both the BY2026 and BY2027 submissions). A "
    "labeled comparison may show each budget_year side by side, but no "
    "subtotal or grand total may add values across budget_year or across "
    "amount_basis. For reconciled totals also filter is_additive = 1. "
    "Unfiltered amount_musd is raw source evidence, not an additive total. "
    "DBDP-152 preserves both copies of six BY26 OP-5 duplicate groups. "
    "This holds within one agency_code too (DBDP-121 S3): "
    "agency_code groups an agency across submissions, so summing one "
    "agency_code over budget_year is undefined (e.g. agency_code OSD for "
    "funding_fy 2028 fydp_projection is 0 in BY2026 and 29413.209 in "
    "BY2027; those are two submissions' views, not one total)."
)


def _fmt6(value):
    """Canonical six-decimal token — the single serialization rule for money."""
    return format(float(value), ".6f")


def amount_basis_for(funding_fy, budget_year):
    """Derived basis (c10575). Never stored upstream, never guessed."""
    delta = int(funding_fy) - int(budget_year)
    if delta <= -2:
        return "actual"
    if delta == -1:
        return "estimate"
    if delta == 0:
        return "request"
    return "fydp_projection"


# ── DBDP-121: agency_code resolver (design c10756 as revised by c10762) ─────
# agency_code is the reporting organization that submits the exhibit line
# (who), never a funding account (what). Resolution is per row, content-only,
# deterministic, first tier wins; no fuzzy matching, no run-time inference.
AGENCY_MAP_SCHEMA      = "odba/dbdp-121/dim-agency-map/3"
AGENCY_RESOLUTION_TIERS = ("row_rule", "raw_acronym", "file_override",
                           "filename_token", "name_alias", "default")
ROW_RULE_FIELDS        = ("budget_activity_title",)
# Department-level labels name no single agency (c10756 s3.2 tier 3).
DEPARTMENT_LABELS      = frozenset({"department of war", "department of defense"})
_AGENCY_CODE_RE        = re.compile(r"^[A-Z][A-Z0-9_]*$")
_FILENAME_FAMILY_TOKENS = frozenset({"PROC", "RDTE", "VOL", "VOL1", "VOL2",
                                     "VOL3", "VOL4", "VOL5", "VOL2B"})


def validate_dim_agency_map(doc):
    """Return a list of hard-fail problems in a v3 agency map (c10756 s3.3).

    Empty list = valid. Warnings (unused codes) are reported by the builder,
    not here, because they depend on the data.
    """
    problems = []
    if doc.get("_schema") != AGENCY_MAP_SCHEMA:
        problems.append(f"_schema must be {AGENCY_MAP_SCHEMA!r}, got "
                        f"{doc.get('_schema')!r}")
    portfolios = doc.get("portfolios") or []
    names = [p.get("name") for p in portfolios]
    sorts = [p.get("sort") for p in portfolios]
    if len(set(names)) != len(names):
        problems.append("portfolios: duplicate name")
    if len(set(sorts)) != len(sorts) or not all(isinstance(x, int) for x in sorts):
        problems.append("portfolios: sort values must be unique integers")
    default_portfolio = doc.get("default_portfolio")
    if default_portfolio not in names:
        problems.append(f"default_portfolio {default_portfolio!r} not in portfolios")
    elif sorts and max(sorts) != sorts[names.index(default_portfolio)]:
        problems.append("default_portfolio must sort last (Peter, c10778 item 6)")
    agencies = doc.get("agencies") or {}
    default_code = doc.get("default_code")
    if default_code not in agencies:
        problems.append(f"default_code {default_code!r} is not a declared agency")
    elif agencies[default_code].get("mission_portfolio") != default_portfolio:
        problems.append("default_code must sit in default_portfolio")
    # summary_code: the approved classification for named cross-agency
    # summary sources (Peter c10796 item 1; enforced per c10801).
    summary_code = doc.get("summary_code")
    if summary_code not in agencies:
        problems.append(f"summary_code {summary_code!r} is not a declared agency")
    elif summary_code == default_code:
        problems.append("summary_code must not be the default_code")
    summary_files = {f for f, spec in (doc.get("file_overrides") or {}).items()
                     if spec.get("agency_code") == summary_code}
    non_identifying = set(doc.get("non_identifying_raw") or [])
    alias_owner = {}
    for code, spec in agencies.items():
        if not _AGENCY_CODE_RE.match(code):
            problems.append(f"agency code {code!r} must match {_AGENCY_CODE_RE.pattern}")
        for field in ("agency_name_canonical", "mission_portfolio", "basis"):
            if not str(spec.get(field) or "").strip():
                problems.append(f"agency {code!r}: empty {field}")
        if spec.get("mission_portfolio") not in names:
            problems.append(f"agency {code!r}: portfolio "
                            f"{spec.get('mission_portfolio')!r} not in portfolios")
        for alias in spec.get("aliases") or []:
            if alias in non_identifying:
                problems.append(f"agency {code!r}: alias {alias!r} is listed in "
                                f"non_identifying_raw and can never be an alias")
            key = alias.casefold()
            if key in alias_owner and alias_owner[key] != code:
                problems.append(f"alias {alias!r} claimed by both "
                                f"{alias_owner[key]!r} and {code!r}")
            alias_owner[key] = code
    seen_rules = set()
    for rule in doc.get("row_rules") or []:
        k = (rule.get("source_file"), rule.get("field"), rule.get("value"))
        if k in seen_rules:
            problems.append(f"row_rules: duplicate {k}")
        seen_rules.add(k)
        if rule.get("field") not in ROW_RULE_FIELDS:
            problems.append(f"row_rules: field {rule.get('field')!r} not in "
                            f"{ROW_RULE_FIELDS}")
        if rule.get("agency_code") not in agencies:
            problems.append(f"row_rules {k}: unknown agency_code "
                            f"{rule.get('agency_code')!r}")
        if not str(rule.get("basis") or "").strip():
            problems.append(f"row_rules {k}: empty basis")
        if rule.get("source_file") in summary_files:
            problems.append(f"row_rules {k}: {rule.get('source_file')!r} is a "
                            f"named summary source; it resolves only to "
                            f"{summary_code!r}")
    for fname, spec in (doc.get("file_overrides") or {}).items():
        if spec.get("agency_code") not in agencies:
            problems.append(f"file_overrides {fname!r}: unknown agency_code "
                            f"{spec.get('agency_code')!r}")
        if not str(spec.get("basis") or "").strip():
            problems.append(f"file_overrides {fname!r}: empty basis")
    for label, code in (doc.get("name_aliases") or {}).items():
        if label.strip().casefold() in DEPARTMENT_LABELS:
            problems.append(f"name_aliases: department-level label {label!r} "
                            f"names no single agency (c10756 s3.2)")
        if code not in agencies:
            problems.append(f"name_aliases {label!r}: unknown agency_code {code!r}")
    return problems


def load_dim_agency_map(path=None):
    """Load and validate the curated agency map (DBDP-121 v2). Hard-fails.

    Curation is ADDITIVE, never replacement: the raw service_agency_acronym and
    service_agency_name stay on every row. A row no rule identifies resolves to
    the declared default code and is reported, never silently blanked.
    """
    path = Path(path) if path else DIM_AGENCY_MAP
    if not path.exists():
        print(f"  [FATAL] agency map not found: {path} — dim_agency requires a "
              f"committed map (c10575); an absent map is not the same as an "
              f"empty one and must not be invented at run time")
        sys.exit(1)
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    problems = validate_dim_agency_map(doc)
    if problems:
        for problem in problems:
            print(f"  [FATAL] agency map: {problem}")
        sys.exit(1)
    return doc


def normalized_filename_token(fname, non_identifying=()):
    """First agency-bearing filename token (c10756 s3.2 tier 2 / c10762 tier 4).

    Drops a leading FY<yyyy>_ and a leading <n>- prefix, skips the exhibit
    family tokens (PROC, RDTE, VOL*) and raw values that name no agency.
    """
    stem = re.sub(r"^FY\d{4}_", "", Path(fname).stem)
    for part in stem.split("_"):
        if part.upper() in _FILENAME_FAMILY_TOKENS:
            continue
        token = re.sub(r"^\d+-", "", part)
        if not token or token in non_identifying:
            continue
        return token
    return ""


class AgencyResolutionConflict(ValueError):
    """A named summary source produced a code other than summary_code."""


def make_agency_resolver(doc):
    """Return resolve(source_file, raw_acronym, agency_name, row_fields).

    row_fields maps ROW_RULE_FIELDS to the wide row's values. Returns
    (agency_code, agency_resolution). First tier that matches wins (c10762).

    Summary guard (c10801, DBDP-121 review round 1): a named summary source
    (a file_override to summary_code) can only resolve to summary_code. If a
    row in one carries a raw acronym that names another agency, resolve raises
    AgencyResolutionConflict instead of choosing either owner; the builder
    stops before publishing. Ordinary precedence is unchanged elsewhere.
    """
    non_identifying = frozenset(doc.get("non_identifying_raw") or [])
    alias_to_code = {}
    for code, spec in doc["agencies"].items():
        for alias in spec.get("aliases") or []:
            alias_to_code[alias] = code
    row_rules = {(r["source_file"], r["field"], r["value"]): r["agency_code"]
                 for r in doc.get("row_rules") or []}
    rule_files = {r["source_file"] for r in doc.get("row_rules") or []}
    file_overrides = {f: spec["agency_code"]
                      for f, spec in (doc.get("file_overrides") or {}).items()}
    name_aliases = dict(doc.get("name_aliases") or {})
    default_code = doc["default_code"]
    summary_code = doc["summary_code"]
    summary_files = frozenset(f for f, code in file_overrides.items()
                              if code == summary_code)

    def resolve(source_file, raw_acronym, agency_name, row_fields):
        code, tier = _resolve(source_file, raw_acronym, agency_name, row_fields)
        if source_file in summary_files and code != summary_code:
            raise AgencyResolutionConflict(
                f"{source_file!r} is a named summary source (resolves only to "
                f"{summary_code!r}) but raw acronym {raw_acronym!r} resolved to "
                f"{code!r} by {tier}")
        return code, tier

    def _resolve(source_file, raw_acronym, agency_name, row_fields):
        if source_file in rule_files:
            for field in ROW_RULE_FIELDS:
                code = row_rules.get((source_file, field, row_fields.get(field)))
                if code:
                    return code, "row_rule"
        if raw_acronym and raw_acronym not in non_identifying \
                and raw_acronym in alias_to_code:
            return alias_to_code[raw_acronym], "raw_acronym"
        if source_file in file_overrides:
            return file_overrides[source_file], "file_override"
        token = normalized_filename_token(source_file, non_identifying)
        if token in alias_to_code:
            return alias_to_code[token], "filename_token"
        if agency_name in name_aliases:
            return name_aliases[agency_name], "name_alias"
        return default_code, "default"

    return resolve


def _text(value):
    """Wide-table text cell as a plain string ('' for None/NaN)."""
    if value is None or (isinstance(value, float) and value != value):
        return ""
    return str(value)


def _long_rows(df, coverage, resolve_agency):
    """Coverage-respecting unpivot of the wide table into fact_budget_long rows.

    Raises AgencyResolutionConflict from the resolver; exits on a budget_year
    with no coverage entry.
    """
    fact_rows = []
    for row in df.itertuples(index=False):
        year = int(row.budget_year)
        # DBDP-121: per-row agency_code + resolution evidence (c10762)
        agency_code, agency_resolution = resolve_agency(
            row.source_file, _text(row.service_agency_acronym),
            _text(row.service_agency_name),
            {f: _text(getattr(row, f)) for f in ROW_RULE_FIELDS})
        spec = coverage.get(year)
        if spec is None:
            print(f"  [FATAL] consumption layer: budget_year {year} has no "
                  f"coverage entry — closure is asserted upstream, so reaching "
                  f"here means the assertion block was bypassed")
            sys.exit(1)
        for col in ABSOLUTE_COST_COLUMNS:
            if col not in spec["covered"]:
                continue              # declared-absent: emits NOTHING (V2)
            value = getattr(row, col)
            if value is None or (isinstance(value, float) and value != value):
                continue              # authentic gap: no row
            funding_fy = int(col.removeprefix("cost_fy"))
            fact_rows.append({
                "record_id":             row.record_id,
                "source_file":           row.source_file,
                "service_agency_acronym": row.service_agency_acronym,
                "agency_code":           agency_code,
                "agency_resolution":     agency_resolution,
                "budget_year":           year,
                "data_vintage":          row.data_vintage,
                "data_lifecycle_stage":  row.data_lifecycle_stage,
                "funding_fy":            funding_fy,
                "amount_musd":           _fmt6(value),
                "amount_basis":          amount_basis_for(funding_fy, year),
                "funding_type":          "" if row.funding_type is None
                                         or row.funding_type != row.funding_type
                                         else row.funding_type,
            })
    return fact_rows



# DBDP-152 c11148: only these source-confirmed BY26 OP-5 groups are
# non-additive. Four Joint Staff overviews match detail files (two are
# one-to-many); for 012D retain the agency-attributed CYBERCOM overview.
# The raw wide/long source values remain untouched.
_DUPLICATE_GROUPS = (
    ("1-TJS_OP-5.json", "2e88d384c3de75920116", "TJS",
     "2-TJS_Sub-OPS OP-5.json", "TJS",
     "03d7e52fffccd3922edf 0a16c6eeebee9347fbee 2a1715e370832b746d8e "
     "3e5c6844b4cc5a819c32 454df14dd68e30340618 4fbbfb8fbdefdc709707 "
     "57f0e861bd73d997a112 5bb665e0bb31caff052c 70221719c4d5062ddcbb "
     "a56b7f34bc5d38734496 b661c3cc91bfa532a475 bcc46e768cd7292bfc28 "
     "bdfe9b6698544e4fb728 cfb78ff0114419472572 d2bf01543d934e447f69 de99d5de9f2699b0eac7",
     "444.943000", "414.097000", False),
    ("1-TJS_OP-5.json", "3c701b7f8242e358313d", "TJS",
     "3-TJS_NDU_OP-5.json", "TJS",
     "06552bfbb095f728b0ac 0c7e7549cbe64353aa5e 574da6f227ee2929217a "
     "752c77309a4d21001d9b 945f44fdb17a37e92ebb b80a215f4820a7a1af42 "
     "bb439b06a4abb12d2a7f c8d6e3fff2d0e1ad681d d2a39278ea3d80f9e795",
     "128.622000", "124.869000", False),
    ("1-TJS_OP-5.json", "1877c322d5e853e98ef1", "TJS",
     "4-TJS_JTEEP_OP-5.json", "TJS", "74f9fb3d2ed917d3bd91",
     "669.508000", "1026.502000", False),
    ("1-TJS_OP-5.json", "5fdbefef7b79693042ca", "TJS",
     "5-TJS_Cyber_OP-5.json", "TJS", "388dbe3d2dd3e2322776",
     "8.991000", "9.086000", False),
    ("CYBERCOM_OP-5.json", "ab60d9acd21f0024ffb6", "CYBERCOM",
     "CYBERCOM_Headquarters_OP-5.json", "CYBERCOM", "c70cda03fc5fec3b2cd2",
     "315.096000", "314.284000", False),
    ("CYBERCOM_OP-5.json", "445e9f94fdbc9f7ee8ed", "CYBERCOM",
     "Cyberspace_Operations_OP-5.json", "NONAGENCY", "f171c47616f417ffdd31",
     "1314.422000", "1300.384000", True),
)
NON_ADDITIVE_BY26_IDS = frozenset(
    detail if keep_overview else overview
    for _, overview, _, _, _, detail, _, _, keep_overview in _DUPLICATE_GROUPS
)


def classify_additivity(facts, *, require_all=False):
    """Validate source identity, membership, attribution and the two lanes.

    Mutates only the new flags after the entire gate passes. Production
    requires the complete six-group set, including when all are missing.
    The optional partial mode is for isolated fixture/subset generators;
    any presence of an affected source triggers the complete gate.
    """
    by26 = [r for r in facts if int(r["budget_year"]) == 2026]
    sources = {f for g in _DUPLICATE_GROUPS for f in (g[0], g[3])}
    affected = [r for r in by26 if r["source_file"] in sources]
    if affected or require_all:
        expected_members = {}
        for overview_file, overview, overview_agency, detail_file, detail_agency, detail, fy25, fy26, _ in _DUPLICATE_GROUPS:
            expected_members.setdefault(overview_file, set()).add(overview)
            expected_members[detail_file] = set(detail.split())
            for fy, basis, control in ((2025, "estimate", fy25), (2026, "request", fy26)):
                def select(file, ids, agency):
                    rows = [r for r in affected if r["source_file"] == file
                            and int(r["funding_fy"]) == fy and r["record_id"] in ids]
                    if (len(rows) != len(ids) or {r["record_id"] for r in rows} != ids
                            or any(r["agency_code"] != agency or r["amount_basis"] != basis
                                   or r["data_lifecycle_stage"] != "Budget Request" for r in rows)):
                        raise ValueError(f"DBDP-152: {file} {fy} group membership/agency/basis mismatch")
                    return sum((Decimal(r["amount_musd"]) for r in rows), Decimal(0))
                over = select(overview_file, {overview}, overview_agency)
                detail_total = select(detail_file, set(detail.split()), detail_agency)
                if over != detail_total or over != Decimal(control):
                    raise ValueError(f"DBDP-152: {overview_file}/{detail_file} {fy} no longer ties to {control}: {over} vs {detail_total}")
        actual = [(r["source_file"], r["record_id"], int(r["funding_fy"])) for r in affected]
        expected = {(file, rid, fy) for file, ids in expected_members.items()
                    for rid in ids for fy in (2025, 2026)}
        if set(actual) != expected or len(actual) != len(expected):
            raise ValueError("DBDP-152: unexpected, missing or duplicated funding observations in fixed groups")
        # A fixed excluded ID cannot appear under a different source.
        if any(r["record_id"] in NON_ADDITIVE_BY26_IDS and r["source_file"] not in sources for r in by26):
            raise ValueError("DBDP-152: excluded ID moved to another source")
    for row in facts:
        row["is_additive"] = int(not (
            int(row["budget_year"]) == 2026
            and row["record_id"] in NON_ADDITIVE_BY26_IDS
            and int(row["funding_fy"]) in (2025, 2026)))
    return facts


def _j3_conservation_problems(df, coverage, fact_rows, limit=5):
    """J3 (c10762): raw-group row count and Decimal total, wide vs long.

    Recomputed from the wide table column by column, independently of
    _long_rows, and compared per (service_agency_acronym, budget_year,
    funding_fy, amount_basis). Returns problem strings; empty = conserved.
    """
    want = {}
    years = df["budget_year"].astype(int)
    raws = df["service_agency_acronym"].map(_text)
    for col in ABSOLUTE_COST_COLUMNS:
        ffy = int(col.removeprefix("cost_fy"))
        values = df[col]
        for i in range(len(df)):
            year = int(years.iat[i])
            spec = coverage.get(year)
            if spec is None or col not in spec["covered"]:
                continue
            value = values.iat[i]
            if value is None or value != value:
                continue
            key = (raws.iat[i], year, ffy, amount_basis_for(ffy, year))
            n, total = want.get(key, (0, Decimal(0)))
            want[key] = (n + 1, total + Decimal(format(float(value), ".6f")))
    got = {}
    for r in fact_rows:
        key = (_text(r["service_agency_acronym"]), int(r["budget_year"]),
               int(r["funding_fy"]), r["amount_basis"])
        n, total = got.get(key, (0, Decimal(0)))
        got[key] = (n + 1, total + Decimal(r["amount_musd"]))
    problems = []
    for key in sorted(set(want) | set(got), key=str):
        w, g = want.get(key, (0, Decimal(0))), got.get(key, (0, Decimal(0)))
        if w != g:
            problems.append(f"J3 raw group {key}: wide {w[0]} row(s) "
                            f"{w[1]} vs long {g[0]} row(s) {g[1]}")
    if len(problems) > limit:
        problems = problems[:limit] + [f"J3 ... and {len(problems) - limit} more"]
    return problems


def build_consumption_set(df, manifest, coverage, out_dir=None,
                          agency_map_path=None, op5_status=None,
                          legacy_pre_dbdp143=False, require_duplicate_groups=False):
    """Generate the DBDP-114 star-schema export. Returns a summary dict.

    Called ONLY after the assertion block has passed. Writes atomically.
    op5_status maps an OP-5 record_id to its DBDP-143 o1_match_status; an
    'unspecified' record reads level1_name/level2_name 'Unspecified' here
    (display only, Peter c10949 decision B). The wide fact stays blank. When
    not given, it is read from the companion published beside the parquet.
    Either way it must hold one valid status for every OP-5 record and no
    other record, or the build stops before anything is written (Dot c11026).
    legacy_pre_dbdp143=True is the only way to build without statuses: an
    explicit replay of a snapshot made before DBDP-143, with no sentinel.
    """
    if legacy_pre_dbdp143:
        if op5_status is not None:
            print("  [FATAL] consumption layer: legacy_pre_dbdp143 takes no "
                  "op5_status")
            sys.exit(1)
        op5_status = {}
    else:
        try:
            if op5_status is None:
                op5_status = op5_o1.read_statuses(OUTPUT_DIR / op5_o1.FILENAME)
            op5_o1.require_statuses(df, op5_status)
        except op5_o1.CrosswalkError as exc:
            print(f"  [FATAL] consumption layer: DBDP-143 o1_match_status "
                  f"input refused: {exc}")
            sys.exit(1)
    out_dir = Path(out_dir) if out_dir else CONSUMPTION_DIR
    agency_map = load_dim_agency_map(agency_map_path)
    resolve_agency = make_agency_resolver(agency_map)

    # ── G1 (AR c10618 note 1 / Amendment 114-D): fail closed on non-BR ──────
    # Checked BEFORE any row is generated and before anything is published.
    stages = df["data_lifecycle_stage"].fillna("")
    offenders = df.index[stages != BASIS_LIFECYCLE_SCOPE]
    if len(offenders) > 0:
        first = df.loc[offenders[0]]
        print(f"  [FATAL] consumption layer: {len(offenders):,} row(s) carry a "
              f"data_lifecycle_stage outside {BASIS_LIFECYCLE_SCOPE!r} — "
              f"amount_basis is Budget-Request-scoped until a non-BR mapping is "
              f"designed (B1-3/B5), so these rows must NOT be emitted with any "
              f"basis (AR c10618 binding note 1). First offender: "
              f"record_id={first['record_id']!r} source_file={first['source_file']!r} "
              f"stage={first['data_lifecycle_stage']!r}")
        sys.exit(1)

    # ── fact_budget_long — coverage-respecting unpivot ──────────────────────
    try:
        fact_rows = _long_rows(df, coverage, resolve_agency)
    except AgencyResolutionConflict as exc:
        print(f"  [FATAL] consumption layer: {exc} (DBDP-121 c10801 summary "
              f"guard; nothing published)")
        sys.exit(1)

    # V7 — provenance non-empty, asserted by the generator itself
    bad_prov = [r for r in fact_rows
                if not r["source_file"] or not r["data_lifecycle_stage"]]
    if bad_prov:
        print(f"  [FATAL] consumption layer: {len(bad_prov):,} long row(s) with "
              f"empty source_file or data_lifecycle_stage — the B7 "
              f"non-negotiable (c10575 V7)")
        sys.exit(1)

    # ── dim_agency (DBDP-121: one row per agency_code) ──────────────────────
    agencies = agency_map["agencies"]
    portfolio_sort = {p["name"]: p["sort"] for p in agency_map["portfolios"]}
    raw_by_code = {}
    for r in fact_rows:
        raw_by_code.setdefault(r["agency_code"], set()).add(
            r["service_agency_acronym"] or "")
    dim_agency = []
    for code in sorted(raw_by_code):
        spec = agencies[code]
        dim_agency.append({
            "agency_code":           code,
            "agency_name_canonical": spec["agency_name_canonical"],
            "mission_portfolio":     spec["mission_portfolio"],
            "mission_portfolio_sort": portfolio_sort[spec["mission_portfolio"]],
            "raw_acronyms":          ";".join(sorted(raw_by_code[code])),
        })
    # Reported every run, never silent (c10575; c10756 s3.2 tier 6).
    unmapped = [d["agency_code"] for d in dim_agency
                if d["mission_portfolio"] == agency_map["default_portfolio"]]
    default_files = sorted({r["source_file"] for r in fact_rows
                            if r["agency_resolution"] == "default"})
    unused_codes = sorted(set(agencies) - set(raw_by_code)
                          - {agency_map["default_code"]})

    # ── J1-J3 join proof (c10762), BLOCKING, before anything is published ──
    dim_codes = [d["agency_code"] for d in dim_agency]
    join_fail = []
    if len(set(dim_codes)) != len(dim_codes):
        join_fail.append("J1 dim_agency is not unique on agency_code")
    dim_set = set(dim_codes)
    orphan = sum(1 for r in fact_rows if r["agency_code"] not in dim_set)
    if orphan:
        join_fail.append(f"J2 {orphan:,} fact row(s) match no dim_agency row")
    bad_tier = sorted({r["agency_resolution"] for r in fact_rows}
                      - set(AGENCY_RESOLUTION_TIERS))
    if bad_tier:
        join_fail.append(f"agency_resolution outside the declared tiers: {bad_tier}")
    for r in fact_rows:
        if r["service_agency_acronym"] in set(agency_map.get(
                "non_identifying_raw") or []) and r["agency_resolution"] == "raw_acronym":
            join_fail.append(f"non-identifying raw value resolved as an alias: "
                             f"{r['record_id']}")
            break
    join_fail.extend(_j3_conservation_problems(df, coverage, fact_rows))
    if join_fail:
        for msg in join_fail:
            print(f"  [FATAL] consumption layer: {msg} (DBDP-121 c10762)")
        sys.exit(1)

    # DBDP-152 validates both sides before any consumption publication.
    try:
        classify_additivity(fact_rows, require_all=require_duplicate_groups)
    except ValueError as exc:
        print(f"  [FATAL] {exc}")
        sys.exit(1)

    # ── dim_budget_cycle — a VERBATIM manifest projection, nothing computed ─
    dim_cycle = []
    for fname in sorted({r["source_file"] for r in fact_rows}):
        entry = source_entry(manifest, fname)
        dim_cycle.append({
            "source_file":      fname,
            "budget_year":      int(entry["budget_year"]),
            "lifecycle_stage":  entry["lifecycle_stage"],
            "acquisition_date": entry["acquisition_date"],
            "ingest_status":    entry["ingest_status"],
            "source_url":       entry.get("source_url", "") or "",
            "sha256":           entry.get("sha256", "") or "",
        })

    # ── dim_program_hierarchy — per-exhibit trees, honest nulls ─────────────
    # Refuses a fake-uniform hierarchy: each family declares its own shape via
    # hierarchy_type, and levels absent at metadata depth stay empty (B3
    # enriches this dim additively, with no consumer-side change).
    HIER = {
        "OP-5":       ("OM_BA_SAG",           "sag",  None),
        "DHP":        ("DHP_BA_SAG",          "sag",  None),
        "DHP-SMR":    ("DHP_BA_SAG",          "sag",  None),
        "DHP-J-Book": ("DHP_BA_SAG",          "sag",  None),
        "R-2":        ("RDTE_BA_PE_PROJECT",  "pe",   "project"),
        "P-40":       ("PROC_BA_BSA_BLI",     "bsa",  "bli"),
        "RF-1":       ("RF1_FUND",            "sag",  None),
    }
    wide_by_id = {}
    for row in df.itertuples(index=False):
        wide_by_id.setdefault(row.record_id, row)
    dim_hier = []
    for rid in sorted({r["record_id"] for r in fact_rows}):
        w = wide_by_id[rid]
        htype, l2, l3 = HIER.get(w.exhibit_type, ("UNKNOWN", "sag", None))
        l2code, l2name = ("", "")
        if l2 == "sag":
            l2code, l2name = w.budget_sub_activity_number, w.budget_sub_activity_title
        elif l2 == "pe":
            l2code, l2name = w.program_element, ""
        elif l2 == "bsa":
            l2code, l2name = w.budget_sub_activity_number, w.budget_sub_activity_title
        l3code, l3name = ("", "")
        if l3 == "bli":
            l3code, l3name = w.line_item_number, w.line_item_title
        elif l3 == "project":
            l3code, l3name = "", ""          # sparse until B3 — honest nulls
        l1name = w.budget_activity_title or ""
        if w.exhibit_type == op5_o1.EXHIBIT \
                and op5_status.get(rid) == op5_o1.UNSPECIFIED:
            # DBDP-143 c10924 s4: the O-1 line could not be verified. The
            # sentinel replaces only the empty names; codes stay blank.
            l1name, l2name = op5_o1.UNSPECIFIED_LABEL, op5_o1.UNSPECIFIED_LABEL
        dim_hier.append({
            "record_id":   rid,
            "exhibit_type": w.exhibit_type,
            "hierarchy_type": htype,
            "level1_code": w.budget_activity_number or "",
            "level1_name": l1name,
            "level2_code": l2code or "",
            "level2_name": l2name or "",
            "level3_code": l3code or "",
            "level3_name": l3name or "",
        })

    # DBDP-143 c10924 s6.6: the sentinel appears only where the status is
    # unspecified, and an unspecified OP-5 record carries no code.
    sentinel_bad = [h["record_id"] for h in dim_hier
                    if (op5_o1.UNSPECIFIED_LABEL in (h["level1_name"], h["level2_name"]))
                    != (h["exhibit_type"] == op5_o1.EXHIBIT
                        and op5_status.get(h["record_id"]) == op5_o1.UNSPECIFIED)
                    or (op5_status.get(h["record_id"]) == op5_o1.UNSPECIFIED
                        and (h["level1_code"] or h["level2_code"]))]
    if sentinel_bad:
        print(f"  [FATAL] consumption layer: {len(sentinel_bad):,} hierarchy "
              f"row(s) misuse {op5_o1.UNSPECIFIED_LABEL!r} (DBDP-143 c10924 "
              f"s6.6); first {sentinel_bad[0]!r}")
        sys.exit(1)

    # ── the type contract (V5 / Amendment 114-C two-way closure) ────────────
    schema = {
        "_schema": "odba/dbdp-114/consumption-contract/3",
        "_authority": "DBDP-114 c10575 + AR PASS c10618 + Codex c10628; "
                      "DBDP-121 c10756 as revised by c10762 (agency_code re-key); "
                      "DBDP-152 c11148 (FY26 source-proven non-additive groups)",
        "_grouping_rule": GROUPING_RULE_GUIDANCE,
        "_sentinels": {
            "dim_program_hierarchy.csv[level1_name,level2_name]": {
                "value": op5_o1.UNSPECIFIED_LABEL,
                "applies_to": "OP-5 records whose DBDP-143 o1_match_status "
                              "is unspecified (output/op5_o1_activity.csv)",
                "meaning": op5_o1.UNSPECIFIED_MEANING,
                "authority": "DBDP-143 c10924 s4 as revised by c10942; "
                             "Peter c10949 decision B (display only)",
            },
        },
        "_relationships": [{
            "from": "fact_budget_long.csv[agency_code]",
            "to": "dim_agency.csv[agency_code]",
            "cardinality": "many-to-one",
            "cross_filter": "single (dim_agency filters fact_budget_long)",
        }],
        "_formats": {
            "Decimal Number": "fixed-point, exactly 6 decimal places, '.' "
                              "decimal separator, no thousands separator, no "
                              "scientific notation",
            "Whole Number":   "signed integer, no separators",
            "Text":           "UTF-8; may be empty (an honest null)",
            "Date":           "ISO-8601 YYYY-MM-DD",
        },
        "tables": {
            "fact_budget_long.csv": {
                "grain": ["record_id", "data_vintage", "funding_fy"],
                "columns": {
                    "record_id": "Text", "source_file": "Text",
                    "service_agency_acronym": "Text", "agency_code": "Text",
                    "agency_resolution": "Text", "budget_year": "Whole Number",
                    "data_vintage": "Date", "data_lifecycle_stage": "Text",
                    "funding_fy": "Whole Number", "amount_musd": "Decimal Number",
                    "amount_basis": "Text", "funding_type": "Text",
                    "is_additive": "Whole Number",
                },
            },
            "dim_agency.csv": {
                "grain": ["agency_code"],
                "columns": {"agency_code": "Text",
                            "agency_name_canonical": "Text",
                            "mission_portfolio": "Text",
                            "mission_portfolio_sort": "Whole Number",
                            "raw_acronyms": "Text"},
            },
            "dim_budget_cycle.csv": {
                "grain": ["source_file"],
                "columns": {"source_file": "Text", "budget_year": "Whole Number",
                            "lifecycle_stage": "Text", "acquisition_date": "Date",
                            "ingest_status": "Text", "source_url": "Text",
                            "sha256": "Text"},
            },
            "dim_program_hierarchy.csv": {
                "grain": ["record_id"],
                "columns": {"record_id": "Text", "exhibit_type": "Text",
                            "hierarchy_type": "Text",
                            "level1_code": "Text", "level1_name": "Text",
                            "level2_code": "Text", "level2_name": "Text",
                            "level3_code": "Text", "level3_name": "Text"},
            },
        },
    }

    # ── atomic publication (Amendment 114-D) ───────────────────────────────
    tmp = out_dir.parent / (out_dir.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)

    def write_csv(fname, rows, columns):
        with open(tmp / fname, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=columns, lineterminator="\n",
                                    extrasaction="raise")
            writer.writeheader()
            for row in rows:
                writer.writerow(row)

    fact_cols = list(schema["tables"]["fact_budget_long.csv"]["columns"])
    fact_rows.sort(key=lambda r: (r["record_id"], r["data_vintage"], r["funding_fy"]))
    write_csv("fact_budget_long.csv", fact_rows, fact_cols)
    write_csv("dim_agency.csv", dim_agency,
              list(schema["tables"]["dim_agency.csv"]["columns"]))
    write_csv("dim_budget_cycle.csv", dim_cycle,
              list(schema["tables"]["dim_budget_cycle.csv"]["columns"]))
    write_csv("dim_program_hierarchy.csv", dim_hier,
              list(schema["tables"]["dim_program_hierarchy.csv"]["columns"]))
    with open(tmp / "consumption_schema.json", "w", encoding="utf-8",
              newline="\n") as fh:
        json.dump(schema, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    # Swap by RENAME, not delete-then-write: the published set is replaced in
    # one filesystem operation, so a reader never sees a partial directory and
    # a failure cannot leave the old set destroyed. (OneDrive can hold a handle
    # on a synced directory, which makes rmtree-before-rename both unsafe and
    # unreliable here — KT c10269 environment note.)
    retired = out_dir.parent / (out_dir.name + ".retired")
    if retired.exists():
        shutil.rmtree(retired, ignore_errors=True)
    if out_dir.exists():
        try:
            out_dir.rename(retired)
        except OSError:
            # directory handle held (OneDrive): fall back to emptying it in
            # place, then moving the new files in — still no partial publish,
            # because every file was already generated and validated above.
            for stale in out_dir.iterdir():
                try:
                    stale.unlink()
                except OSError:
                    pass
            for fresh in tmp.iterdir():
                shutil.move(str(fresh), str(out_dir / fresh.name))
            shutil.rmtree(tmp, ignore_errors=True)
            return _consumption_summary(fact_rows, dim_agency, dim_cycle,
                                        dim_hier, unmapped, default_files,
                                        unused_codes)
    tmp.rename(out_dir)
    if retired.exists():
        shutil.rmtree(retired, ignore_errors=True)

    return _consumption_summary(fact_rows, dim_agency, dim_cycle, dim_hier,
                                unmapped, default_files, unused_codes)


def _consumption_summary(fact_rows, dim_agency, dim_cycle, dim_hier, unmapped,
                         default_files=(), unused_codes=()):
    return {
        "default_files": list(default_files),
        "unused_agency_codes": list(unused_codes),
        "resolution_counts": {t: sum(1 for r in fact_rows
                                     if r["agency_resolution"] == t)
                              for t in AGENCY_RESOLUTION_TIERS},
        "fact_rows": len(fact_rows),
        "dim_agency": len(dim_agency),
        "dim_budget_cycle": len(dim_cycle),
        "dim_program_hierarchy": len(dim_hier),
        "unmapped_acronyms": unmapped,   # agency_codes in the default portfolio
        "basis_counts": {b: sum(1 for r in fact_rows if r["amount_basis"] == b)
                         for b in sorted({r["amount_basis"] for r in fact_rows})},
    }


def acronym_from_filename(fname):
    """
    Derive an agency acronym from a budget filename.
    Examples:
      PROC_DISA_PB_2027.xml       → DISA
      RDTE_CYBERCOM_PB_2027.xml   → CYBERCOM
      SOCOM_OP-5.json             → SOCOM
      DISA_Cyber_OP-5.json        → DISA
      CMP_OP-5.json               → CMP
    """
    stem = Path(fname).stem
    parts = stem.split("_")
    skip = {"PROC", "RDTE", "VOL1", "VOL2", "VOL3", "VOL4", "VOL5", "VOL2B",
            "Vol1", "Vol2", "Vol3", "Vol4", "Vol5"}
    for part in parts:
        if part.upper() not in skip:
            return part
    return ""


def check_om_file_level(df, op5_companion):
    """DBDP-153 post-run assertions. Returns problem strings (empty = pass).

    1. No OP-5 record is a file-level metadata record: the DBDP-143 companion
       carries no not_applicable / metadata_record row.
    2. Every record typed as an O&M file-level exhibit is O&M, carries no
       amount in any cost column, and keeps the raw-Name record_id
       (make_id(source_file, line_item_title, 0); DBDP-106 rule unchanged).
    """
    problems = []
    meta = [r["record_id"] for r in op5_companion
            if r["o1_match_status"] == op5_o1.NOT_APPLICABLE]
    if meta:
        problems.append(f"{len(meta)} file-level record(s) still typed OP-5; "
                        f"first {meta[0]!r}")
    fl = df[df["exhibit_type"].isin(OM_FILE_LEVEL_EXHIBITS)]
    cost = [c for c in COLUMNS if c.startswith("cost_") and c != "cost_units"]
    with_amount = fl.loc[fl[cost].notna().any(axis=1), "record_id"].tolist()
    if with_amount:
        problems.append(f"{len(with_amount)} file-level record(s) carry an "
                        f"amount; first {with_amount[0]!r}")
    not_om = fl.loc[fl["appropriation_type"] != "O&M", "record_id"].tolist()
    if not_om:
        problems.append(f"{len(not_om)} file-level record(s) outside O&M; "
                        f"first {not_om[0]!r}")
    bad_id = [r.record_id for r in fl.itertuples(index=False)
              if r.record_id != make_id(r.source_file, r.line_item_title, 0)]
    if bad_id:
        problems.append(f"{len(bad_id)} file-level record_id(s) not the "
                        f"raw-Name content key; first {bad_id[0]!r}")
    return problems


def blank_record():
    """Return a dict pre-filled with all schema columns set to None/''."""
    return {col: None for col in COLUMNS}


# =============================================================================
# XML Parser — Procurement (P-1)
# =============================================================================

def find_item_lists(root, list_tag, ns):
    """Locate every item list, descending into MasterJustificationBooks.

    DBDP-103 c10521 Ruling 2 (AR CONCUR c10525): the consolidated volume
    books are `MasterJustificationBook` → `JustificationBookGroupList` →
    `JustificationBook`, each child book carrying its OWN LineItemList /
    ProgramElementList. A root-level find() reaches none of them, which is
    why the authorized DTRA/USCYBERCOM recoveries silently yielded zero.
    Bounded traversal: root-level list if present, else every descendant
    JustificationBook's list. Same fields, same discriminator downstream.
    """
    direct = root.find(f"{{{ns}}}{list_tag}") if ns else root.find(list_tag)
    if direct is not None:
        return [direct]
    if local_name(root.tag) != "MasterJustificationBook":
        return []
    found = []
    for el in root.iter():
        if local_name(el.tag) == "JustificationBook":
            for child in el:
                if local_name(child.tag) == list_tag:
                    found.append(child)
    return found


def check_allowlist_yield(fname, allowlist, seen_agencies):
    """Volume-book allowlist non-empty guard (DBDP-103 TC-B1-EX-02).

    AR c10488(b) binding note: an allowlisted agency yielding ZERO rows from
    its volume must HARD-FAIL AT PARSE, not at test — a silent empty recovery
    would drop DTRA/USCYBERCOM without tripping the "present exactly once"
    assertion until test time. This is the under-counting complement to the
    inclusion ledger's over-counting (double-count) guard.
    Match is exact on the normalized agency string (DBDP-106 norm discipline).
    """
    empty = [a for a in allowlist if norm_key(a) not in seen_agencies]
    if empty:
        print(f"  [FATAL] volume allowlist: {fname} yielded ZERO rows for "
              f"allowlisted agency(ies) {empty} — the authorized volume-only "
              f"recovery produced nothing (DBDP-103 TC-B1-EX-02 / AR c10488b). "
              f"Agencies present in file: {sorted(seen_agencies)[:8]}")
        sys.exit(1)


def parse_procurement_xml(filepath, allowlist=None):
    records = []
    fname = Path(filepath).name

    try:
        tree = ET.parse(filepath)
        root = tree.getroot()
    except ET.ParseError as e:
        print(f"    [WARN] XML parse error: {fname} — {e}")
        return records

    book = {
        "year"        : elem_text(root, "BudgetYear",        JB_NS),
        "cycle"       : elem_text(root, "BudgetCycle",       JB_NS),
        "date"        : elem_text(root, "SubmissionDate",     JB_NS),
        "agency"      : elem_text(root, "ServiceAgencyName",  JB_NS),
        "approp_code" : elem_text(root, "AppropriationCode",  JB_NS),
        "approp_name" : elem_text(root, "AppropriationName",  JB_NS),
    }

    # DBDP-103 Ruling 2: traverse into MasterJustificationBook child books
    item_lists = find_item_lists(root, "LineItemList", PROC_NS)

    # DBDP-103: volume-book agency allowlist — keyed on the per-row
    # ServiceAgencyName CONTENT (not position), manifest-declared. Rows
    # outside the allowlist are the agency books' content and are skipped
    # here to avoid the double-count.
    allow_norm = {norm_key(a) for a in (allowlist or [])}
    seen_agencies = set()

    if not item_lists:
        # Ruling 2 ordering fix: for an ALLOWLISTED file this is a hard-fail,
        # never an INFO-skip — a silent zero here is exactly the failure the
        # zero-row guard exists to stop (an authorized recovery vanishing).
        if allow_norm:
            print(f"  [FATAL] volume traversal: no LineItemList found in "
                  f"{fname} after MasterJustificationBook traversal, but the "
                  f"manifest declares an agency_allowlist {allowlist} — the "
                  f"authorized recovery cannot be satisfied (DBDP-103 R2)")
            sys.exit(1)
        print(f"    [INFO] No LineItemList in {fname} — skipping (combined volume?)")
        return records

    all_items = [li for lst in item_lists
                 for li in lst.findall(f"{{{PROC_NS}}}LineItem")]
    for idx, li in enumerate(all_items):
        if allow_norm:
            row_agency = elem_text(li, "ServiceAgencyName", PROC_NS)
            if norm_key(row_agency) not in allow_norm:
                continue
            seen_agencies.add(norm_key(row_agency))
        li_num   = elem_text(li, "LineItemNumber",           PROC_NS)
        li_title = elem_text(li, "LineItemTitle",            PROC_NS)
        ba_num   = elem_text(li, "BudgetActivityNumber",     PROC_NS)
        ba_title = elem_text(li, "BudgetActivityTitle",      PROC_NS)
        bsa_num  = elem_text(li, "BudgetSubActivityNumber",  PROC_NS)
        bsa_ttl  = elem_text(li, "BudgetSubActivityTitle",   PROC_NS)
        agency   = elem_text(li, "ServiceAgencyName",        PROC_NS) or book["agency"]
        app_code = elem_text(li, "AppropriationNumber",      PROC_NS) or book["approp_code"]
        app_name = elem_text(li, "AppropriationTitle",       PROC_NS) or book["approp_name"]
        desc     = elem_text(li, "Description",              PROC_NS)
        just     = elem_text(li, "Justification",            PROC_NS)

        cost = {}
        rs = li.find(f"{{{PROC_NS}}}ResourceSummary")
        if rs is not None:
            tc = rs.find(f"{{{PROC_NS}}}TotalCost")
            if tc is not None:
                for field, tag in [
                    ("all_prior", "AllPriorYears"),
                    ("prior",     "PriorYear"),
                    ("current",   "CurrentYear"),
                    ("fy1base",   "BudgetYearOneBase"),
                    ("fy1",       "BudgetYearOne"),
                    ("fy2",       "BudgetYearTwo"),
                    ("fy3",       "BudgetYearThree"),
                    ("fy4",       "BudgetYearFour"),
                    ("fy5",       "BudgetYearFive"),
                ]:
                    cost[field] = elem_text(tc, tag, PROC_NS)

        r = blank_record()
        r.update({
            # DBDP-106 c10434 discriminator, BROADENED by DBDP-103 c10521
            # Ruling 1 (AR CONCUR c10525, Peter DECISION c10526): the FY26
            # corpus proved (source_file, line_item_number) non-unique —
            # PROC_WHS_PB_2026.xml carries LineItemNumber 31 twice, under
            # BSA 1 vs BSA 4 (a source-documented BSA-misplacement
            # correction). budget_sub_activity_number is a budget-structure
            # CODE (content), exactly symmetric to the R-2 precedent
            # (PE broadened with BA). P1LineNumber was rejected: it is the
            # P-1 display line number — disguised-positional material.
            # One uniform key across years; the 62 FY27 P-40 rows migrate
            # via the committed map (no prefix-equality — c10431 §2).
            "record_id"               : make_content_id(fname, li_num, bsa_num),
            "_disc_family"            : "P-40",
            "_disc_key"               : (norm_key(fname), norm_key(li_num),
                                         norm_key(bsa_num)),
            "budget_year"             : to_float(book["year"]),
            "budget_cycle"            : book["cycle"],
            "submission_date"         : book["date"],
            "service_agency_name"     : agency,
            "service_agency_acronym"  : acronym_from_filename(fname),
            "appropriation_code"      : app_code,
            "appropriation_name"      : app_name,
            "appropriation_type"      : "Procurement",
            "exhibit_type"            : "P-40",
            "source_file"             : fname,
            "file_format"             : "XML",
            "line_item_number"        : li_num,
            "line_item_title"         : li_title,
            "budget_activity_number"  : ba_num,
            "budget_activity_title"   : ba_title,
            "budget_sub_activity_number" : bsa_num,
            "budget_sub_activity_title"  : bsa_ttl,
            "program_element"         : "",
            "cost_all_prior_years"    : to_float(cost.get("all_prior")),
            "cost_prior_year"         : to_float(cost.get("prior")),
            "cost_current_year"       : to_float(cost.get("current")),
            # DBDP-103 c10529: raw BY slots; map_year_slots() anchors them to
            # the submission year. Base-vs-Total precedence UNCHANGED
            # (fy1base then fy1) — identical for every submission year.
            "_by_slots"               : [
                to_float(cost.get("fy1base") or cost.get("fy1")),
                to_float(cost.get("fy2")), to_float(cost.get("fy3")),
                to_float(cost.get("fy4")), to_float(cost.get("fy5")),
            ],
            "cost_units"              : li.get("totalCostUnits", "Millions"),
            "description"             : desc,
            "justification"           : just,
        })
        records.append(r)

    if allow_norm:
        check_allowlist_yield(fname, allowlist, seen_agencies)
    return records


# =============================================================================
# XML Parser — RDT&E (R-1)
# =============================================================================

def parse_rdte_xml(filepath, allowlist=None):
    records = []
    fname = Path(filepath).name

    try:
        tree = ET.parse(filepath)
        root = tree.getroot()
    except ET.ParseError as e:
        print(f"    [WARN] XML parse error: {fname} — {e}")
        return records

    book = {
        "year"        : elem_text(root, "BudgetYear",        JB_NS),
        "cycle"       : elem_text(root, "BudgetCycle",       JB_NS),
        "date"        : elem_text(root, "SubmissionDate",     JB_NS),
        "agency"      : elem_text(root, "ServiceAgencyName",  JB_NS),
        "approp_code" : elem_text(root, "AppropriationCode",  JB_NS),
        "approp_name" : elem_text(root, "AppropriationName",  JB_NS),
    }

    # DBDP-103 Ruling 2: root-level list, else descend into the child books
    pe_lists = []
    r2_ns    = None
    for child in root:
        if local_name(child.tag) == "ProgramElementList":
            pe_lists = [child]
            r2_ns    = child.tag.split("}")[0].lstrip("{") if "}" in child.tag else ""
            break
    if not pe_lists and local_name(root.tag) == "MasterJustificationBook":
        for el in root.iter():
            if local_name(el.tag) == "JustificationBook":
                for c in el:
                    if local_name(c.tag) == "ProgramElementList":
                        pe_lists.append(c)
                        if r2_ns is None:
                            r2_ns = c.tag.split("}")[0].lstrip("{") if "}" in c.tag else ""

    # DBDP-103: volume-book agency allowlist (see parse_procurement_xml)
    allow_norm = {norm_key(a) for a in (allowlist or [])}
    seen_agencies = set()

    if not pe_lists:
        if allow_norm:   # Ruling 2 ordering fix — hard-fail, never INFO-skip
            print(f"  [FATAL] volume traversal: no ProgramElementList found in "
                  f"{fname} after MasterJustificationBook traversal, but the "
                  f"manifest declares an agency_allowlist {allowlist} — the "
                  f"authorized recovery cannot be satisfied (DBDP-103 R2)")
            sys.exit(1)
        print(f"    [INFO] No ProgramElementList in {fname} — skipping (combined volume?)")
        return records

    def r2(el, tag):
        return elem_text(el, tag, r2_ns)

    for idx, pe in enumerate([p for lst in pe_lists for p in lst]):
        if local_name(pe.tag) != "ProgramElement":
            continue

        if allow_norm:
            row_agency = r2(pe, "ServiceAgencyName")
            if norm_key(row_agency) not in allow_norm:
                continue
            seen_agencies.add(norm_key(row_agency))

        pe_num   = r2(pe, "ProgramElementNumber")
        pe_title = r2(pe, "ProgramElementTitle")
        ba_num   = r2(pe, "BudgetActivityNumber")
        ba_title = r2(pe, "BudgetActivityTitle")
        agency   = r2(pe, "ServiceAgencyName") or book["agency"]
        app_code = r2(pe, "AppropriationCode") or book["approp_code"]
        # DBDP-136: direct PE narrative only; project text belongs to DBDP-139.
        desc     = r2(pe, "ProgramElementMissionDescription")

        cost = {}
        pef = pe.find(f"{{{r2_ns}}}ProgramElementFunding")
        if pef is not None:
            for field, tag in [
                ("all_prior", "AllPriorYears"),
                ("prior",     "PriorYear"),
                ("current",   "CurrentYear"),
                ("fy1base",   "BudgetYearOneBase"),
                ("fy1",       "BudgetYearOne"),
                ("fy2",       "BudgetYearTwo"),
                ("fy3",       "BudgetYearThree"),
                ("fy4",       "BudgetYearFour"),
                ("fy5",       "BudgetYearFive"),
            ]:
                cost[field] = r2(pef, tag)

        r = blank_record()
        r.update({
            # DBDP-106 c10434: content discriminator (source_file,
            # program_element, budget_activity_number) — PE alone is not
            # unique (3 OSW PE-across-BA pairs); enumerate index removed
            "record_id"               : make_content_id(fname, pe_num, ba_num),
            "_disc_family"            : "R-2",
            "_disc_key"               : (norm_key(fname), norm_key(pe_num), norm_key(ba_num)),
            "budget_year"             : to_float(book["year"]),
            "budget_cycle"            : book["cycle"],
            "submission_date"         : book["date"],
            "service_agency_name"     : agency,
            "service_agency_acronym"  : acronym_from_filename(fname),
            "appropriation_code"      : app_code,
            "appropriation_name"      : book["approp_name"],
            "appropriation_type"      : "RDT&E",
            "exhibit_type"            : "R-2",
            "source_file"             : fname,
            "file_format"             : "XML",
            "line_item_number"        : "",
            "line_item_title"         : pe_title,
            "budget_activity_number"  : ba_num,
            "budget_activity_title"   : ba_title,
            "budget_sub_activity_number" : "",
            "budget_sub_activity_title"  : "",
            "program_element"         : pe_num,
            "cost_all_prior_years"    : to_float(cost.get("all_prior")),
            "cost_prior_year"         : to_float(cost.get("prior")),
            "cost_current_year"       : to_float(cost.get("current")),
            # DBDP-103 c10529: raw BY slots; map_year_slots() anchors them to
            # the submission year. Base-vs-Total precedence UNCHANGED
            # (fy1base then fy1) — identical for every submission year.
            "_by_slots"               : [
                to_float(cost.get("fy1base") or cost.get("fy1")),
                to_float(cost.get("fy2")), to_float(cost.get("fy3")),
                to_float(cost.get("fy4")), to_float(cost.get("fy5")),
            ],
            "cost_units"              : pe.get("monetaryUnit", "Millions"),
            "description"             : desc,
            "justification"           : "",
        })
        records.append(r)

    if allow_norm:
        check_allowlist_yield(fname, allowlist, seen_agencies)
    return records


# =============================================================================
# JSON Parser — O&M, DWCF, DHP
# Extracts line items from Grid/Rows structure.
# Values in source JSON are in thousands; converted to millions here.
# Falls back to metadata-level record if no Grid data found.
# =============================================================================

def _sag_from_go_name(name):
    """Strip exhibit suffix from GeneratedOutput names.
    'Combat Development Activities OP-5' → 'Combat Development Activities'
    """
    if not name:
        return ""
    return re.sub(r"\s*(OP-5|OP5|J-Book|Exhibit)\s*$", "", name,
                  flags=re.IGNORECASE).strip()


def _json_cell(row, *codes):
    """Extract cell value from a Grid Row by ColumnCode."""
    for code in codes:
        for cell in row.get("Cells", []):
            if cell.get("ColumnCode") == code:
                v = cell.get("Value")
                return str(v).strip() if v is not None else ""
    return ""


def _walk_json_grids(node, ctx, seen_codes, raw_rows, depth=0, targets=None):
    """
    Recursively walk the JSON exhibit tree.
    Collect data rows from TARGET grid codes into raw_rows.
    ctx carries SAG title inferred from GeneratedOutput names.
    """
    if depth > 25:
        return
    if isinstance(node, list):
        for item in node:
            _walk_json_grids(item, ctx, seen_codes, raw_rows, depth + 1, targets)
        return
    if not isinstance(node, dict):
        return

    new_ctx = dict(ctx)

    # GeneratedOutput nodes carry SAG/BA identity in their Name field
    if "GeneratedOutput" in node:
        go = node["GeneratedOutput"]
        go_name = go.get("Name", "") or ""
        sag = _sag_from_go_name(go_name)
        if sag:
            new_ctx["sag_title"] = sag
        _walk_json_grids(go, new_ctx, seen_codes, raw_rows, depth + 1, targets)
        return

    node_type = node.get("Type", "")

    # Process Grid nodes with row data
    if node_type == "Grid" and "Rows" in node:
        grid_code = node.get("Code", "") or ""
        if grid_code in (targets if targets is not None else JSON_TARGET_GRIDS):
            for row in node.get("Rows", []):
                if row.get("Type") != "data":
                    continue
                row_code = row.get("Code", "")

                # Deduplicate by row Code across all grids
                if row_code and row_code in seen_codes:
                    continue
                if row_code:
                    seen_codes.add(row_code)

                label = _json_cell(row,
                                   "RowText", "ProgElem", "SubAct",
                                   "BudgActi", "Line")
                py  = to_float(_json_cell(row, "Py"))
                cy  = to_float(_json_cell(row, "Cy"))
                by1 = to_float(_json_cell(row, "By1"))

                # Only keep rows with at least one dollar value
                if py is None and cy is None and by1 is None:
                    continue

                raw_rows.append({
                    "grid_code": grid_code,
                    "row_code":  row_code,
                    "line_no":   _json_cell(row, "Line"),
                    "sag_title": new_ctx.get("sag_title", ""),
                    "label":     label,
                    "py":        py,
                    "cy":        cy,
                    "by1":       by1,
                })

    # Recurse — skip blob fields
    for k, v in node.items():
        if k in ("ByteArray", "Uploads"):
            continue
        if isinstance(v, (dict, list)):
            _walk_json_grids(v, new_ctx, seen_codes, raw_rows, depth + 1, targets)


def parse_json_exhibit(filepath, source_file=None):
    """
    Parse an O&M / DWCF / DHP JSON file at the line-item level.

    Extracts program-element rows from Op5Part1 and OP53a Grid nodes.
    Deduplicates: when OP53a rows exist, individual-SAG Op5Part1 rows
    that duplicate the same labels are suppressed (they are the same data
    repeated in a single-SAG view of the combined grid).

    Dollar values in source JSON are in thousands ($K).
    This function divides by 1,000 so cost columns are in millions ($M),
    matching the XML-sourced P-1 / R-1 records.

    Falls back to parse_json_metadata() for files with no Grid data
    (e.g., OP-8 civilian personnel, PB-* exhibits, DWCF J-Books).

    DBDP-173: `source_file` is the file's registered record-lineage name. It
    names the records (source_file, record_id, the collision discriminator),
    so a file that shares its on-disk basename with another submission's
    file (FY26 and FY27 SOCOM_OP-5.json) keeps its own lineage. Everything
    read FROM the file (acronym, target grids, aggregate skip) still goes by
    the on-disk name. Omitted, it is the on-disk name, as before.
    """
    fname = Path(filepath).name
    lineage = source_file or fname
    fpath = str(filepath).replace("\\", "/")

    # Skip aggregate/summary volume files
    if fname in JSON_AGGREGATE_FILES:
        return []

    try:
        with open(filepath, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        print(f"    [WARN] JSON parse error: {fname} — {e}")
        return []

    meta = data.get("Metadata", {})
    go   = data.get("GeneratedOutput", {})

    # Determine appropriation type from folder
    if "01_Operation_and_Maintenance" in fpath:
        approp_type  = "O&M"
        exhibit_type = "OP-5"
    elif "06_Defense_Working_Capital_Fund" in fpath:
        approp_type  = "DWCF"
        exhibit_type = "RF-1"
    elif "09_Defense_Health_Program" in fpath:
        approp_type  = "DHP"
        exhibit_type = "DHP"
    else:
        approp_type  = "Unknown"
        exhibit_type = "Unknown"

    agency_name     = meta.get("ServiceAgencyName", "")
    approp_code     = meta.get("AppropriationNumber", "")
    budget_cycle    = meta.get("BudgetCycle", "PB")
    submission_date = meta.get("SubmissionDate", "")
    # Note: BudgetYear in JSON metadata = current year (FY2026).
    # All files are FY2027 PB submissions, so budget_year is 2027.
    budget_year     = 2027.0
    acronym         = acronym_from_filename(fname)

    # Walk tree to collect raw grid rows
    raw_rows   = []
    seen_codes = set()
    targets = JSON_TARGET_GRIDS | DHP_FILE_TARGET_GRIDS.get(fname, set())
    _walk_json_grids({"GeneratedOutput": go}, {}, seen_codes, raw_rows,
                     targets=targets)

    # No grid data found — fall back to metadata-level record
    if not raw_rows:
        return parse_json_metadata(filepath, source_file=lineage)

    # ── Deduplication ─────────────────────────────────────────────────────────
    # Each JSON file may contain two overlapping views of the same SAG data:
    #   Op5Part1 — one row per SAG, plus (in multi-SAG files) an aggregate
    #              totals row whose value equals the sum of all SAG rows.
    #   OP53a    — combined view of all SAGs (RowText cells are always empty).
    #
    # Previous label-matching approach failed because OP53a RowText is empty,
    # so no Op5Part1 rows were ever suppressed — causing 2-3× double-counting.
    # Fix:
    #   1. If OP53a rows exist → use OP53a exclusively; drop all Op5Part1.
    #   2. If only Op5Part1 rows exist → keep them, but remove any row whose
    #      By1 value equals the sum of all other rows (the aggregate totals
    #      row).  2 * row_by1 ≈ total_by1 identifies it reliably.

    # ── Target-set-aware selection (DBDP-103 c10521 Ruling 3; AR c10525) ─────
    # Each dedup mechanism is scoped to its DOCUMENTED purpose:
    #   • val-map value-tuple dedup  → only among OP53a rows (its DBDP-62
    #     lineage: the two-level OP53a structure)
    #   • aggregate-row heuristic    → only among Op5Part1 rows
    #   • file-scoped target rows (OP32AGrid) → pass through undeduplicated;
    #     their 113 distinct row Codes carry identity, and scoping them OUT
    #     of the val-map PREVENTS a DBDP-62-class error (two distinct
    #     object-class rows colliding on a value-tuple coincidence) rather
    #     than risking one. Not unguarded: the (source_file, row_code)
    #     discriminator hard-fails duplicates and the $2,031,191K tie
    #     catches wiring errors.
    # Previously the else-branch kept only Op5Part1, so a file with neither
    # OP53a nor Op5Part1 (DHP Vol III) lost every row it had collected.
    file_scoped = DHP_FILE_TARGET_GRIDS.get(fname, set())
    scoped_rows = [r for r in raw_rows if r["grid_code"] in file_scoped]

    has_op53a = any(r["grid_code"] == "OP53a" for r in raw_rows)

    if has_op53a:
        # Two levels of OP53a exist in some files:
        #   - a top-level combined grid (one row per SAG, generic sag_title)
        #   - per-SAG grids (one row each, SAG-specific sag_title -- preferred)
        # Row codes differ between levels, so seen_codes dedup doesn't help.
        # Deduplicate by (py, cy, by1) value tuple; last occurrence wins so
        # per-SAG copies (deeper in the tree, richer context) take priority.
        val_map: dict = {}
        for r in raw_rows:
            if r["grid_code"] != "OP53a":
                continue
            key = (r["py"], r["cy"], r["by1"])
            val_map[key] = r          # last write wins
        filtered = list(val_map.values())
    else:
        op5 = [r for r in raw_rows if r["grid_code"] == "Op5Part1"]
        if len(op5) > 1:
            total_by1 = sum(r["by1"] or 0.0 for r in op5)
            # Aggregate row: its By1 equals the sum of all other rows,
            # i.e. 2 * row_by1 ≈ total_by1.  Tolerance: $1K.
            op5 = [
                r for r in op5
                if abs((r["by1"] or 0.0) * 2 - total_by1) > 1.0
            ]
        filtered = op5

    # file-scoped target rows join the selection undeduplicated
    filtered = filtered + scoped_rows

    records = []
    for i, row in enumerate(filtered):

        # Convert from thousands ($K) → millions ($M)
        def k_to_m(v):
            return round(v / 1000.0, 6) if v is not None else None

        r = blank_record()
        r.update({
            # DBDP-106 c10434: content discriminator (source_file, row_code)
            # — the source-carried grid row Code; label fallback and
            # enumerate index removed (row_code present on 100% of filtered
            # rows at base; a future empty row_code duplicates the key and
            # trips the collision hard-fail)
            "record_id"                  : make_content_id(lineage, row["row_code"]),
            "_disc_family"               : "OP-5",
            "_disc_key"                  : (norm_key(lineage), norm_key(row["row_code"])),
            "budget_year"                : budget_year,
            "budget_cycle"               : budget_cycle,
            "submission_date"            : submission_date,
            "service_agency_name"        : agency_name,
            "service_agency_acronym"     : acronym,
            "appropriation_code"         : approp_code,
            "appropriation_name"         : agency_name,
            "appropriation_type"         : approp_type,
            "exhibit_type"               : exhibit_type,
            "source_file"                : lineage,
            "file_format"                : "JSON",
            "line_item_number"           : "",
            "_op32_line_code"            : row["line_no"] if row["grid_code"] == "OP32AGrid" else "",
            "line_item_title"            : row["label"],
            "budget_activity_number"     : "",
            "budget_activity_title"      : row["sag_title"],
            "budget_sub_activity_number" : "",
            "budget_sub_activity_title"  : "",
            "program_element"            : "",
            "cost_all_prior_years"       : None,
            "cost_prior_year"            : k_to_m(row["py"]),
            "cost_current_year"          : k_to_m(row["cy"]),
            "_by_slots"                  : [k_to_m(row["by1"]), None,
                                            None, None, None],
            "cost_fy2028"                : None,
            "cost_fy2029"                : None,
            "cost_fy2030"                : None,
            "cost_fy2031"                : None,
            "cost_units"                 : "Millions",
            "description"                : "",
            "justification"              : "",
        })
        records.append(r)

    return records


def parse_json_metadata(filepath, source_file=None):
    """
    Metadata-level fallback parser for JSON files with no Grid structure
    (OP-8 civilian personnel, PB-* exhibits, DWCF J-Books, etc.).
    Produces one summary record per file. `source_file` is the registered
    lineage name, as in parse_json_exhibit (DBDP-173).
    """
    records = []
    fname = Path(filepath).name
    lineage = source_file or fname
    fpath = str(filepath).replace("\\", "/")

    if fname in JSON_AGGREGATE_FILES:
        return []

    try:
        with open(filepath, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        print(f"    [WARN] JSON parse error: {fname} — {e}")
        return records

    meta   = data.get("Metadata", {})
    output = data.get("GeneratedOutput", {})

    if "01_Operation_and_Maintenance" in fpath:
        approp_type  = "O&M"
        # DBDP-153 (Peter c11149): a file-level record is not an OP-5 line;
        # type it as the exhibit its source names. ID and label unchanged.
        exhibit_type = om_file_level_exhibit(output)
    elif "06_Defense_Working_Capital_Fund" in fpath:
        approp_type  = "DWCF"
        exhibit_type = "RF-1"
    elif "09_Defense_Health_Program" in fpath:
        approp_type  = "DHP"
        exhibit_type = "DHP"
    else:
        approp_type  = "Unknown"
        exhibit_type = "Unknown"

    name = output.get("Name", "") or output.get("Description", "")
    desc = output.get("Description", "")

    r = blank_record()
    r.update({
        "record_id"              : make_id(lineage, name, 0),
        "budget_year"            : 2027.0,
        "budget_cycle"           : meta.get("BudgetCycle", ""),
        "submission_date"        : meta.get("SubmissionDate", ""),
        "service_agency_name"    : meta.get("ServiceAgencyName", ""),
        "service_agency_acronym" : acronym_from_filename(fname),
        "appropriation_code"     : meta.get("AppropriationNumber", ""),
        "appropriation_name"     : meta.get("ServiceAgencyName", ""),
        "appropriation_type"     : approp_type,
        "exhibit_type"           : exhibit_type,
        "source_file"            : lineage,
        "file_format"            : "JSON",
        "line_item_title"        : name,
        "description"            : desc,
        "cost_units"             : "Millions",
    })
    records.append(r)
    return records


# =============================================================================
# XML Parser — MHS J-Book (SpreadsheetML format)
# =============================================================================
#
# The two MHS files use Excel's SpreadsheetML XML format, not the DTIC standard
# XML used by P-1/R-1.  Cells may contain HTML child elements (<Font>) so text
# must be extracted via itertext(), not .text.
#
# Vol 1  (COMP_PSCP)  : BA O&M sub-activity breakdown (7 rows, $K)
#         approp 0130D, sub-acts 010-070, cols 26/32/59
# Vol 2  (SMR)        : Per-service medical readiness detail rows ($K)
#         Army APPN 2020A, Navy 2021A, AF 3400 — SAG + description + FY values
#
# All values are in $K in the source; converted to $M here (/1000).
# =============================================================================

MHS_SS_NS = "urn:schemas-microsoft-com:office:spreadsheet"


def _ss(tag):
    return f"{{{MHS_SS_NS}}}{tag}"


def _mhs_cell_text(cell):
    """Extract text from a SpreadsheetML cell, handling embedded HTML elements."""
    data = cell.find(_ss("Data"))
    if data is None:
        return ""
    text = "".join(data.itertext()).strip()
    return re.sub(r"\s+", " ", text).strip()


def _mhs_row_cells(row):
    """
    Return a 1-indexed list of cell strings for a SpreadsheetML row.
    Respects ss:Index attributes for sparse rows.
    Index 1 → cells[0], Index N → cells[N-1].
    """
    cells = []
    for cell in row.findall(_ss("Cell")):
        idx = cell.get(_ss("Index"))
        text = _mhs_cell_text(cell)
        if idx:
            col = int(idx)          # 1-based
            while len(cells) < col - 1:
                cells.append("")
            cells.append(text)
        else:
            cells.append(text)
    return cells  # cells[0] = column 1


def _mhs_col(cells, col):
    """Return cell value at 1-based column col, or '' if out of range."""
    if col < 1 or col > len(cells):
        return ""
    return cells[col - 1]


def _mhs_float(cells, col):
    """Return float at 1-based column col, or None if blank/non-numeric."""
    val = _mhs_col(cells, col)
    if not val or val in ("-", "–", "—", "$-", "$ -"):
        return None
    val = re.sub(r"[,$]", "", val)
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _mhs_k_to_m(v):
    """Convert $K to $M."""
    return round(v / 1000.0, 6) if v is not None else None


def _mhs_get_rows(filepath):
    """Parse a SpreadsheetML file and return all Row elements from the first worksheet."""
    tree = ET.parse(filepath)
    root = tree.getroot()
    ws = root.find(".//" + _ss("Worksheet"))
    if ws is None:
        return []
    table = ws.find(_ss("Table"))
    if table is None:
        return []
    return table.findall(_ss("Row"))


# ── DBDP-132: account 0146D, Private Sector Care Program (PSCP) ──────────────
# Design c10751 as revised by c10763; OpenAI APPROVE c10771; Peter c10774.
# In the FY2027 President's Budget request, Private Sector Care moved from
# account 0130 (BAG 2) to the new account 0146. Vol 1 prints the 0146D O-1
# line only inside one merged text cell, so the 0130D cell reader never sees
# it. The extractor below is pinned to ONE source by file name AND manifest
# sha256; its hard stops apply to that source only. Any other MHS Vol 1
# vintage is parsed exactly as before, with no 0146D step.
MHS_PSCP_SOURCE = "MHS_PB27_J-Book-Vol1-COMP_PSCP.xml"
MHS_PSCP_SHA256 = "e22316c9a039a8c0bf28b7c1de6bf353f211ec503bc7192484372a5dc67b0c6f"

# Peter c10774: store the line as printed in the J-Book (020) and crosswalk it
# to the consolidated O-1 line (010). The two lines are the SAME request, not
# amounts to add. Never join 0146D on the line number alone: 0130D also has a
# line 020 (its historical Private Sector Care line).
MHS_PSCP_LINE_CROSSWALK = {
    # (J-Book account, J-Book line) -> (consolidated O-1 account, O-1 line)
    ("0146D", "020"): ("0146D", "010"),
}

# Facts of the pinned source, checked by the post-run assertion block.
MHS_PSCP_PINS = {
    "pscp_fy27_request_k": 22175472,     # 0146D O-1 line, FY2027 Request
    "op5_subactivities": 12,             # PSCP OP-5 Part A rows
    "comp_rows": 7,                      # 0130D rows emitted from this file
    "comp_fy27_sum_m": 18955.553,        # their FY2027 sum ($M)
}

# Control results from the last pinned-source parse (read by the post-run
# assertion block; same pattern as VERIFICATION_EVENTS).
MHS_PSCP_CONTROLS = {}


class PscpControlError(Exception):
    """DBDP-132 hard stop: the pinned 0146D source is not as expected."""


_PSCP_TOKEN = r"(?:[\d,]+|-)"
_PSCP_TOKENS = rf"({_PSCP_TOKEN}(?:\s+{_PSCP_TOKEN})*)"
_PSCP_DETAIL_RE = re.compile(rf"^0146D\s+(\d{{3}})\s+(\S.*?\S)\s+{_PSCP_TOKENS}$")
_PSCP_TOTAL_RE = re.compile(rf"^TOTAL,\s*BA\s*01:\s*(\S.*?\S)\s+{_PSCP_TOKENS}$")
_PSCP_PART_C_RE = re.compile(
    r"FY 2026 Normalized Current Estimate \$([\d,]+)\s+"
    r"6\. Price Change \$([\d,]+)\s+"
    r"7\. Functional Transfers \(\$([\d,]+)\)")
_PSCP_TRANSFER_OUT_RE = re.compile(
    r"Establishment of PSCP Appropriation \(\$([\d,]+)\)")

# The seven O-1 columns of the 0146D line, in printed order (row header).
PSCP_O1_COLUMNS = ("FY 2025 Actuals", "FY 2026 Enacted",
                   "FY 2026 Mandatory Spend", "FY 2026 Total",
                   "FY 2027 Request", "FY 2027 Mandatory Request",
                   "FY 2027 Total")


def _pscp_raw_lines(cell):
    """Raw text lines of a SpreadsheetML cell, NBSPs as spaces, stripped."""
    data = cell.find(_ss("Data"))
    if data is None:
        return []
    raw = "".join(data.itertext()).replace("\xa0", " ")
    return [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]


def _pscp_tokens(text):
    """'- 22,175,472' -> [None, 22175472]. A dash is a blank, never zero."""
    return [None if t == "-" else int(t.replace(",", "")) for t in text.split()]


def _pscp_k(text):
    return int(text.replace(",", ""))


def _pscp_find_col(cells, header):
    cols = [i + 1 for i, v in enumerate(cells) if v == header]
    if len(cols) != 1:
        raise PscpControlError(
            f"expected one '{header}' column, found {len(cols)}")
    return cols[0]


def _pscp_op5_part_a(rows, start):
    """PSCP OP-5 Part A: the first 'A. BA Subactivities' table after row
    index `start`. Returns (subactivity values $K, printed total $K, index
    of the Total row)."""
    for i in range(start, len(rows)):
        cells = _mhs_row_cells(rows[i])
        if _mhs_col(cells, 1).startswith("A. BA Subactivities"):
            col = _pscp_find_col(cells, "FY 2027 Request")
            break
    else:
        raise PscpControlError("no PSCP OP-5 Part A table after the 0146D line")
    values = []
    for j in range(i + 1, len(rows)):
        cells = _mhs_row_cells(rows[j])
        label = _mhs_col(cells, 1)
        if label == "Total":
            total = _mhs_float(cells, col)
            if total is None:
                raise PscpControlError("PSCP OP-5 Part A Total has no FY 2027 amount")
            return values, int(total), j
        if re.match(r"^\d+[.,]\s", label):
            v = _mhs_float(cells, col)
            if v is None:
                raise PscpControlError(
                    f"PSCP OP-5 subactivity {label!r} has no FY 2027 amount")
            values.append(int(v))
    raise PscpControlError("PSCP OP-5 Part A has no Total row")


def _pscp_op5_part_b(rows, start):
    """PSCP OP-5 Part B, FY 2026/FY 2027 column: baseline, price, transfers,
    program changes and current estimate, each found exactly once."""
    for i in range(start, len(rows)):
        cells = _mhs_row_cells(rows[i])
        if _mhs_col(cells, 1).startswith("B. Reconciliation Summary"):
            col = _pscp_find_col(cells, "Change FY 2026/FY 2027")
            break
    else:
        raise PscpControlError("no PSCP OP-5 Part B after Part A")
    wanted = {"BASELINE FUNDING": "baseline", "Price Changes": "price",
              "Functional Transfers": "transfers", "Program Changes": "program",
              "CURRENT ESTIMATE": "current"}
    found = {}
    for j in range(i + 1, len(rows)):
        cells = _mhs_row_cells(rows[j])
        key = wanted.get(_mhs_col(cells, 1))
        if key is None:
            continue
        if key in found:
            raise PscpControlError(f"PSCP OP-5 Part B row {key!r} appears twice")
        v = _mhs_float(cells, col)
        if v is None:
            raise PscpControlError(f"PSCP OP-5 Part B row {key!r} has no FY 2027 amount")
        found[key] = int(v)
        if key == "current":
            break
    missing = sorted(set(wanted.values()) - set(found))
    if missing:
        raise PscpControlError(f"PSCP OP-5 Part B rows missing: {missing}")
    return found


def _extract_mhs_pscp_0146d(rows, fname, comp_records):
    """DBDP-132: the one 0146D record of the pinned Vol 1 source, plus its
    controls. Raises PscpControlError on anything outside the expected
    structure; never guesses, never uses row numbers.

    comp_records: the 0130D records already parsed from the same file (for
    the 0130 Part C transfer tie)."""
    detail, total = [], []
    for i, row in enumerate(rows):
        for cell in row.findall(_ss("Cell")):
            lines = _pscp_raw_lines(cell)
            hits = [m for m in map(_PSCP_DETAIL_RE.match, lines) if m]
            if hits:
                detail += [(i, m) for m in hits]
                total += [m for m in map(_PSCP_TOTAL_RE.match, lines) if m]
    if len(detail) != 1:
        raise PscpControlError(f"expected exactly one 0146D O-1 line, found {len(detail)}")
    row_i, m = detail[0]
    line, title = m.group(1), m.group(2)
    tokens = _pscp_tokens(m.group(3))
    if len(tokens) != len(PSCP_O1_COLUMNS):
        raise PscpControlError(
            f"0146D line has {len(tokens)} amount tokens, expected {len(PSCP_O1_COLUMNS)}")
    if len(total) != 1:
        raise PscpControlError(
            f"expected one TOTAL, BA 01 line with the 0146D line, found {len(total)}")
    total_tokens = _pscp_tokens(total[0].group(2))
    if total_tokens != tokens:
        raise PscpControlError(
            f"TOTAL, BA 01 {total_tokens} differs from the 0146D line {tokens}")
    amounts = dict(zip(PSCP_O1_COLUMNS, tokens))
    fy27 = amounts["FY 2027 Request"]
    if fy27 is None:
        raise PscpControlError("0146D line has no FY 2027 Request amount")

    # Control: PSCP OP-5 Part A (12 subactivities) ties to the O-1 line.
    subs, op5_total, total_j = _pscp_op5_part_a(rows, row_i + 1)
    if sum(subs) != op5_total or op5_total != fy27:
        raise PscpControlError(
            f"PSCP OP-5 Part A: {len(subs)} rows sum {sum(subs):,}K, printed "
            f"total {op5_total:,}K, O-1 line {fy27:,}K")

    # Control: PSCP OP-5 Part B reconciles to the same request.
    b = _pscp_op5_part_b(rows, total_j + 1)
    b_sum = b["baseline"] + b["price"] + b["transfers"] + b["program"]
    if b_sum != b["current"] or b["current"] != fy27:
        raise PscpControlError(
            f"PSCP OP-5 Part B: baseline+price+transfers+program {b_sum:,}K, "
            f"current estimate {b['current']:,}K, O-1 line {fy27:,}K")

    # Control: the 0130 Part C transfer out equals the PSCP transfer in, and
    # starts from 0130D line 020's FY2026 enacted amount.
    part_c = []
    for row in rows:
        for cell in row.findall(_ss("Cell")):
            text = _mhs_cell_text(cell)
            out = _PSCP_TRANSFER_OUT_RE.search(text)
            pc = _PSCP_PART_C_RE.search(text)
            if out and pc:
                part_c.append((pc, out))
    if len(part_c) != 1:
        raise PscpControlError(
            f"expected one 0130 Part C transfer to PSCP, found {len(part_c)}")
    pc, out = part_c[0]
    est, price, xfer = (_pscp_k(pc.group(k)) for k in (1, 2, 3))
    xfer_out = _pscp_k(out.group(1))
    comp_psc = [r for r in comp_records if r["budget_sub_activity_number"] == line]
    comp_fy26 = (round(comp_psc[0]["cost_current_year"] * 1000)
                 if len(comp_psc) == 1 and comp_psc[0]["cost_current_year"] is not None
                 else None)
    if not (est + price == xfer == xfer_out == b["transfers"] and est == comp_fy26):
        raise PscpControlError(
            f"0130 Part C: estimate {est:,}K + price {price:,}K vs transfer "
            f"{xfer:,}K / {xfer_out:,}K, PSCP transfer in {b['transfers']:,}K, "
            f"0130D {line} FY2026 {comp_fy26}")

    r = blank_record()
    r.update({
        "record_id"                    : make_id(fname, "0146D", line),
        "budget_year"                  : 2027.0,
        "budget_cycle"                 : "PB",
        "submission_date"              : "2026-04",
        "service_agency_name"          : "Defense Health Agency",
        "service_agency_acronym"       : "DHA",
        "appropriation_code"           : "0146D",
        "appropriation_name"           : "Private Sector Care Program",
        "appropriation_type"           : "DHP",
        "exhibit_type"                 : "DHP-J-Book",
        "source_file"                  : fname,
        "file_format"                  : "XML",
        "budget_activity_number"       : "01",
        "budget_activity_title"        : "Operation & Maintenance",
        "budget_sub_activity_number"   : line,
        "budget_sub_activity_title"    : title,
        # same columns as 0130D: FY25 actuals, FY26 enacted, FY27 request;
        # mandatory and total columns are not loaded. Dashes stay null.
        "cost_prior_year"              : _mhs_k_to_m(amounts["FY 2025 Actuals"]),
        "cost_current_year"            : _mhs_k_to_m(amounts["FY 2026 Enacted"]),
        "_by_slots"                    : [_mhs_k_to_m(fy27), None,
                                          None, None, None],
        "cost_units"                   : "Millions",
    })
    controls = {
        "source_file": fname, "line": line, "o1_amounts_k": amounts,
        "total_ba01_matches": True, "op5_subactivities": len(subs),
        "op5_sum_k": sum(subs), "op5_total_k": op5_total, "part_b_k": b,
        "part_c_k": {"normalized_estimate": est, "price": price,
                     "transfer_out": xfer_out},
        "crosswalk": MHS_PSCP_LINE_CROSSWALK.get(("0146D", line)),
    }
    return r, controls


def check_mhs_pscp(df, controls):
    """DBDP-132 post-run assertions on the final frame (c10751 §6 as revised
    by c10763). Returns failure strings; empty = pass. Used by main() and by
    tests/test_dbdp132_mhs_0146d.py (one executable path)."""
    def m6(v):
        return None if v is None or pd.isna(v) else format(float(v), ".6f")

    fails = []
    pins = MHS_PSCP_PINS
    if controls.get("source_file") != MHS_PSCP_SOURCE:
        return ["pinned source parsed but the 0146D controls did not run"]
    src = df[df["source_file"] == MHS_PSCP_SOURCE]

    pscp = src[src["appropriation_code"] == "0146D"]
    if len(pscp) != 1:
        fails.append(f"expected 1 0146D record, found {len(pscp)}")
    else:
        r = pscp.iloc[0]
        line = r["budget_sub_activity_number"]
        if ("0146D", line) not in MHS_PSCP_LINE_CROSSWALK:
            fails.append(f"0146D line {line!r} has no crosswalk to the O-1")
        if r["record_id"] != make_id(MHS_PSCP_SOURCE, "0146D", line):
            fails.append("0146D record_id is not make_id(source_file, '0146D', line)")
        want = m6(pins["pscp_fy27_request_k"] / 1000.0)
        if m6(r["cost_fy2027"]) != want:
            fails.append(f"0146D cost_fy2027 {m6(r['cost_fy2027'])} != {want}")
        for col in ("cost_prior_year", "cost_current_year",
                    "cost_fy2025", "cost_fy2026"):
            if m6(r[col]) is not None:
                fails.append(f"0146D {col} is {m6(r[col])}; the source prints a "
                             f"dash, which must stay blank")

    if controls.get("op5_subactivities") != pins["op5_subactivities"]:
        fails.append(f"PSCP OP-5 Part A has {controls.get('op5_subactivities')} "
                     f"rows, expected {pins['op5_subactivities']}")
    k = pins["pscp_fy27_request_k"]
    ties = (controls.get("o1_amounts_k", {}).get("FY 2027 Request"),
            controls.get("op5_sum_k"), controls.get("op5_total_k"),
            controls.get("part_b_k", {}).get("current"))
    if not controls.get("total_ba01_matches") or any(t != k for t in ties):
        fails.append(f"0146D controls do not all tie to {k:,}K: {ties}")

    comp = src[src["appropriation_code"] == "0130D"]
    comp_sum = m6(comp["cost_fy2027"].sum(min_count=1))
    if len(comp) != pins["comp_rows"] or comp_sum != m6(pins["comp_fy27_sum_m"]):
        fails.append(f"0130D changed: {len(comp)} rows, FY2027 sum {comp_sum} "
                     f"(expected {pins['comp_rows']} rows, "
                     f"{m6(pins['comp_fy27_sum_m'])})")
    comp_psc = comp[comp["budget_sub_activity_number"] == "020"]
    if len(comp_psc) != 1 or m6(comp_psc.iloc[0]["cost_fy2027"]) is not None:
        fails.append("0130D line 020 FY2027 must stay blank (it moved to 0146D)")

    if src["record_id"].duplicated().any():
        fails.append("record_id not unique within the pinned Vol 1 source")
    return fails


def _parse_mhs_vol1(filepath, manifest=None):
    """
    Extract BA O&M sub-activity line items from Vol 1 (COMP_PSCP).

    Target rows (1-indexed) have:
      col 1 = '0130D'   (appropriation code)
      col 4 = sub-activity number, e.g. '010'
      col 7 = sub-activity title, e.g. 'In-House Care'
      col 26 = FY 2025 Actuals  ($K)
      col 32 = FY 2026 Enacted  ($K)
      col 59 = FY 2027 Request  ($K)

    Also captures the TOTAL, BA 01 row for cross-check.
    """
    records = []
    fname = Path(filepath).name
    rows = _mhs_get_rows(filepath)

    for row in rows:
        cells = _mhs_row_cells(row)
        c1 = _mhs_col(cells, 1)

        # Sub-activity detail row
        if c1 == "0130D":
            sub_act_num   = _mhs_col(cells, 4)
            sub_act_title = _mhs_col(cells, 7)
            fy25  = _mhs_float(cells, 26)
            fy26  = _mhs_float(cells, 32)
            fy27  = _mhs_float(cells, 59)

            # Skip rows that lack a valid sub-activity number (e.g. header echoes)
            if not re.match(r"^\d{3}$", sub_act_num):
                continue
            # Skip zero-value rows with no FY2027 request (e.g. Private Sector Care
            # was transferred to PSCP and shows '-' for FY2027)
            if fy27 is None and fy25 is None:
                continue

            r = blank_record()
            r.update({
                "record_id"                    : make_id(fname, "0130D", sub_act_num),
                "budget_year"                  : 2027.0,
                "budget_cycle"                 : "PB",
                "submission_date"              : "2026-04",
                "service_agency_name"          : "Defense Health Agency",
                "service_agency_acronym"       : "DHA",
                "appropriation_code"           : "0130D",
                "appropriation_name"           : "Combat & Operational Medicine Program",
                "appropriation_type"           : "DHP",
                "exhibit_type"                 : "DHP-J-Book",
                "source_file"                  : fname,
                "file_format"                  : "XML",
                "budget_activity_number"       : "01",
                "budget_activity_title"        : "Operation & Maintenance",
                "budget_sub_activity_number"   : sub_act_num,
                "budget_sub_activity_title"    : sub_act_title,
                "cost_prior_year"              : _mhs_k_to_m(fy25),
                "cost_current_year"            : _mhs_k_to_m(fy26),
                "_by_slots"                    : [_mhs_k_to_m(fy27), None,
                                                  None, None, None],
                "cost_units"                   : "Millions",
            })
            records.append(r)

    # DBDP-132: 0146D, only for the pinned source (name AND manifest sha256).
    sha = (manifest or {}).get(fname, {}).get("sha256")
    if fname == MHS_PSCP_SOURCE and sha == MHS_PSCP_SHA256:
        MHS_PSCP_CONTROLS.clear()
        try:
            rec, controls = _extract_mhs_pscp_0146d(rows, fname, records)
        except PscpControlError as exc:
            print(f"  [FATAL] DBDP-132 0146D ({fname}): {exc}")
            sys.exit(1)
        records.append(rec)
        MHS_PSCP_CONTROLS.update(controls)
    elif fname == MHS_PSCP_SOURCE:
        print(f"  [WARN] DBDP-132: {fname} manifest sha256 is not the pinned "
              f"0146D source; 0146D not loaded (design c10763 scope)")

    return records


def _parse_mhs_vol2(filepath):
    """
    Extract per-service medical readiness detail rows from Vol 2 (SMR).

    Each service section has a consistent header row followed by data rows:
      Army (APPN 2020A):  col1=APPN, col5=SAG, col8=desc
                          FY2025 in col 36 (first section) or col 30 (later),
                          FY2026 in col 43, FY2027 in col 48
      Navy (APPN 2021A):  col1=APPN, col5=SAG, col6=desc
                          FY2025 col 30, FY2026 col 36, FY2027 col 43
      AF   (APPN 3400):   col1=APPN, col5=SAG, col8=desc
                          FY2025 col 30, FY2026 col 43, FY2027 col 48

    We detect the active service/column layout from section header rows and
    extract rows that match the APPN pattern for that service.
    """
    records = []
    fname = Path(filepath).name
    rows = _mhs_get_rows(filepath)

    # State tracking
    current_service = None
    current_appn    = None
    fy25_col        = None
    fy26_col        = None
    fy27_col        = None
    section_label   = None   # e.g. "Medical Operations Support"

    # Service detection from APPN codes
    SERVICE_MARKERS = {
        "Army": {
            "appn": "2020A",
            "appn_pat": re.compile(r"^2020A$"),
            "full": "Department of the Army",
            "acronym": "Army",
            "desc_col": 8,
        },
        "Navy": {
            "appn": "2021A",
            "appn_pat": re.compile(r"^2021A$"),
            "full": "Department of the Navy",
            "acronym": "Navy",
            "desc_col": 6,
        },
        "AirForce": {
            "appn": "3400",
            "appn_pat": re.compile(r"^3400$"),
            "full": "Department of the Air Force",
            "acronym": "Air Force",
            "desc_col": 8,
        },
    }

    # Known section labels
    SECTION_LABELS = {
        "Medical Operations Support",
        "Medical Research and Development",
        "Medical Facilities and Installation Support",
        "Medical Acquisition Support",
        "Medical Education and Training",
    }

    # Default (fy25_col, fy26_col, fy27_col) per service
    SERVICE_DEFAULT_COLS = {
        "Army":     (30, 43, 48),
        "Navy":     (30, 36, 43),
        "AirForce": (30, 43, 48),
    }

    def detect_header_cols(cells):
        """Scan a row for FY 202x labels and return (c25, c26, c27) or None."""
        fy_map = {}
        for i, c in enumerate(cells, 1):
            m = re.search(r"FY\s*(202[5-7])", c, re.IGNORECASE)
            if m:
                fy_map[m.group(1)] = i
        if "2025" in fy_map and "2026" in fy_map and "2027" in fy_map:
            return (fy_map["2025"], fy_map["2026"], fy_map["2027"])
        return None

    for row in rows:
        cells = _mhs_row_cells(row)
        if not cells:
            continue
        c1 = _mhs_col(cells, 1)

        # ── Track column layout from header rows ──────────────────────────────
        detected = detect_header_cols(cells)
        if detected and current_service:
            fy25_col, fy26_col, fy27_col = detected

        # ── Track section label ───────────────────────────────────────────────
        if c1.strip() in SECTION_LABELS:
            section_label = c1.strip()

        # ── Detect and extract data rows ──────────────────────────────────────

        # Pattern A: clean split — APPN in col1, SAG in col5, desc in col6/8
        matched = False
        for svc_key, svc in SERVICE_MARKERS.items():
            if not svc["appn_pat"].match(c1):
                continue

            # Switch service context if needed
            if current_service != svc_key:
                current_service = svc_key
                current_appn    = svc["appn"]
                fy25_col, fy26_col, fy27_col = SERVICE_DEFAULT_COLS[svc_key]

            # Extract description (try both common desc columns)
            desc_col = svc["desc_col"]
            desc = _mhs_col(cells, desc_col)
            if not desc:
                alt = 6 if desc_col == 8 else 8
                desc = _mhs_col(cells, alt)
            if not desc:
                break

            # Normalize SAG: "SAG 124" -> "124", "BSIT" -> "BSIT"
            sag_raw = _mhs_col(cells, 5)
            sag = re.sub(r"^SAG\s*", "", sag_raw).strip()

            fy25 = _mhs_float(cells, fy25_col) if fy25_col else None
            fy26 = _mhs_float(cells, fy26_col) if fy26_col else None
            fy27 = _mhs_float(cells, fy27_col) if fy27_col else None

            if fy25 is None and fy26 is None and fy27 is None:
                break

            r = blank_record()
            r.update({
                "record_id"                  : make_id(fname, current_appn, sag, desc, section_label or ""),  # DBDP-62: add budget_sub_activity_title for row-grain uniqueness
                "budget_year"                : 2027.0,
                "budget_cycle"               : "PB",
                "submission_date"            : "2026-04",
                "service_agency_name"        : svc["full"],
                "service_agency_acronym"     : svc["acronym"],
                "appropriation_code"         : current_appn,
                "appropriation_name"         : "Defense Health Program — "
                                               + svc["acronym"] + " Medical Readiness",
                "appropriation_type"         : "DHP",
                "exhibit_type"               : "DHP-SMR",
                "source_file"                : fname,
                "file_format"                : "XML",
                "budget_activity_number"     : sag,
                "budget_sub_activity_title"  : section_label or "",
                "line_item_title"            : desc,
                "cost_prior_year"            : _mhs_k_to_m(fy25),
                "cost_current_year"          : _mhs_k_to_m(fy26),
                "_by_slots"                  : [_mhs_k_to_m(fy27), None,
                                                None, None, None],
                "cost_units"                 : "Millions",
            })
            records.append(r)
            matched = True
            break  # matched — move to next row

        if matched:
            continue

        # Pattern B: merged-cell Navy rows — "2021A SAG description" all in col1
        # e.g. "2021A BSM1 Sustainment, Restoration, and Modernization"
        # Funding columns: col30=FY2025, col36=FY2026, col43=FY2027
        merged = re.match(r"^(2021A)\s+([A-Z0-9]{2,6}[A-Z0-9])\s+(.+)$", c1)
        if merged:
            m_appn = merged.group(1)
            m_sag  = merged.group(2)
            m_desc = merged.group(3).strip()
            # Use Navy column defaults
            fy25 = _mhs_float(cells, 30)
            fy26 = _mhs_float(cells, 36)
            fy27 = _mhs_float(cells, 43)
            if not (fy25 is None and fy26 is None and fy27 is None):
                if current_service != "Navy":
                    current_service = "Navy"
                    current_appn    = "2021A"
                svc_info = SERVICE_MARKERS["Navy"]
                r = blank_record()
                r.update({
                    "record_id"                  : make_id(fname, m_appn, m_sag, m_desc, section_label or ""),  # DBDP-62: add budget_sub_activity_title for row-grain uniqueness
                    "budget_year"                : 2027.0,
                    "budget_cycle"               : "PB",
                    "submission_date"            : "2026-04",
                    "service_agency_name"        : svc_info["full"],
                    "service_agency_acronym"     : svc_info["acronym"],
                    "appropriation_code"         : m_appn,
                    "appropriation_name"         : "Defense Health Program — Navy Medical Readiness",
                    "appropriation_type"         : "DHP",
                    "exhibit_type"               : "DHP-SMR",
                    "source_file"                : fname,
                    "file_format"                : "XML",
                    "budget_activity_number"     : m_sag,
                    "budget_sub_activity_title"  : section_label or "",
                    "line_item_title"            : m_desc,
                    "cost_prior_year"            : _mhs_k_to_m(fy25),
                    "cost_current_year"          : _mhs_k_to_m(fy26),
                    "_by_slots"                  : [_mhs_k_to_m(fy27), None,
                                                None, None, None],
                    "cost_units"                 : "Millions",
                })
                records.append(r)

    return records


def parse_mhs_xml(filepath, manifest=None):
    """
    Dispatch to the correct MHS J-Book parser based on filename.
    Returns a list of budget records.
    """
    fname = Path(filepath).name
    try:
        if "Vol1" in fname or "COMP_PSCP" in fname:
            recs = _parse_mhs_vol1(filepath, manifest)
        elif "Vol2" in fname or "SMR" in fname:
            recs = _parse_mhs_vol2(filepath)
        else:
            recs = []
            print(f"    [WARN] Unrecognised MHS file: {fname}")
    except ET.ParseError as e:
        print(f"    [WARN] XML parse error in {fname}: {e}")
        recs = []
    return recs


# =============================================================================
# File walker
# =============================================================================

MHS_FOLDER   = "09_Military_Health_System"
XML_FOLDERS  = ["02_Procurement", "03_RDT_and_E"]
JSON_FOLDERS = [
    "01_Operation_and_Maintenance",
    "06_Defense_Working_Capital_Fund",
    "09_Defense_Health_Program",
]

SKIP_FILES = {
    "PB_2027_PDW_VOL_1.xml",
    "PB_2027_RDTE_VOL_5.xml",
}


# DBDP-103: FY26 corpus lives in a year-scoped tree registered by DBDP-101.
YEAR_ROOTS = ["", "FY2026"]   # "" = the FY27 tree at the repo root


def source_file_order_key(path, root):
    """Use case-sensitive path components, matching the existing Linux order."""
    return path.relative_to(root).parts


def collect_files(manifest):
    """Discover source files, ROUTED BY THE MANIFEST (DBDP-103 c10469 §3).

    Discovery is manifest-driven rather than name-list-driven: each on-disk
    file resolves to its registry entry and is routed by `ingest_status` —
    `parsed` files go to their family's parse list, `control-only` files to
    the control-total list, and `overlap-skipped` / `unsupported-taggedpdf`
    files are registered-but-never-parsed. This is what makes "only parsed
    files emit records" a declared property rather than a name-list accident
    (the FY27 basename skip could not catch the `FY2026_`-prefixed twins).

    Returns (xml_files, mhs_files, json_files, control_files).
    """
    xml_files, mhs_files, json_files, control_files = [], [], [], []
    unregistered = []

    for root in YEAR_ROOTS:
        base = DATA_DIR / root if root else DATA_DIR
        for folder in XML_FOLDERS + [MHS_FOLDER] + JSON_FOLDERS:
            folder_path = base / folder
            if not folder_path.exists():
                continue
            for f in sorted(list(folder_path.rglob("*.xml"))
                            + list(folder_path.rglob("*.json")),
                            key=lambda path: source_file_order_key(path, DATA_DIR)):
                entry = file_entry(manifest, f)   # DBDP-154: by path
                if entry is None:
                    unregistered.append(str(f.relative_to(DATA_DIR)))
                    continue
                status = entry["ingest_status"]
                if status == "control-only":
                    control_files.append(f)
                elif status == RECORD_EMITTING_STATUS:
                    if folder == MHS_FOLDER:
                        mhs_files.append(f)
                    elif f.suffix.lower() == ".xml":
                        xml_files.append(f)
                    else:
                        json_files.append(f)
                # overlap-skipped / unsupported-taggedpdf: registered, never parsed

    if unregistered:
        print(f"  [FATAL] {len(unregistered)} on-disk source file(s) not "
              f"registered in {MANIFEST_FILE.name} — every file in a source "
              f"tree must carry a registry entry (DBDP-103): "
              f"{unregistered[:5]}{' ...' if len(unregistered) > 5 else ''}")
        sys.exit(1)

    return xml_files, mhs_files, json_files, control_files


# =============================================================================
# Main
# =============================================================================

def main():
    print()
    print("=" * 65)
    print("  ODBA — FY2027 Budget ETL  (Defense-Wide Agencies, PB2027)")
    print("=" * 65)
    print(f"  Data directory : {DATA_DIR}")
    print(f"  Output file    : {OUTPUT_FILE}")
    print()

    OUTPUT_DIR.mkdir(exist_ok=True)

    # Manifest loaded once, up front — reused for discovery routing, the
    # pre-parse integrity gate, control-total reads, and the registry join
    # (DBDP-73 c10479, DBDP-103 c10469).
    manifest = load_source_manifest()

    xml_files, mhs_files, json_files, control_files = collect_files(manifest)
    print(f"  Found {len(xml_files)} XML files  |  {len(mhs_files)} MHS files  "
          f"|  {len(json_files)} JSON files  |  {len(control_files)} control-only")
    print()

    all_records = []
    errors      = []
    lineage_fails = []   # DBDP-154: records must carry the registered name

    # ── Parse XML files (P-1, R-1) ───────────────────────────────────────────
    print("── Parsing XML files ─────────────────────────────────────────")
    for fp in xml_files:
        parts = fp.relative_to(DATA_DIR).parts
        parent = parts[1] if parts[0] in ("FY2026",) else parts[0]
        if parent == "02_Procurement":
            parser = parse_procurement_xml
            label  = "P-1 Procurement"
        elif parent == "03_RDT_and_E":
            parser = parse_rdte_xml
            label  = "R-1 RDT&E     "
        else:
            print(f"  [SKIP] Unknown XML folder: {fp.relative_to(DATA_DIR)}")
            continue

        entry = verify_file_integrity(fp, manifest)
        note_consuming_read(fp, "parse")
        # DBDP-103: manifest-declared per-file agency allowlist (volume books)
        allowlist = entry.get("agency_allowlist")
        try:
            recs = parser(fp, allowlist=allowlist)
            lineage_fails += check_record_lineage(recs, entry, fp)
            all_records.extend(recs)
            tag = f" [allowlist:{','.join(allowlist)}]" if allowlist else ""
            print(f"  [{label}]  {fp.name:<60}  {len(recs):>4} records{tag}")
        except Exception as e:
            errors.append((str(fp), str(e)))
            print(f"  [ERROR] {fp.name}: {e}")

    # ── Parse MHS J-Book XML files ────────────────────────────────────────────
    print()
    print("── Parsing MHS J-Book XML files ──────────────────────────────")
    for fp in mhs_files:
        entry = verify_file_integrity(fp, manifest)
        try:
            recs = parse_mhs_xml(fp, manifest)
            lineage_fails += check_record_lineage(recs, entry, fp)
            all_records.extend(recs)
            vol = "Vol1" if "Vol1" in fp.name else "Vol2"
            print(f"  [MHS-{vol}]  {fp.name:<60}  {len(recs):>4} records")
        except Exception as e:
            errors.append((str(fp), str(e)))
            print(f"  [ERROR] {fp.name}: {e}")

    # ── Parse JSON files ──────────────────────────────────────────────────────
    print()
    print("── Parsing JSON files (OP-5 / line-item extraction) ─────────")
    for fp in json_files:
        # Aggregate skipping is now a manifest property (`overlap-skipped` /
        # `control-only`), applied in collect_files() — the FY27 basename set
        # could not catch the FY2026_-prefixed twins (c10469 §2).
        entry = verify_file_integrity(fp, manifest)
        note_consuming_read(fp, "parse")
        try:
            # DBDP-173: records carry the registered lineage name
            recs = parse_json_exhibit(fp, source_file=entry["source_file"])
            lineage_fails += check_record_lineage(recs, entry, fp)
            all_records.extend(recs)
            mode = "grid" if any(
                r.get("line_item_title") and r.get("cost_fy2027") is not None
                for r in recs
            ) else "meta"
            print(f"  [JSON-{mode}]  {fp.name:<58}  {len(recs):>4} record(s)")
        except Exception as e:
            errors.append((str(fp), str(e)))
            print(f"  [ERROR] {fp.name}: {e}")

    # DBDP-154: a record named after anything but its file's registered
    # source_file would join to another entry. Hard stop, before any join.
    if lineage_fails:
        for m_ in lineage_fails:
            print(f"  [FATAL] record lineage: {m_} (DBDP-154)")
        sys.exit(1)

    # ── Control-only reads (DBDP-103 c10501 / TC-B1-CO-01) ───────────────────
    # These files are opened for declared control totals ONLY — never record
    # sources. Each is verified through the same pre-parse integrity gate
    # BEFORE its control value is consumed (the c10487 invariant carried to
    # the SHA where control-only reads actually exist).
    print()
    print("── Control-only reads (integrity-gated, never record sources) ")
    control_totals = read_control_totals(control_files, manifest)
    for fname, grids in sorted(control_totals.items()):
        headline = {k: v for k, v in grids.items()
                    if k in ("DWSumbyAgenGrid", "Op5Part1", "OP53a")}
        print(f"  [CONTROL]  {fname:<58}  {headline if headline else '(read)'}")


    # ── Build DataFrame ───────────────────────────────────────────────────────
    print()
    print("Building dataset...")

    if not all_records:
        print("  [ERROR] No records parsed.")
        sys.exit(1)

    # ── Submission-anchored year mapping (DBDP-103 c10529 §1) ────────────────
    # Runs before the frame is built: every raw BY slot is placed into the
    # absolute column anchored by its row's manifest budget_year. DBDP-118
    # adds the backward legs, gated by the committed calibration ledger.
    anchor_calibration = load_anchor_calibration()
    map_year_slots(all_records, manifest, anchor_calibration)
    if ANCHOR_EVENTS:
        print()
        print("  DBDP-118 backward anchoring (c10576 §2; gate c10576 §5):")
        for kind in sorted(ANCHOR_EVENTS):
            label = {
                "anchored_py":      "py -> cost_fy(Y-2)  anchored",
                "anchored_cy":      "cy -> cost_fy(Y-1)  anchored",
                "below_floor_py":   f"py  below FY{FY_COVERAGE_FLOOR} floor  (declared no-op, relative retained)",
                "below_floor_cy":   f"cy  below FY{FY_COVERAGE_FLOOR} floor  (declared no-op, relative retained)",
                "uncalibrated_py":  "py  withheld — no verified calibration entry",
                "uncalibrated_cy":  "cy  withheld — no verified calibration entry",
            }.get(kind, kind)
            print(f"    {label:<66} {ANCHOR_EVENTS[kind]:>5,}")

    # DHPPB11 — a control-only GRID inside a `parsed` file (AC-3). Distinct
    # file-opening path, so it verifies through the gate itself before reading.
    dhp_fails = []
    for fp in json_files:
        if fp.name not in DHP_CONTROL_GRID:
            continue
        same_file = [r for r in all_records if r.get("source_file") == fp.name]
        res = read_dhp_control_matrix(fp, manifest)
        dhp_fails += check_dhp_control(fp, manifest, same_file)
        print(f"  [CONTROL]  {fp.name:<58}  DHPPB11 FY26 column "
              f"{res['column_total_k']:,.0f}K · O&M subtotal "
              f"{res['om_subtotal_k']:,.0f}K")
    if dhp_fails:
        for m_ in dhp_fails:
            print(f"  [FATAL] DHP control cross-check: {m_}")
        sys.exit(1)

    # ── Discriminator collision hard-fail (DBDP-106 c10434 §4) ────────────────
    collisions = check_discriminator_collisions(all_records)
    if collisions:
        print(f"  [FATAL] {len(collisions)} natural-key collision group(s) — "
              f"no silent collapse, no positional tiebreaker (DBDP-106):")
        for m in collisions:
            print(f"          {m}")
        sys.exit(1)

    # Collect codes before the canonical 39-column projection drops private
    # parser fields. Fail before writing if the mapped source is incomplete.
    op32_rows = sorted(
        (r["record_id"], r.get("_op32_line_code", ""))
        for r in all_records if r["source_file"] == OP32_SOURCE
    )
    if any(not code for _, code in op32_rows) or len(dict(op32_rows)) != len(op32_rows):
        sys.exit("DBDP-141: blank or duplicate OP-32A companion code record")

    df = pd.DataFrame(all_records, columns=COLUMNS)

    float_cols = [
        "budget_year",
        "cost_all_prior_years", "cost_prior_year", "cost_current_year",
        "cost_fy2025",   # DBDP-118: additive; written by the backward legs
        "cost_fy2026",   # DBDP-102: additive; B1-2 forward + DBDP-118 cy leg
        "cost_fy2027", "cost_fy2028", "cost_fy2029", "cost_fy2030", "cost_fy2031",
    ]
    for col in float_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # ── Manifest join (DBDP-94 c10315: DBDP-87 + DBDP-48 in one join) ─────────
    # data_vintage and data_lifecycle_stage are properties of the SOURCE,
    # recorded in the manifest at registration time. Hard-fail on any parsed
    # file with no manifest entry — a missing entry must be a loud stop, never
    # a silent mislabel. Reuses the manifest loaded at the top of main()
    # (DBDP-73) — one read, one consistent view for the whole run.
    parsed_files = set(df["source_file"].unique())
    missing = sorted(f for f in parsed_files if source_entry(manifest, f) is None)
    if missing:
        print(f"  [FATAL] {len(missing)} parsed source file(s) missing from "
              f"{MANIFEST_FILE.name}: {missing[:5]}{' ...' if len(missing) > 5 else ''}")
        sys.exit(1)
    df["data_vintage"]         = df["source_file"].map(
        lambda f: source_entry(manifest, f)["acquisition_date"])
    df["data_lifecycle_stage"] = df["source_file"].map(
        lambda f: source_entry(manifest, f)["lifecycle_stage"])

    # ── budget_year is manifest-derived, authoritatively (DBDP-103) ──────────
    # AR c10430 binding note (b), discharged here: FY26 file headers are
    # proven unreliable (recycled BY=2024/2025 templates, c10373), so the
    # registry — not the file — decides a row's year. This overwrite is
    # unconditional: whatever a parser read from a header never survives.
    df["budget_year"] = df["source_file"].map(
        lambda f: float(source_entry(manifest, f)["budget_year"]))

    # (Year placement already done by map_year_slots() before the frame was
    # built — c10529 §1 supersedes c10469 §4's request-year-only wording.)

    # ── ingest_status enforcement (c10469 §3) ────────────────────────────────
    # Only `parsed` files may emit records — declared, then asserted.
    emitted = set(df["source_file"].unique())
    illegal = sorted(f for f in emitted
                     if source_entry(manifest, f)["ingest_status"]
                     != RECORD_EMITTING_STATUS)
    if illegal:
        print(f"  [FATAL] {len(illegal)} file(s) emitted records despite a "
              f"non-'parsed' ingest_status (DBDP-103): "
              f"{[(f, source_entry(manifest, f)['ingest_status']) for f in illegal[:5]]}")
        sys.exit(1)

    # funding_type / funding_type_signal stay genuinely NULL until the B5
    # classifier lands (c10315 §1.1–1.2) — excluded from the ""-fill below.
    NULLABLE_UNTIL_CLASSIFIED = {"funding_type", "funding_type_signal"}
    str_cols = [c for c in COLUMNS
                if c not in float_cols and c not in NULLABLE_UNTIL_CLASSIFIED]
    df[str_cols] = df[str_cols].fillna("")

    # ── DBDP-143: OP-5 budget activity and SAG from the O-1 ──────────────────
    # Hard stop on an ambiguous, orphan or cross-vintage rule, or on a value
    # the fill would drop (c10924 s6.1-6.3). Amounts are a check, never copied.
    df_pre_op5_o1 = df
    try:
        df, op5_companion, op5_summary = op5_o1.enrich(df)
    except op5_o1.CrosswalkError as exc:
        print(f"  [FATAL] DBDP-143 O-1 crosswalk: {exc}")
        sys.exit(1)

    # ── Summary ───────────────────────────────────────────────────────────────
    print(f"  Total records  : {len(df):,}")
    print()
    print("  Records by appropriation_type:")
    for approp, count in df["appropriation_type"].value_counts().items():
        print(f"    {approp:<25} {count:>6,}")
    print()
    print("  Records by exhibit_type:")
    for exhibit, count in df["exhibit_type"].value_counts().items():
        print(f"    {exhibit:<25} {count:>6,}")
    print()
    print("  Records by data_lifecycle_stage:")
    for stage, count in df["data_lifecycle_stage"].value_counts().items():
        print(f"    {stage:<25} {count:>6,}")

    # -- Write Parquet --------------------------------------------------------
    print()
    print("Writing Parquet...")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    df.to_parquet(OUTPUT_FILE, index=False)

    size_mb = OUTPUT_FILE.stat().st_size / 1_048_576
    print(f"  Saved  ->  {OUTPUT_FILE}")
    print(f"  Size   :  {size_mb:.2f} MB")
    print(f"  Rows   :  {len(df):,}")
    print(f"  Cols   :  {len(df.columns)}")

    # -- Post-run validation --------------------------------------------------
    fails = []

    print()
    print("-- Post-run validation -------------------------------------------")

    # (a0) composite (record_id, data_vintage) uniqueness  # DBDP-94 c10315 §3
    # REPLACES the DBDP-62 standalone record_id assertion (AR c10284 binding
    # note / c10326 note 2): within one vintage the composite is equivalent,
    # and it does not false-fail on a legitimate future restatement.
    n_dupes = df.duplicated(subset=["record_id", "data_vintage"]).sum()
    if n_dupes == 0:
        print(f"  [PASS] (record_id,vintage) : composite unique ({len(df):,} of {len(df):,})")
    else:
        print(f"  [FAIL] (record_id,vintage) : {n_dupes:,} duplicate composite key(s)")
        fails.append("composite_uniqueness")

    # (a1) record_id format: 20-hex (80-bit) per DBDP-72 via c10315 §1.4
    bad_id = (~df["record_id"].str.fullmatch(r"[0-9a-f]{20}")).sum()
    if bad_id == 0:
        print(f"  [PASS] record_id format    : all match ^[0-9a-f]{{20}}$")
    else:
        print(f"  [FAIL] record_id format    : {bad_id:,} record(s) not 20-hex")
        fails.append("record_id_format")

    # (a) exhibit_type: only expected values
    bad_et = set(df["exhibit_type"].unique()) - VALID_EXHIBIT_TYPES
    if not bad_et:
        print(f"  [PASS] exhibit_type        : all values within expected set")
    else:
        print(f"  [FAIL] exhibit_type        : unexpected values: {sorted(bad_et)}")
        fails.append("exhibit_type")

    # (b) data_lifecycle_stage: non-null, in the six-value enum (c10321), and
    #     equal to the manifest-derived value for its source_file (c10315 §5d)
    manifest_chk = load_source_manifest()
    null_ls = (df["data_lifecycle_stage"].isna() | (df["data_lifecycle_stage"] == "")).sum()
    bad_enum = set(df["data_lifecycle_stage"].unique()) - LIFECYCLE_STAGES - {""}
    ls_mismatch = (df["data_lifecycle_stage"]
                   != df["source_file"].map(lambda f: (source_entry(manifest_chk, f) or {}).get("lifecycle_stage"))).sum()
    if null_ls == 0 and not bad_enum and ls_mismatch == 0:
        print(f"  [PASS] data_lifecycle_stage: 100% populated, in 6-value enum, "
              f"== manifest ({len(df):,} records)")
    else:
        print(f"  [FAIL] data_lifecycle_stage: {null_ls:,} null/empty; "
              f"bad enum values {sorted(bad_enum)}; {ls_mismatch:,} manifest mismatch(es)")
        fails.append("data_lifecycle_stage")

    # (b2) data_vintage: non-null, ISO date, sane range, 1:1 manifest join
    #      (c10315 §5c; DBDP-87 c10275 verification path)
    from datetime import date as _date
    def _valid_vintage(v):
        if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return False
        try:
            d = _date.fromisoformat(v)
        except ValueError:
            return False
        return _date(2025, 1, 1) <= d <= _date.today()
    bad_dv = (~df["data_vintage"].map(_valid_vintage)).sum()
    pair_mismatch = 0
    for sf, dv in df[["source_file", "data_vintage"]].drop_duplicates().itertuples(index=False):
        if (source_entry(manifest_chk, sf) or {}).get("acquisition_date") != dv:
            pair_mismatch += 1
    if bad_dv == 0 and pair_mismatch == 0:
        print(f"  [PASS] data_vintage        : 100% valid ISO dates in range, "
              f"1:1 manifest join ({df['data_vintage'].nunique()} distinct)")
    else:
        print(f"  [FAIL] data_vintage        : {bad_dv:,} invalid value(s); "
              f"{pair_mismatch:,} (source_file, vintage) pair(s) not in manifest")
        fails.append("data_vintage")

    # (c2) cost-column coverage assertion (DBDP-102; c10365 §2; AR c10430)
    #      — closure + declared-absent 100%-null + covered positive leg,
    #      via the single callable check_cost_coverage() (same dataframe
    #      the tests exercise; Codex c10382 executable-path rule).
    coverage = load_cost_coverage()
    cov_failures = check_cost_coverage(df, coverage)
    if not cov_failures:
        yrs = sorted({int(y) for y in df["budget_year"].dropna().unique()})
        print(f"  [PASS] cost coverage       : closure + absent-null + positive "
              f"leg for year(s) {yrs} (declared in {COVERAGE_FILE.name})")
    else:
        for f_ in cov_failures:
            print(f"  [FAIL] cost coverage       : {f_}")
        fails.append("cost_coverage")

    # (e) TC-FT-01…09 funding_type suite (DBDP-85 c10287 §3, A5 gate-label
    #     matrix c10299). 01/02/03 ACTIVE at landing; 04–09 are RESIDENT
    #     GUARDS — vacuous while every signal is NULL, live the moment the
    #     B5 classifier writes its first non-null value. Their vacuous
    #     success is NOT classifier validation (A5 Tester instruction).
    ft, sig = df["funding_type"], df["funding_type_signal"]

    # TC-FT-01 (ACTIVE): domain
    bad_ft = set(ft.dropna().unique()) - FUNDING_TYPES
    if not bad_ft:
        print(f"  [PASS] TC-FT-01 domain     : non-null funding_type ⊆ {sorted(FUNDING_TYPES)}")
    else:
        print(f"  [FAIL] TC-FT-01 domain     : unexpected values {sorted(bad_ft)}")
        fails.append("TC-FT-01")

    # TC-FT-02 (ACTIVE until B5 lands) — re-bound per DBDP-102 AC-3
    # (c10387): ALL rows unclassified, superseding the c10299 "== 635"
    # literal (row count stops being 635 at B1-2; executable-receipts
    # discipline per TC-ER-06 / DBDP-66 c10327).
    n_null_ft = ft.isna().sum()
    if n_null_ft == len(df):
        print(f"  [PASS] TC-FT-02 all-NULL   : all {len(df):,} rows unclassified "
              f"(re-bound: == len(df), not a literal)")
    else:
        print(f"  [FAIL] TC-FT-02 all-NULL   : {n_null_ft:,} NULL of {len(df):,} rows "
              f"(expected all rows NULL until B5 lands)")
        fails.append("TC-FT-02")

    # TC-FT-03 (ACTIVE): null-pairing invariant
    unpaired = (ft.isna() != sig.isna()).sum()
    if unpaired == 0:
        print(f"  [PASS] TC-FT-03 null-pair  : funding_type NULL ⟺ signal NULL")
    else:
        print(f"  [FAIL] TC-FT-03 null-pair  : {unpaired:,} row(s) with exactly one null")
        fails.append("TC-FT-03")

    # TC-FT-04…09 (RESIDENT GUARDS — vacuous at landing per A5)
    nn = df[sig.notna()]
    ft_guard_fails = []
    for _, row in nn.iterrows():
        raw = row["funding_type_signal"]
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError):
            ft_guard_fails.append("TC-FT-04 (signal not valid JSON)")
            continue
        keys = list(obj.keys())
        if not (obj.get("method") in SIGNAL_METHODS
                and obj.get("confidence") in SIGNAL_CONFIDENCES
                and "evidence" in obj):
            ft_guard_fails.append("TC-FT-04 (method/confidence/evidence)")
        if keys not in (["method", "evidence", "confidence"],
                        ["method", "evidence", "confidence", "corroboration"]) \
           or json.dumps(obj, separators=(",", ":"), ensure_ascii=False) != raw:
            ft_guard_fails.append("TC-FT-05 (key order / compactness)")
        if obj.get("confidence") != SIGNAL_CONFIDENCE_MAP.get(obj.get("method")):
            ft_guard_fails.append("TC-FT-06 (fixed confidence map)")
        method = obj.get("method")
        if method == "account_marker":
            # Gated: no account_marker classification may ship until the
            # marker table exists + is validated (c10287 §2, c10299 A6).
            ft_guard_fails.append("TC-FT-07 (account_marker before marker table)")
        elif SIGNAL_METHOD_VALUE_MAP.get(method) != row["funding_type"]:
            ft_guard_fails.append("TC-FT-07 (method→value)")
        evidence = str(obj.get("evidence", ""))
        if any(stage in evidence for stage in LIFECYCLE_STAGES) \
           or any(c in evidence for c in COLUMNS if c.startswith("cost_")):
            ft_guard_fails.append("TC-FT-08 (evidence references lifecycle/cost)")
        corr = obj.get("corroboration")
        if corr is not None:
            if (not isinstance(corr, list) or corr != sorted(corr)
                    or not set(corr) <= SIGNAL_METHODS or method in corr):
                ft_guard_fails.append("TC-FT-09 (corroboration format)")
    if not ft_guard_fails:
        state = ("vacuous — 0 non-null signals; NOT classifier validation"
                 if nn.empty else f"{len(nn):,} non-null signal(s) checked")
        print(f"  [PASS] TC-FT-04..09 guards : resident ({state})")
    else:
        print(f"  [FAIL] TC-FT-04..09 guards : {len(ft_guard_fails)} violation(s): "
              f"{sorted(set(ft_guard_fails))}")
        fails.append("TC-FT-04..09")

    # (c) source_file: non-null / non-empty on 100% of records
    null_sf = (df["source_file"].isna() | (df["source_file"] == "")).sum()
    if null_sf == 0:
        print(f"  [PASS] source_file         : 100% populated ({len(df):,} records)")
    else:
        print(f"  [FAIL] source_file         : {null_sf:,} null/empty records")
        fails.append("source_file")

    # (c3) DBDP-143 OP-5 from the O-1 (c10924 s6 as revised by c10942):
    #      one status per OP-5 record, matched values equal the O-1 text,
    #      others blank, raw label preserved, nothing else changed.
    op5_fails = op5_o1.check(df_pre_op5_o1, df, op5_companion)
    if not op5_fails:
        counts = ", ".join(f"{by} {st}={n:,}"
                           for (by, st), n in op5_summary["counts"].items())
        print(f"  [PASS] DBDP-143 OP-5/O-1   : {counts}; "
              f"{op5_summary['groups_matched']} of {op5_summary['groups']} "
              f"group(s) verified")
        # Informational (c10924 s6.8; c10942 s3), never silent.
        for (by, acct, line), files in op5_summary["shared_o1_lines"].items():
            print(f"         [INFO] {by} O-1 {acct} line {line} reached by "
                  f"{len(files)} files: {', '.join(files)}")
        for key, printed, sidecar in op5_summary["title_differences"]:
            print(f"         [INFO] {key} printed title {printed!r} differs "
                  f"from sidecar {sidecar!r}")
    else:
        for f_ in op5_fails:
            print(f"  [FAIL] DBDP-143 OP-5/O-1   : {f_}")
        fails.append("DBDP-143_op5_o1")

    # (c3b) DBDP-153 (Peter c11149; Dot c11145): file-level records stay out
    #       of OP-5 line views. No OP-5 record is a file-level metadata record,
    #       and every O&M file-level record is typed as the exhibit its source
    #       names and carries no amount.
    fl_fails = check_om_file_level(df, op5_companion)
    if not fl_fails:
        n_fl = int(df["exhibit_type"].isin(OM_FILE_LEVEL_EXHIBITS).sum())
        print(f"  [PASS] DBDP-153 file-level : {n_fl:,} O&M file-level record(s) "
              f"typed by source exhibit; 0 in OP-5")
    else:
        for f_ in fl_fails:
            print(f"  [FAIL] DBDP-153 file-level : {f_}")
        fails.append("DBDP-153_file_level")

    # (d) DBDP-132 0146D Private Sector Care (c10763; c10774) — only when
    #     the pinned Vol 1 source was parsed. Callable shared with the tests.
    if (MHS_PSCP_SOURCE in set(df["source_file"])
            and (source_entry(manifest_chk, MHS_PSCP_SOURCE) or {}).get("sha256") == MHS_PSCP_SHA256):
        pscp_fails = check_mhs_pscp(df, MHS_PSCP_CONTROLS)
        if not pscp_fails:
            print(f"  [PASS] DBDP-132 0146D      : 1 record, FY2027 "
                  f"{MHS_PSCP_PINS['pscp_fy27_request_k']:,}K = TOTAL BA 01 = "
                  f"OP-5 Part A/B; 0130D unchanged; 020 -> O-1 010")
        else:
            for f_ in pscp_fails:
                print(f"  [FAIL] DBDP-132 0146D      : {f_}")
            fails.append("DBDP-132_0146D")

    print()
    if fails:
        print(f"  VALIDATION FAILED -- {len(fails)} check(s): {', '.join(fails)}")
        sys.exit(1)   # assertion failure is a hard stop (CLAUDE.md; c10315)
    else:
        print(f"  All validation checks passed.")

    # -- DBDP-114 consumption layer -------------------------------------------
    # STRICTLY downstream of the assertion block: it only ever runs on data
    # that passed (c10575; AR c10618(a)). REGENERATE-DOWNSTREAM now covers
    # three surfaces — parquet, workbook, and this export set.
    print()
    print("-- DBDP-114 consumption layer -------------------------------------")
    summary = build_consumption_set(
        df, manifest_chk, coverage,
        op5_status=op5_o1.statuses_from_rows(op5_companion),
        require_duplicate_groups=True)
    op5_o1.write_companion(OUTPUT_DIR / op5_o1.FILENAME, op5_companion)
    print(f"  {op5_o1.FILENAME:<24} : {len(op5_companion):,} rows")
    op32_path = OUTPUT_DIR / OP32_FILENAME
    with op32_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(OP32_FIELDS)
        writer.writerows(op32_rows)
    print(f"  {OP32_FILENAME:<24} : {len(op32_rows):,} rows")
    print(f"  fact_budget_long        : {summary['fact_rows']:,} rows "
          f"(grain: record_id, data_vintage, funding_fy)")
    for basis, n in summary["basis_counts"].items():
        print(f"    amount_basis={basis:<16} {n:>6,}")
    print(f"  dim_agency              : {summary['dim_agency']:,} rows")
    print(f"  dim_budget_cycle        : {summary['dim_budget_cycle']:,} rows")
    print(f"  dim_program_hierarchy   : {summary['dim_program_hierarchy']:,} rows")
    # The unmapped lists are printed EVERY run — never silent (c10575; V3;
    # DBDP-121 c10756 s3.2 tier 6).
    res = ", ".join(f"{t}={n:,}" for t, n in summary["resolution_counts"].items())
    print(f"  agency_resolution       : {res}")
    unmapped = summary["unmapped_acronyms"]
    if unmapped:
        print(f"  [NOTICE] {len(unmapped)} agency_code(s) in "
              f"{UNASSIGNED_BUCKET!r} (portfolio curation pending, "
              f"{DIM_AGENCY_MAP.name}):")
        for i in range(0, len(unmapped), 10):
            print(f"           {', '.join(unmapped[i:i + 10])}")
    else:
        print(f"  all agency_codes mapped : 0 in {UNASSIGNED_BUCKET!r}")
    if summary["default_files"]:
        print(f"  [NOTICE] rows no rule identifies (agency_code UNASSIGNED), "
              f"by source file:")
        for fname in summary["default_files"]:
            print(f"           {fname}")
    if summary["unused_agency_codes"]:
        print(f"  [WARN] map codes no row uses: "
              f"{', '.join(summary['unused_agency_codes'])}")
    print(f"  Saved  ->  {CONSUMPTION_DIR}")

    print()
    print("=" * 65)
    print("  ETL complete.")
    print("=" * 65)
    print()


if __name__ == "__main__":
    # Preserve the caller's encoding, but never let a progress glyph or a
    # filename outside that encoding crash a redirected Windows run.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")
    main()
