# DBDP-148: archive and prove recovery

**Stop before the live steps unless Peter has approved the run separately.**
Peter runs all live AWS and OneDrive steps himself. No admin/default profile,
permanent credentials, OIDC, bucket permissions, or lifecycle changes. Never
send credentials or signed URLs. See Jira DBDP-109 c10931 and c10933 for the
approved setup and original fixture receipt.

## 1. Prepare on the laptop

Use Python 3.11+ for the verifier and a recent AWS CLI v2 supporting S3
conditional PutObject. Open PowerShell in the exact independently reviewed
tool checkout. Use a dedicated staging directory **outside OneDrive sync**.
Stage only the 175 original source files in the DBDP-147 layout: FY27 at root,
FY26 under `FY2026/`. Do not use the entire laptop checkout or the entire S3
prefix. The pre-existing 31-byte fixture and any overlapping exhibits are
not source files for this gate.

Set these variables in your terminal, not the repo. Replace the examples.
The account number is the expected bucket owner's ID, not a secret. Use
the actual names of your two previously tested named short-lived role profiles.
Run `aws --version` before starting. If AWS CLI is not on PATH in this shell,
open a shell where it is available or add the verified installation directory
for this session, then rerun the version check. Do not use an admin profile.

```powershell
$pin = '2c7b8b77ca1f1407ca28ade8e3e167ef20ef4cc79047f778e9b242c17124f8b2'
$owner = '<12-digit bucket owner>'
$bucket = '<archive bucket from c10933>'
$fixtureSha = '<fixture SHA-256 from c10933>'
$fixtureVersion = '<fixture version from c10933>'
$uploader = '<uploader profile>'
$reader = '<restore profile>'
$stage = Join-Path $env:LOCALAPPDATA 'ODBA-Recovery'
$source = Join-Path $stage 'source'
$fixture = Join-Path $stage 'original-31-byte-fixture'
$bundle = Join-Path $stage 'ODBA-FY26-FY27-recovery.zip'
$inv = 'data/source_archive/inventory.json'
$tool = 'tools/source_archive_recovery.py'
# Supply the original ODBA clone (with the downloaded FY27 files).
# It is not necessarily the checkout containing this runbook.
$originalClone = '<full path to original ODBA clone>'
$pr30 = Join-Path $originalClone 'tests\PR30'
$old = @(Get-ChildItem -LiteralPath $pr30 -Directory -Filter 'ODBA-173a9865*' -ErrorAction Stop |
  ForEach-Object { Join-Path $_.FullName 'FY2026' } |
  Where-Object { Test-Path -LiteralPath $_ -PathType Container })
if ($old.Count -ne 1) { throw 'Select the exact PR30 FY2026 source snapshot before proceeding.' }
New-Item -ItemType Directory -Path $stage -Force -ErrorAction Stop | Out-Null
python $tool --inventory $inv --pin $pin stage --fy27-root $originalClone --fy26-root $old[0] --dest $source
if ($LASTEXITCODE -ne 0) { throw 'Staging failed. Keep the error and stop.' }
python tools/verify_source_archive.py --root $source --inventory $inv --expected-inventory-sha256 $pin
```

The staging command copies only pinned paths and leaves the originals alone. Use a new staging destination after failure. **For every command, stop unless
`$LASTEXITCODE` is zero and the reported result is as expected.** Do not paste
the entire procedure as one block. Keep logs and do not run ETL or commit
output on failure.

```powershell
python $tool --inventory $inv --pin $pin pack --source $source --bundle $bundle
```

Record the bundle digest and the independent inventory pin somewhere other
than the OneDrive folder. A local pack is not a provider backup.

## 2. S3: deny probe, upload, and independently read back

The probe uses the original 31-byte fixture with the pre-existing version from
c10933. Copy the exact `fixture.xml` used in the Dec. 7 acceptance to the path set in `$fixture` (or point `$fixture` at that original file); the tool checks the 31 bytes and pinned digest. Only an access denial counts. A 412 is not a permission denial.
The probe never overwrites: it sends `If-None-Match: *` against the existing
fixture. The uploader cannot read. Upload accepts an already-present key only
as pending; no object counts until the reader rehashes the exact version.

