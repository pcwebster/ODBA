# DBDP-149: capture new sources at download

**Stop before any live step unless Peter has approved that specific run.**
This change is fixture-proven only. Peter runs every live download and AWS
command himself on the laptop. No AI uses an admin or `default` profile, no
role, bucket or OIDC permission changes, and no automatic or scheduled writes.
The GitHub OIDC role keeps no permissions.

## What it does

`tools/source_capture.py` has three steps. Each stops on the first problem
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
   * `result`: `new`, `repeat` (same digest as before, nothing new to
     archive) or `changed-digest` (exit 2: both digests are kept, the
     earlier one is never overwritten, and Peter decides what to register).
   * Failures (HTTP error, network error, empty body, short body, an HTML
     error page served as JSON or XML) are printed as `FAILED <path>`,
     recorded under `failures`, stage nothing, and exit 1.
2. `upload` re-hashes each staged object and writes it create-only to
   `archive/sha256/<digest>` with the uploader role. An existing key (412)
   is only "pending read-back". Plan paths that were never captured are
   printed as `NOT CAPTURED`.
3. `verify` has the restore role confirm a single current version with no
   delete marker, fetch that exact version into a new folder and re-hash it.
   The private receipt (`capture_receipts.schema.json`) is written only after
   every captured digest passes. The receipt pins the ledger's SHA-256.

A plan whose `status` is `candidate` can be captured, so its exact bytes can
be checked, but cannot be uploaded or verified. Changing it to `approved` is a
reviewed, one-line change that Peter accepts after reading the capture
results. The ledger pins the plan's entries, not its status, so approval keeps
the ledger valid. Any change to an entry needs a new ledger.

Plans may not name a path in the 175-file gate (case-insensitive), so
nothing is added to that baseline. Nothing here edits
`data/source_manifest.json`; registering captured files for the ETL is
separate work.

## Plans in this change

`capture_plans/fy2026_recovered_links.json` (candidate): the five entries in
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
`$LASTEXITCODE` is 0 (or 2 for `capture`, which means review, not failure).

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

Send Claude or Dot the capture log and ledger (public URLs and hashes only). Peter then
decides whether the captured set is the one to archive and, if so, approves
the one-line `status` change in a reviewed PR.

```powershell
# Step B: only after the approved plan is merged. Same profiles as DBDP-148.
$owner = '<12-digit bucket owner>'
$bucket = '<archive bucket from DBDP-109 c10933>'
$uploader = '<uploader profile>'
$reader = '<restore profile>'
python $tool --plan $plan --inventory $inv --pin $pin --ledger $ledger upload --stage $stage --profile $uploader --owner $owner --bucket $bucket
python $tool --plan $plan --inventory $inv --pin $pin --ledger $ledger verify --profile $reader --owner $owner --bucket $bucket --dest (Join-Path $work 'read-back-1') --receipt-out (Join-Path $work 'capture-receipt-1.json')
```

Record the ledger SHA-256 and the receipt SHA-256 somewhere other than the
OneDrive folder, then keep the receipt with the DBDP-148 receipt in the
private OneDrive `ODBA-Source-Archive` folder. Post only the two digests and
the pass counts on Jira; version IDs stay private. For a later replay, add
`--receipt-in <trusted copy> --receipt-sha <recorded digest>` with a new
`--dest` and `--receipt-out`.
