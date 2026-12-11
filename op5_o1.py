"""DBDP-143: fill OP-5 budget activity and SAG from the same-submission O-1.

Implements DBDP-143 design c10924 as revised by c10942 (Dot APPROVE c10947;
Peter decision c10949: companion table keyed by record_id, "Unspecified" in
the consumption layer only, Phase 2).

Each OP-5 line record resolves to one O-1 line through the committed,
reviewed crosswalk data/o1/op5_o1_crosswalk.csv on the four-part key
(submission, account, BA, line). The SAG code is copied from the O-1 after
the match and is never used to find it. Amounts are a check only: no O-1
dollar is copied anywhere.

The four OP-5 budget-structure columns of the wide fact carry O-1 values for
a verified match and stay blank otherwise. Today's budget_activity_title
label moves byte for byte to source_output_label in the companion table, so
nothing from the source is dropped.
"""
import csv
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CROSSWALK = ROOT / "data" / "o1" / "op5_o1_crosswalk.csv"
O1_DIRS = {
    2026: ROOT / "data" / "o1" / "pb2026_candidate",
    2027: ROOT / "data" / "o1" / "pb2027_candidate",
}
FILENAME = "op5_o1_activity.csv"
FIELDS = (
    "record_id", "budget_year", "source_file",
    "o1_match_status", "o1_match_reason", "source_output_label",
    "o1_submission_fy", "o1_account", "o1_line", "o1_source_locator",
    "o1_title_sidecar", "o1_amount_evidence",
)
CROSSWALK_FIELDS = (
    "budget_year", "source_file", "record_id", "o1_submission_fy",
    "o1_account", "o1_activity", "o1_line", "rule_note",
)
EXHIBIT = "OP-5"
STRUCTURE_COLUMNS = (
    "budget_activity_number", "budget_activity_title",
    "budget_sub_activity_number", "budget_sub_activity_title",
)
MATCHED, UNSPECIFIED, NOT_APPLICABLE = "matched", "unspecified", "not_applicable"
STATUSES = (MATCHED, UNSPECIFIED, NOT_APPLICABLE)
REASONS = {
    MATCHED: ("row_rule", "file_rule"),
    UNSPECIFIED: ("no_rule", "amount_tie_failed", "no_amount_to_verify"),
    NOT_APPLICABLE: ("metadata_record",),
}
# Display sentinel for the consumption layer only (Peter c10949 decision B).
UNSPECIFIED_LABEL = "Unspecified"
UNSPECIFIED_MEANING = ("the O-1 line could not be verified; never an "
                       "inferred label")

# c10942 s2: one O-1 column per OP-5 year, fixed in advance. The second
# column is used only when the first is blank on that O-1 line, never
# because the first missed. The mandatory column is never compared.
LANES = {
    2026: ((2026, ("fy26_discretionary_request",)),
           (2025, ("fy25_published_total", "fy25_enacted"))),
    2027: ((2027, ("fy27_discretionary_request",)),
           (2026, ("fy26_discretionary_enacted", "fy26_published_total")),
           (2025, ("fy25_workbook_total",))),
}
# The request year is the budget year itself.
TOLERANCE_MUSD = Decimal("0.0005")       # $500, c10924 s6.4

# Sidecar column names differ by edition (PB27 printed titles; PB26 workbook).
SIDECAR_TITLES = {
    2026: ("activity_title_workbook", "line_title_workbook"),
    2027: ("activity_title", "line_title"),
}


class CrosswalkError(Exception):
    """A hard stop: ambiguous, orphan or cross-vintage rule, or a dropped value."""


def _text(value):
    if value is None or (isinstance(value, float) and value != value):
        return ""
    return str(value)


def _amount(value):
    """Wide-table cost cell as Decimal $M, or None for an authentic blank."""
    if value is None or (isinstance(value, float) and value != value):
        return None
    return Decimal(format(float(value), ".6f"))


