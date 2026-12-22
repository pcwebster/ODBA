# DBDP-149: capture new sources at download

**Stop before any live step unless Peter has approved that specific run.**
This change is fixture-proven only. Peter runs every live download and AWS
command himself on the laptop. No AI uses an admin or `default` profile, no
role, bucket or OIDC permission changes, and no automatic or scheduled writes.
The GitHub OIDC role keeps no permissions.

## What it does

`tools/source_capture.py` has four steps. Each stops on the first problem
and exits non-zero.

1. `capture` downloads every entry of a reviewed plan, hashes the untouched
   bytes, and stores them once under `<stage>/objects/<sha256>`. It appends
   one record per attempt to the capture ledger:
   * `observed`: only what the tool saw: requested and final URL, HTTP
     status, retrieval time (UTC) and the Content-Type, Content-Length,
     Last-Modified and ETag headers.
   * `plan`: the plan's URL and its `url_basis`, `advertised` (the
     publisher's own link) or `reconstructed` (derived by us). A
     reconstructed URL is never written as acquisition evidence.
   * `result`: `new`, `repeat` (same digest as before) or `changed-digest`
     (exit 2: both digests are kept, the earlier one is never overwritten,
     and Peter decides which bytes to approve).
   * Failures (HTTP error, network error, empty body, short body, an HTML
     error page served as JSON or XML) are printed as `FAILED <path>`,
     recorded under `failures`, stage nothing, and exit 1.
2. `propose-approval` drafts an approval file from the ledger: one row of
   `path`, `sha256` and `size_bytes` for each plan path that has exactly one
   captured digest. A path never captured, or captured with more than one
   digest, is printed as `LEFT OUT` and the step exits 2. (Since DBDP-155 each
   row also pins one acquisition; see the last section.) The draft's
   `basis` starts with `DRAFT`, and the tool refuses any approval that still
   does, so a draft approves nothing.
3. `upload` checks, before it opens any AWS role, that the approval's
   SHA-256 matches the independently recorded one, that it belongs to this
   plan's source set, and that every approved path was captured with exactly
   the approved digest and size, then re-hashes those staged objects. Any
   miss stops with no role opened and nothing written. It then writes only
   the distinct approved digests create-only to `archive/sha256/<digest>`
   with the uploader role. An existing key (412) is only "pending
   read-back". Other captured digests print `NOT APPROVED, will not be
   archived` and plan paths left out of the approval print
   `OUTSIDE APPROVED SCOPE`.
4. `verify` repeats the approval checks before opening the restore role,
   then confirms a single current version with no delete marker for each
   approved digest, fetches that exact version into a new folder and
   re-hashes it. The private receipt (`capture_receipts.schema.json`) is
   written only after every approved digest passes. It pins the approval's
   SHA-256 and lists every approved path with its digest, plus one entry per
   distinct object.

A partial approved set fails closed: if any approved path was not captured
with its approved bytes, upload and verify exit 1 with no writes and no
receipt. Archiving fewer files than the plan lists needs an approval that
names exactly that smaller scope. An approval with no rows is refused.

The ledger and the approval both pin the plan's entries. Any change to an
entry needs a new ledger and a new approval.

Plans may not name a path in the 175-file gate (case-insensitive), so
nothing is added to that baseline. Nothing here edits
`data/source_manifest.json`; registering captured files for the ETL is
separate work. DBDP-154 step 1 keys the manifest by submission year plus
path, so the recovered FY26 `SOCOM_OP-5.json` no longer collides with the
registered FY27 file in the registry. Registering the five recovered links
is DBDP-154 step 2: it needs the captured bytes (path, SHA-256, size) that
Peter approves, and a distinct record-lineage `source_file` for the FY26
`SOCOM_OP-5.json`, because the ETL refuses a lineage name used twice.

## Plans in this change

`capture_plans/fy2026_recovered_links.json` (no approval yet): the five entries in
`data/dead_links_fy2026.json` with `now_live_at_recheck: true` (404 on
2026-07-15, live at the 2026-07-29 recheck). None is registered in the
manifest. The DTRA entry's ledger note says its content is also in
`PB_2026_PDW_VOL_1.xml`; it is still captured as its own original.

The FY26 B1-2 (DBDP-103) sources are already registered. 91 are in the 175
(DBDP-148) and the other 4 are DBDP-151 historical candidates, so no B1-2
plan is needed here.

## Live run (only after Peter's yes)

Use Python 3.11+ and the same checkout as the reviewed tool. Keep the stage,
ledger, read-back folders and receipt **outside OneDrive sync**, and use a
new folder after any failure. Run one command at a time and stop unless
`$LASTEXITCODE` is 0 (or 2 for `capture` or `propose-approval`, which means review, not failure).

```powershell
$pin = '2c7b8b77ca1f1407ca28ade8e3e167ef20ef4cc79047f778e9b242c17124f8b2'
$inv = 'data/source_archive/inventory.json'
$plan = 'data/source_archive/capture_plans/fy2026_recovered_links.json'
$tool = 'tools/source_capture.py'
$work = Join-Path $env:LOCALAPPDATA 'ODBA-Capture'
$stage = Join-Path $work 'stage'
$ledger = Join-Path $work 'fy2026-recovered-links.ledger.json'
New-Item -ItemType Directory -Path $work -Force -ErrorAction Stop | Out-Null