```powershell
python $tool --inventory $inv --pin $pin deny-probe --profile $reader --owner $owner --bucket $bucket --fixture $fixture --fixture-sha $fixtureSha --fixture-version $fixtureVersion 2>&1 | Tee-Object -FilePath (Join-Path $stage 'deny-probe.log')
if ($LASTEXITCODE -ne 0) { throw 'deny-probe failed. Keep the log and stop.' }
python $tool --inventory $inv --pin $pin upload --profile $uploader --owner $owner --bucket $bucket --source $source 2>&1 | Tee-Object -FilePath (Join-Path $stage 'upload.log')
if ($LASTEXITCODE -ne 0) { throw 'upload failed. Keep the log and stop.' }
python $tool --inventory $inv --pin $pin restore-s3 --profile $reader --owner $owner --bucket $bucket --dest (Join-Path $stage 'from-s3') --receipt-out (Join-Path $stage 's3-receipts.json') 2>&1 | Tee-Object -FilePath (Join-Path $stage 'restore-s3.log')
if ($LASTEXITCODE -ne 0) { throw 'restore-s3 failed. Keep the log and stop.' }
```

Record the new receipt SHA-256 separately. This first read-back records the
sole, latest version without delete markers at each exact digest key. It
writes a receipt only after all 175 version, size and SHA-256 checks pass.
Retain the receipt privately as recovery evidence. For later replay, add
`--receipt-in <trusted-copy> --receipt-sha <separately-recorded-digest>` and
use another new directory and receipt output path. Never infer version IDs;
do not fall back to the latest version if a pinned one fails.

If a run fails, preserve the failed destination for diagnosis and use a new
path for the next attempt. Do not delete provider objects. Repeating the
upload is create-only but does not replace independent read-back.

## 3. OneDrive: independent website recovery

Upload the ZIP into the existing dedicated private OneDrive archive folder
through the website. No public links or synced-folder fallback. The ZIP
includes the reviewed inventory, its digest and the standalone tree verifier.
Keep the separately recorded bundle and inventory pins available without Git.
Download it back from the website into a different local, non-synced directory;
do not use the original ZIP or copy from the S3 restore. Use the separate
expected digest, not a hash supplied with the downloaded copy.

```powershell
python $tool --inventory $inv --pin $pin unpack --bundle '<fresh website download>' --bundle-sha '<separately recorded bundle SHA-256>' --dest (Join-Path $stage 'from-onedrive')
```

For offline verification without Git, verify the complete ZIP against the
separate digest first, then use the ZIP's verifier and inventory with the
separate inventory pin. Do not execute tools from a ZIP that failed its check.

## 4. Replay, record, and request review

Use two separate clean source trees and the **same** Linux rebuild runtime
used for the byte-exact baseline (Python 3.13.5 and the repo's locked
dependencies). DBDP-142 tracks the existing Windows byte-exact differences;
do not waive any mismatch as “probably Windows.” Do not copy source files
from the other provider. If necessary, transport each recovered tree separately
to the approved Linux workspace and rerun the 175-file verifier after transfer.

For each restore, export the archived Git tree at the pinned rebuild commit
`585699ba198d630dfa65c128ebb6ca174fbba402` into a new scratch directory,
remove only the scratch copy of tracked `output/` before rebuilding,
and overlay only that restore's verified sources at the repo root (including
`FY2026/`). Run `python etl_budget.py` and, only on success,
`python query_budget.py`. Save both logs. Compare the exact set and SHA-256
of every file under the new `output/` against the pinned table below and
against the other restore. Do not commit output.

| Relative to repo root | SHA-256 |
| --- | --- |
| output/ODBA_FY2027_Budget_Report.xlsx | af7aae509b69ec127a02dfe92a40a98a6713684385b8cffa72308ace96e0cdc1 |
| output/consumption/consumption_schema.json | e3f7d28515f17a57aef150762dca84f90ec89eee00ad38a6a72f97e393782714 |
| output/consumption/dim_agency.csv | 53ded43d4309882b507b512b97d5dffe2c0abeb30c3b3e52a70c9e7d3e1d2296 |
| output/consumption/dim_budget_cycle.csv | db3767f27c3e268dc63eb35459602ce634dda01c7b5b0bb32c2c3f8ae56df84c |
| output/consumption/dim_program_hierarchy.csv | 6e6e64366a91f4747ff39e1648359b06c41975b96531f4ccdb1627830cbd6ce9 |
| output/consumption/fact_budget_long.csv | c835902e8eac6df140c277566f5c7e93daa4b94a50e6258bfc95add01c71d6cb |
| output/fact_budget_line_items.parquet | 3c79256728382eb3aa472603fc84a935e4e66821a10f1381ab21c78c703d97a0 |
| output/op32_line_code.csv | d307aadd6408c71407532f617e4eb45856cc475aa149c5139fc698c0951b6e0e |

Record separately per provider: method, archive/receipt digest, completion
time, exact 175/175 preflight, and eight-output comparison. Record the
restore-role denial receipt (no account identifiers in the receipt itself).
Claude reviews the tools and the two live recovery receipts. A PR for the
tools alone does not satisfy DBDP-148 or close the DBDP-109 parent.