def read_crosswalk(path=CROSSWALK):
    with open(path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) != CROSSWALK_FIELDS:
            raise CrosswalkError(f"Unexpected schema in {Path(path).name}")
        rules = []
        for row in reader:
            if None in row or None in row.values():
                raise CrosswalkError(f"Ragged row in {Path(path).name}: {row}")
            rules.append(row)
    return rules


def read_o1(o1_dirs=None):
    """Return {(submission_fy, account, activity, line): line dict}.

    Each line carries the sidecar row plus its printed title and page from
    pdf_detail_reference.json. Raises on a duplicate key in either source.
    """
    lines = {}
    for fy, folder in (o1_dirs or O1_DIRS).items():
        folder = Path(folder)
        with open(folder / "detail_candidate.csv", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                key = (fy, row["account_raw"], row["activity_raw"], row["line_raw"])
                if key in lines:
                    raise CrosswalkError(f"duplicate O-1 sidecar key {key}")
                lines[key] = dict(row)
        ref = json.loads((folder / "pdf_detail_reference.json").read_text(encoding="utf-8"))
        printed = {}
        for row in ref["rows"]:
            key = (fy, row["account"], row["activity"], row["line"])
            if key in printed:
                raise CrosswalkError(f"duplicate O-1 printed key {key}")
            printed[key] = row
        for key, row in printed.items():
            if key in lines:
                lines[key]["_printed_title"] = row["line_title"]
                lines[key]["_printed_page"] = str(row["printed_page"])
                lines[key]["_printed_file"] = ref["source_file"]
    return lines


def _o1_amount(line, columns):
    """(column, Decimal $M) for the first populated lane column, or (None, None)."""
    for col in columns:
        raw = line.get(col, "")
        if raw not in ("", None):
            return col, Decimal(int(raw)) / 1000
    return None, None


def _is_line_record(row):
    """An OP-5 line record carries at least one amount; the file-level
    metadata records typed OP-5 (c10924 s5; DBDP-153) carry none."""
    return any(_amount(v) is not None for v in row["_amounts"].values())


def enrich(df, rules=None, o1_lines=None, cost_columns=None):
    """Return (enriched_df, companion_rows, summary). Raises CrosswalkError.

    df is the wide fact. Only rows with exhibit_type OP-5 change, and only in
    the four budget-structure columns. cost_columns maps funding FY to the
    wide cost column (default cost_fy2025..cost_fy2027).
    """
    rules = read_crosswalk() if rules is None else rules
    o1_lines = read_o1() if o1_lines is None else o1_lines
    cost_columns = cost_columns or {2025: "cost_fy2025", 2026: "cost_fy2026",
                                    2027: "cost_fy2027"}

    op5_idx = df.index[df["exhibit_type"] == EXHIBIT]
    records = {}
    for i in op5_idx:
        rid = df.at[i, "record_id"]
        if rid in records:
            raise CrosswalkError(f"OP-5 record_id {rid!r} is not unique; the "
                                 f"companion table is keyed by record_id")
        for col in STRUCTURE_COLUMNS[0:1] + STRUCTURE_COLUMNS[2:]:
            if _text(df.at[i, col]):
                raise CrosswalkError(
                    f"OP-5 {rid!r} already carries {col}={df.at[i, col]!r}; "
                    f"the build would drop it (nothing from the source is dropped)")
        records[rid] = {
            "index": i,
            "budget_year": int(df.at[i, "budget_year"]),
            "source_file": df.at[i, "source_file"],
            "label": _text(df.at[i, "budget_activity_title"]),
            "_amounts": {fy: df.at[i, col] for fy, col in cost_columns.items()},
        }

    # ── rules: no orphan, no cross-vintage, no duplicate (c10924 s6.3) ──────
    files_by_year = defaultdict(set)
    for r in records.values():
        files_by_year[r["budget_year"]].add(r["source_file"])
    file_rule, row_rule = defaultdict(list), defaultdict(list)
    for x in rules:
        by = int(x["budget_year"])
        if int(x["o1_submission_fy"]) != by:
            raise CrosswalkError(f"rule crosses vintages: {x}")
        key = (by, x["o1_account"], x["o1_activity"], x["o1_line"])
        if key not in o1_lines:
            raise CrosswalkError(f"rule names no O-1 line: {x}")
        if x["source_file"] not in files_by_year[by]:
            raise CrosswalkError(f"rule names no OP-5 file in {by}: {x}")
        if x["record_id"]:
            rec = records.get(x["record_id"])
            if rec is None or rec["budget_year"] != by \
                    or rec["source_file"] != x["source_file"]:
                raise CrosswalkError(f"rule names no OP-5 record: {x}")
            row_rule[x["record_id"]].append(x)
        else:
            file_rule[(by, x["source_file"])].append(x)

    # ── per-record candidate line (row rule beats file rule) ────────────────
    result = {}
    for rid, rec in records.items():
        if not _is_line_record(rec):
            if row_rule.get(rid):
                raise CrosswalkError(f"row rule names a metadata record: {rid}")
            result[rid] = (NOT_APPLICABLE, "metadata_record", None, None)
            continue
        if row_rule.get(rid):
            cands, kind = row_rule[rid], "row_rule"
        else:
            cands, kind = file_rule.get((rec["budget_year"], rec["source_file"]), []), "file_rule"
        if not cands:
            result[rid] = (UNSPECIFIED, "no_rule", None, None)
            continue
        if len(cands) > 1:
            raise CrosswalkError(f"ambiguous: {len(cands)} {kind}s for {rid}")
        x = cands[0]
        result[rid] = ("candidate", kind,
                       (rec["budget_year"], x["o1_account"], x["o1_activity"], x["o1_line"]),
                       None)

    # ── amount check per (vintage, source_file, O-1 line) group ─────────────
    groups = defaultdict(list)
    for rid, (status, _, key, _) in result.items():
        if status == "candidate":
            groups[(records[rid]["source_file"], key)].append(rid)
    group_outcome = {}
    for (sfile, key), rids in groups.items():
        by, line = key[0], o1_lines[key]
        evidence, ties, misses = [], set(), set()
        for fy, columns in LANES[by]:
            vals = [_amount(records[r]["_amounts"][fy]) for r in rids]
            op5 = None if all(v is None for v in vals) else sum(v for v in vals if v is not None)
            col, o1v = _o1_amount(line, columns)
            if col is None or op5 is None:
                continue
            ok = abs(op5 - o1v) <= TOLERANCE_MUSD
            (ties if ok else misses).add(fy)
            evidence.append(f"{fy}={col}:{'tie' if ok else 'miss'}")
        request_blank = _o1_amount(line, LANES[by][0][1])[0] is None
        if by in ties or (request_blank and ties and by not in misses):
            outcome = (MATCHED, None)
        elif misses:
            outcome = (UNSPECIFIED, "amount_tie_failed")
        else:
            outcome = (UNSPECIFIED, "no_amount_to_verify")
        group_outcome[(sfile, key)] = (outcome, ";".join(evidence))

    # ── write the four columns and the companion rows ──────────────────────
    out = df.copy()
    companion = []
    for rid in sorted(records):
        rec = records[rid]
        status, reason, key, _ = result[rid]
        evidence, locator, sidecar, line = "", "", "", None
        if status == "candidate":
            (status, failed), evidence = group_outcome[(rec["source_file"], key)]
            reason = reason if status == MATCHED else failed
            line = o1_lines[key]
            locator = line["source_locator"]
            if line.get("_printed_page"):
                locator += (f"; {line['_printed_file']} printed p. "
                            f"{line['_printed_page']}")
            sidecar = line[SIDECAR_TITLES[key[0]][1]]
        i = rec["index"]
        if status == MATCHED:
            ba_title_col, _ = SIDECAR_TITLES[key[0]]
            values = (line["activity_raw"], line[ba_title_col],
                      line["subactivity_raw"], line.get("_printed_title") or sidecar)
        else:
            values = ("", "", "", "")
        for col, value in zip(STRUCTURE_COLUMNS, values):
            out.at[i, col] = value
        companion.append({
            "record_id": rid,
            "budget_year": rec["budget_year"],
            "source_file": rec["source_file"],
            "o1_match_status": status,
            "o1_match_reason": reason,
            "source_output_label": rec["label"],
            "o1_submission_fy": key[0] if line is not None else "",
            "o1_account": key[1] if line is not None else "",
            "o1_line": key[3] if line is not None else "",
            "o1_source_locator": locator,
            "o1_title_sidecar": sidecar,
            "o1_amount_evidence": evidence,
        })

    # Informational (c10924 s6.8): O-1 lines reached by more than one file.
    reach = defaultdict(set)
    for row in companion:
        if row["o1_match_status"] == MATCHED:
            reach[(row["budget_year"], row["o1_account"], row["o1_line"])].add(
                row["source_file"])
    shared = {k: sorted(v) for k, v in sorted(reach.items()) if len(v) > 1}
    title_diffs = sorted({(k, l["_printed_title"], l[SIDECAR_TITLES[k[0]][1]])
                          for (_, k) in groups
                          for l in [o1_lines[k]]
                          if l.get("_printed_title")
                          and l["_printed_title"] != l[SIDECAR_TITLES[k[0]][1]]})
    counts = defaultdict(int)
    for row in companion:
        counts[(row["budget_year"], row["o1_match_status"])] += 1
    summary = {
        "counts": dict(sorted(counts.items())),
        "groups": len(groups),
        "groups_matched": sum(1 for (o, _), _e in group_outcome.values() if o == MATCHED),
        "shared_o1_lines": shared,
        "title_differences": title_diffs,
    }
    return out, companion, summary


def check(before, after, companion, o1_lines=None, cost_columns=None):
    """Post-run assertions (c10924 s6, c10942). Returns problem strings."""
    o1_lines = read_o1() if o1_lines is None else o1_lines
    problems = []
    if len(before) != len(after) or list(before["record_id"]) != list(after["record_id"]):
        problems.append("row set changed by enrichment")
        return problems
    # s6.5: nothing but the four columns of OP-5 rows may change; amounts and
    # row count are identical.
    for col in before.columns:
        if col in STRUCTURE_COLUMNS:
            continue
        a, b = before[col], after[col]
        same = (a.isna() & b.isna()) | (a == b)
        if not bool(same.all()):
            problems.append(f"column {col} changed by enrichment")
    non_op5 = before["exhibit_type"] != EXHIBIT
    for col in STRUCTURE_COLUMNS:
        a, b = before.loc[non_op5, col], after.loc[non_op5, col]
        if not bool(((a.isna() & b.isna()) | (a == b)).all()):
            problems.append(f"{col} changed on a non-OP-5 row")
    op5 = after.index[after["exhibit_type"] == EXHIBIT]
    by_rid = {r["record_id"]: r for r in companion}
    # s6.1: exactly one status per OP-5 record, from the declared set.
    if len(by_rid) != len(companion) or set(by_rid) != set(after.loc[op5, "record_id"]):
        problems.append("companion does not cover exactly the OP-5 records once each")
        return problems
    for r in companion:
        if r["o1_match_reason"] not in REASONS.get(r["o1_match_status"], ()):
            problems.append(f"bad status/reason {r['o1_match_status']}/"
                            f"{r['o1_match_reason']} on {r['record_id']}")
    # Raw label preserved byte for byte (c10942 s1).
    for i in op5:
        rid = after.at[i, "record_id"]
        if by_rid[rid]["source_output_label"] != _text(before.at[i, "budget_activity_title"]):
            problems.append(f"source_output_label differs from the original on {rid}")
    # s6.2 + s6.6: matched values equal the O-1 text; others stay blank.
    for i in op5:
        r = by_rid[after.at[i, "record_id"]]
        got = tuple(_text(after.at[i, c]) for c in STRUCTURE_COLUMNS)
        if r["o1_match_status"] != MATCHED:
            if any(got):
                problems.append(f"{r['record_id']}: filled without a verified match")
            continue
        key = (int(r["o1_submission_fy"]), r["o1_account"], got[0], r["o1_line"])
        line = o1_lines.get(key)
        if line is None:
            problems.append(f"{r['record_id']}: no O-1 line for {key}")
            continue
        want = (line["activity_raw"], line[SIDECAR_TITLES[key[0]][0]],
                line["subactivity_raw"],
                line.get("_printed_title") or line[SIDECAR_TITLES[key[0]][1]])
        if got != want:
            problems.append(f"{r['record_id']}: filled values differ from the O-1")
        if UNSPECIFIED_LABEL in got:
            problems.append(f"{r['record_id']}: sentinel written into the fact")
    if len(problems) > 10:
        problems = problems[:10] + [f"... and {len(problems) - 10} more"]
    return problems


def write_companion(path, companion):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS, lineterminator="\n",
                                extrasaction="raise")
        writer.writeheader()
        for row in companion:
            writer.writerow(row)