# Step A: capture (public download only; no AWS). Safe to repeat.
python $tool --plan $plan --inventory $inv --pin $pin --ledger $ledger capture --stage $stage 2>&1 |
  Tee-Object -FilePath (Join-Path $work 'capture.log')
```

```powershell
# Step B: draft an approval from what was captured (no AWS).
$draft = Join-Path $work 'fy2026-recovered-links.approval.DRAFT.json'
python $tool --plan $plan --inventory $inv --pin $pin --ledger $ledger propose-approval --out $draft
```

Send Claude or Dot the capture log, the ledger and the draft (public URLs and
hashes only). If Peter accepts those exact bytes, Claude or Dot opens a
reviewed PR that adds the approval as
`data/source_archive/capture_plans/approvals/fy2026-recovered-links.json`,
with `basis` naming Peter's approval and its Jira comment. After Peter merges
it, he records the approval file's SHA-256 on the ticket. A path left out of
the draft stays out unless Peter picks its digest.

```powershell
# Step C: only after the approval is merged and its SHA-256 recorded. Same profiles as DBDP-148.
$approval = 'data/source_archive/capture_plans/approvals/fy2026-recovered-links.json'
$approvalSha = '<approval SHA-256 recorded on the ticket>'
$owner = '<12-digit bucket owner>'
$bucket = '<archive bucket from DBDP-109 c10933>'
$uploader = '<uploader profile>'
$reader = '<restore profile>'
python $tool --plan $plan --inventory $inv --pin $pin --ledger $ledger upload --stage $stage --approval $approval --approval-sha $approvalSha --profile $uploader --owner $owner --bucket $bucket
python $tool --plan $plan --inventory $inv --pin $pin --ledger $ledger verify --approval $approval --approval-sha $approvalSha --profile $reader --owner $owner --bucket $bucket --dest (Join-Path $work 'read-back-1') --receipt-out (Join-Path $work 'capture-receipt-1.json')
```

Record the receipt SHA-256 somewhere other than the
OneDrive folder, then keep the receipt with the DBDP-148 receipt in the
private OneDrive `ODBA-Source-Archive` folder. Post only the digests and
the pass counts on Jira; version IDs stay private. For a later replay, add
`--receipt-in <trusted copy> --receipt-sha <recorded digest>` with a new
`--dest` and `--receipt-out`.

## DBDP-155: a file Peter downloads himself in Edge

**No live download without Peter's yes for that run.** Use this only for a
plan path whose tool download already failed (for example the five FY2026
links that returned HTTP 403). `capture-manual` refuses any other path.

1. In Edge, open the plan's `url` for that path, right-click the link and
   choose **Save link as**. Save it into
   `%LOCALAPPDATA%\ODBA-Capture\manual-inbox`, which is outside OneDrive and
   outside the repo. Keep the file name the site gives; Edge's ` (1)` style
   suffix is fine. Do not open or edit the file.
2. On the same day, record it:

```powershell
$inbox = Join-Path $work 'manual-inbox'
$path = 'FY2026/<folder>/<file name from the plan>'
python $tool --plan $plan --inventory $inv --pin $pin --ledger $ledger capture-manual --stage $stage --path $path --file (Join-Path $inbox '<saved file name>') --acquired-by 'Peter Webster' --downloaded-on 'YYYY-MM-DD' --browser 'Microsoft Edge' 2>&1 |
  Tee-Object -FilePath (Join-Path $work 'capture-manual.log') -Append
```

`--downloaded-on` is the Eastern calendar date of the download. The tool
refuses a date after today's Eastern date, records `operator-attested-same-day`
or `operator-attested-later`, and copies the bytes into the stage; the saved
file is left as it is. It reads Windows' mark-of-the-web on the saved file and
keeps only `matches`, `differs` or `absent`, never the URLs in it. `differs`
(the file came from another address) is held with exit 2 and cannot be
approved. Exit 0 means recorded (or a repeat of the same bytes), exit 2 means
a changed digest or a held file for Peter to look at, exit 1 means refused and
nothing was recorded.

The ledger becomes schema 2; the existing failures stay as they are.
`propose-approval` now always drafts a schema 2 approval, for tool captures
and operator downloads alike: each row also carries `method` and
`acquisition_sha256`, which pins the exact acquisition (who or what, which
day, how). The same bytes acquired more than once (for example on two days)
are left out until Peter picks one. Approvals already issued as schema 1 stay
usable for tool captures only. Steps B and C are otherwise unchanged. The record says what Peter attested; it cannot show the HTTP
status, the headers or that the bytes came from that URL.
