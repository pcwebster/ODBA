# Public pull-request checks — DBDP-166

The normal `pull_request` workflow uses GitHub-hosted Linux, a read-only
contents token, no persisted checkout credentials, a shallow checkout,
pinned action commits and Linux CPython 3.13.5. It does not use a privileged
trigger, secrets, private archives, AWS, the laptop or deployment. The two
checks are visible and non-required. A branch protection change, the full
source replay, and private pin validation are separate decisions.

## Reproduce from a fresh public checkout

```sh
python3.13 -m venv /tmp/odba-pr
/tmp/odba-pr/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
/tmp/odba-pr/bin/python tools/run_pr_checks.py

python3.13 -m venv /tmp/odba-bandit
/tmp/odba-bandit/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-ci.txt
/tmp/odba-bandit/bin/python tools/run_pr_bandit.py
```

The runner explicitly selects the fast unit modules in its `MODULES` list
and invokes the six coverage-bypass cases directly. A selected test or
fixture that is missing, empty or linked is BLOCKED, not a pass; so is
an empty test module, a skip, or an expected failure in the selected set.
The selected modules use public committed reference artifacts and synthetic
fixtures. No history-dependent checks are selected. The DBDP-114/118 full
scorecard (including its V4 measure parity requirement), original source
PDF/workbooks/JSON replay, native NTFS and Windows/Power BI checks, and the
optional lxml writer comparison are outside this fast set. The Windows
order/worksheet regressions here are simulated on Linux, never proof of a
native replay. Keep optional lxml out of the runtime lock unless separately
approved.

## Initial scan triage (Bandit 1.9.4)

Scan every tracked production Python file; deliberately exclude test modules,
not production directories. No `--exit-zero`, finding suppression or baseline
allowlist. The initial scan is expected to be red until findings are resolved
or independently dispositioned. A red check is evidence, not a merge blocker
under this ticket. Bandit is not GitHub secret scanning (DBDP-165).

Initial clean-cloud run at base 9a5f15f plus these changes: 142 selected unit
tests and six direct coverage cases passed, zero skips or failures.
Deleting the selected Parquet in a disposable checkout exits 1 before tests.
Bandit scanned 31 production Python files, 0 file skips, 52 findings:
0 high, 9 medium, 43 low (exit 1). No finding is silently suppressed.

- **Medium B608 (7):** six interpolations in the report-query compiler and one
  in the preview builder. Inspection shows fixed schema/column lists and
  parameterized file paths, not user-supplied SQL fragments. Verify these
  boundaries in review; no new SQL interpolation was added here.
- **Medium B310 (1):** public-source capture checks its allowed source URL
  and validates the final URL, but urllib follows redirects before the
  final check. Review a pre-request check on each redirect as a separate
  hardening change; do not perform live network probes from CI.
- **Medium B314 (1), low B405 (1):** R-1 coordinate verification parses
  locally generated pdftotext XML after checking the pinned PDF digest.
  A separate defensive parser-hardening change can remove this residual
  finding; do not claim the scanner's finding is an exploit.
- **Low B101 (11):** preview/smoke assertions can be disabled with optimized
  Python. Convert critical checks to explicit exceptions in separate work.
- **Low B105 (1):** the alleged password is a numeric-token regular
  expression, not a credential.
- **Low B404 (8), B603 (13), B607 (9):** subprocess import, argument-vector
  invocation and PATH-resolved tools; review trusted program paths and
  untrusted argument boundaries. The new runners invoke fixed executables
  and tracked test/source paths with no shell.

This records an initial triage, not a security certification or a waiver.
No production parser, budget data, or repository permission changes.

## Follow-ups to the initial triage

- **B310, DBDP-175 (fixed in code, not suppressed):** `tools/source_capture.py`
  no longer calls `urllib.request.urlopen`. Capture builds its own opener with
  an https transport only (plain http only under the loopback fixture flag),
  no file, ftp or data handler, and a redirect handler that applies
  `check_url` to every redirect target before a request is sent to it. The
  final-URL check after the fetch stays and the ledger fields are unchanged.
  Offline tests: `tests/test_dbdp175_capture_redirects.py`, now in the fast
  set. The PR workflow's Bandit 1.9.4 scan of that change (`35d4297`) reported
  51 findings: 0 high, 8 medium (7 B608, 1 B314), 43 low, and none in
  `tools/source_capture.py`. No `nosec`, baseline or exclusion was added. The
  rule enforced is still `check_url`, which has no host allowlist; a cleared
  scanner line is not a security certification.

- **B314/B405, DBDP-176 (fixed in code, not suppressed):** merged PR #48
  replaces the stdlib XML parser import in the R-1 coordinate verifier with
  the already-pinned defusedxml parser. The base of DBDP-174
  (`aae840fdf321ed9148f2680ecb6b5ca524300ecd`) has neither finding.
  See the DBDP-176 review for synthetic-input parity and the explicit
  unverified publisher-PDF replay limitation.

### DBDP-174 SQL dispositions (December 30, 2026)

Four fixed SQL expressions are literal; three FYDP expressions must remain
dynamic as fiscal-year columns evolve. The shared identifier validator
(`query_budget.py:634`) independently full-matches `cost_fy[0-9]{4}`,
rejects any other name with ValueError during SQL construction and returns
a double-quoted identifier. Aliases are derived from the validated name's
integer fiscal year, never from arbitrary SQL. Validation of every year
column precedes the first FYDP query. Path/value bindings and NULL semantics
are unchanged.

| Site at candidate | Disposition | Evidence |
| --- | --- | --- |
| `apps/budget_explorer/build_preview.py:30` | Static projection; path remains bound | Base/candidate preview build, byte-identical |
| `query_budget.py:442` | Static run-summary key field blank counts and aliases | `test_run_summary_literal_blank_columns_match_schema_constant`; `test_dbdp43_run_summary` missing counts |
| `query_budget.py:476` | Static source-file blank predicate | `test_dbdp43_run_summary` completeness checks; workbook parity |
| `query_budget.py:480` | Static data-vintage blank predicate | `test_dbdp43_run_summary` completeness checks; workbook parity |
| `query_budget.py:658` | Validated dynamic FYDP sums | FYDP refusal/positive tests; `test_dbdp44_fydp_trends` |
| `query_budget.py:662` | Validated dynamic FYDP counts | Same |
| `query_budget.py:672` | Validated dynamic FYDP coverage-break pairs | Same |

The refusal and positive tests live in the existing fast
`test_dbdp97_110_111_query_hardening` module. They patch the schema column
list with malformed names and verify that no SQL executes, and exercise
a synthetic future year using quoted identifiers without changing the
supported coverage window. The separate full-report and preview replay
uses the same committed Parquet, consumption inputs and Green Book CSV
at base and candidate; both output files are byte-identical.

Pinned Bandit 1.9.4 scans 31 production Python files. At base (after
DBDP-175 and DBDP-176), 7 medium and 42 low findings remain; at the
candidate, 3 medium and 42 low remain, all highs zero. The three residual
B608 findings are the validated dynamic FYDP SQL statements above.
The scanner cannot infer the identifier validation. Its exit 1 remains
informational; no suppression, baseline, omission or exit override is
introduced. This is a scoped disposition, not a security certification.