def statuses_from_rows(rows, source="companion"):
    """{record_id: o1_match_status}, refusing anything but one valid status
    per record: a blank or repeated record_id, or a status outside STATUSES,
    is a hard stop (Dot c11026: duplicates must not collapse silently)."""
    statuses = {}
    for n, row in enumerate(rows, start=2):
        rid, status = row.get("record_id") or "", row.get("o1_match_status") or ""
        if not rid:
            raise CrosswalkError(f"{source} row {n}: blank record_id")
        if rid in statuses:
            raise CrosswalkError(f"{source}: duplicate record_id {rid!r}")
        if status not in STATUSES:
            raise CrosswalkError(f"{source}: record {rid!r} has status "
                                 f"{status!r}, not one of {', '.join(STATUSES)}")
        statuses[rid] = status
    return statuses


def read_statuses(path):
    """{record_id: o1_match_status} from a published companion table.

    A missing file, an empty or header-only file, a wrong header, or any row
    that statuses_from_rows refuses is a CrosswalkError, never an empty map.
    """
    path = Path(path)
    if not path.is_file():
        raise CrosswalkError(f"{path.name} is missing")
    with open(path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise CrosswalkError(f"Unexpected schema in {path.name}")
        statuses = statuses_from_rows(reader, path.name)
    if not statuses:
        raise CrosswalkError(f"{path.name} has a header but no rows")
    return statuses


def require_statuses(df, statuses):
    """Hard stop unless statuses covers exactly the OP-5 records of df."""
    op5 = set(df.loc[df["exhibit_type"] == EXHIBIT, "record_id"])
    missing, extra = sorted(op5 - set(statuses)), sorted(set(statuses) - op5)
    if missing:
        raise CrosswalkError(f"{len(missing):,} OP-5 record(s) have no "
                             f"o1_match_status; first {missing[0]!r}")
    if extra:
        raise CrosswalkError(f"{len(extra):,} status row(s) name no OP-5 "
                             f"record; first {extra[0]!r}")
    bad = sorted(rid for rid, s in statuses.items() if s not in STATUSES)
    if bad:
        raise CrosswalkError(f"record {bad[0]!r} has status {statuses[bad[0]]!r}")


def restore(df, path):
    """Rebuild the pre-DBDP-143 wide table from a published one.

    For each OP-5 record the original label comes back from
    source_output_label and the other three structure columns go blank, which
    is what the parsers emit. Refuses a companion that does not cover exactly
    the OP-5 records. Used to re-run the fill from a published snapshot.
    """
    with open(path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise CrosswalkError(f"Unexpected schema in {Path(path).name}")
        labels = {}
        for row in reader:
            if row["record_id"] in labels:
                raise CrosswalkError(f"duplicate record_id in {Path(path).name}")
            labels[row["record_id"]] = row["source_output_label"]
    out = df.copy()
    op5 = out.index[out["exhibit_type"] == EXHIBIT]
    if set(out.loc[op5, "record_id"]) != set(labels) or len(op5) != len(labels):
        raise CrosswalkError(f"{Path(path).name} does not cover exactly the "
                             f"OP-5 records")
    for i in op5:
        out.at[i, "budget_activity_title"] = labels[out.at[i, "record_id"]]
        for col in ("budget_activity_number", "budget_sub_activity_number",
                    "budget_sub_activity_title"):
            out.at[i, col] = ""
    return out
