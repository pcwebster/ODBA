# ODBA engine / AWS seam contract v1.0 and v1.1

DBDP-160: Peter approved the interface in Jira c11153; Claude agreed in
c11143 and confirmed the generated-output correction in c11154. This is
an offline, account-agnostic contract, not deployment authority.
DBDP-179 adds an explicitly selected input-only v1.1 profile (Claude
agreement c11263; Peter design approval c11264). The default and earlier
v1 specifications remain strict.

## Release and inputs

The public engine is selected by a full immutable Git commit SHA. A tag is
only a human-readable alias. The consumer pins the exact commit containing
its contract verifier separately if testing an earlier engine revision.
Use a clean Linux CPython **3.13.5** environment for byte parity; the
engine's broader Python 3.10+ compatibility is not being changed.

From a trusted checkout, generate a release specification from Git objects
(not bytes observed during a run). Review the selected commit and record
the spec's SHA-256 separately before staging:

```sh
python tools/seam_contract.py pin --repo /path/to/odba-checkout \
  --commit <full-engine-commit> --spec /external/release.json
```

The specification contains the exact selected engine commit, hashes and
byte lengths of the locked requirements, runtime modules and tracked
`data/` inputs (including the O-1 crosswalk, detail/reference files,
agency mapping, cost coverage and anchor calibration), and the exact nine
output paths and hashes. These are public source and output references;
do not store bucket names, roles, credentials, URLs signed for access,
account IDs or private receipts in it.

The DBDP-147 schema-1 recovery inventory is the initial 175-file source
gate: exact repo-relative path, byte size, SHA-256, submission FY and
ingest status. The initial historical registry binding (commit
`30ac86a4fbc9fe549970966d68b5034e81fa1fd2` and digest in the inventory)
is **not** the active registry digest after DBDP-154. Verify the canonical
legacy projection and exact reconstruction using the reviewed migration
checker. Pin the active registry bytes separately. The checker implements
the initial, rekey-only compatibility case; later legitimate registry
changes need new reviewed compatibility evidence rather than weakening
this check or silently rewriting the historical inventory. DBDP-173's
five recovered links are not part of the frozen v1 source gate.

### Profile selection (DBDP-179)

- **`frozen-175` (default, schema `odba/seam-contract/1`):** select
  the pre-registration release, with the exact 188-entry registry,
  175 required/physical files and its nine output fingerprints. Earlier
  v1 spec and receipt formats are unchanged. An expanded registry or
  extra source path fails this profile; it is not a fallback for v1.1.
- **`fy26-recovered-180` (schema `odba/seam-contract/1.1`):** select
  the reviewed registration release with the exact original 188-entry
  projection plus the five recovered FY26 registration entries (193
  total). One newly parsed SOCOM OP-5 receives the separate lineage
  `FY2026_SOCOM_OP-5.json`. The four other additions are overlap-skipped.
  All five physical paths are required, separately from the 176
  parsed/control-only mappings. Exactly 180 physical files must match
  their approved sizes and SHA-256. Both profiles reject the 13
  registry-only aggregates outside the original archive if staged.

Explicitly select the latter at pin time, after the reviewed registration
commit is available (pinning it before that commit fails):

```sh
python tools/seam_contract.py pin --repo /path/to/odba-checkout \
  --commit <full-registration-commit> --profile fy26-recovered-180 \
  --spec /external/release-180.json
```

The augmented spec contains the selected profile, registry and staged
counts, registration facts, plan-entry hash, exact approval-file hash,
and the approved path/size/digest and acquisition pin for each addition.
The contract uses the DBDP-154 rekey helper as the single definition of
the approved registration and derives those facts from the staged
inventory, plan and approval paths under the pinned release, not copies
from the trusted verifier checkout. The historical inventory SHA-256 and
projection cannot change. The existing approved registry-only aggregates
stay unstaged; a missing overlap-skipped new source is a failure. The
running engine cannot accept a third profile or extra output by inference.

For DBDP-173, the regression harness that runs the **registration head**
with only the original 175 inputs is distinct from a frozen v1 seam
verification: compare all nine regenerated files to the pre-registration
main `6d29c5e0207d4b78397696ecde0c48a6001406c8` pins (equivalent to
`7d7f6a4` for these artifacts). First run the unmodified registration
engine and registry, without the five files. Any delta stops for review;
do not assume parity or weaken the v1 profile. The separate actual
180-file replay on the reviewed registration commit must pass the
augmented profile and independently reconcile the intended new records
and unchanged original ones. The DBDP-179 synthetic fixture proves the
shape of the compatibility gate, not the actual 180-file rebuild.

AWS supplies local staging/output locations to its own wrapper. Extract
sources to a dedicated directory and verify them against the independently
pinned inventory using `tools/verify_source_archive.py`. Stage those exact
paths into the pinned checkout, with its tracked data and lock intact.
Do not fetch sources or change the tree during ETL. A separately pinned
DBDP-148 version-aware S3 receipt (see
`data/source_archive/s3_receipts.schema.json`) provides transport evidence
on the private side, not a substitute for file verification. The separate
version-aware receipts for the additional approved objects stay private.
The public
engine and verifier never need AWS access.

## Rebuild and receipt

Use a new virtual environment on the reference interpreter; the universal
lock was compiled for Python 3.10 compatibility but the same lock is used
here. Install wheels before the offline run:

```sh
python3.13 -m venv /external/venv
/external/venv/bin/python -m pip install --require-hashes --only-binary=:all: \
  -r /staged/odba/requirements.txt
```

Start with **no** files in staged `output/` (keep Git reference copies
outside that directory). The engine rebuild, from the staged root, is:
`python etl_budget.py && python query_budget.py`. The wrapper can run
that exact sequence with preflight and postflight using the verified
contract tool, without contacting GitHub or AWS:

```sh
/external/venv/bin/python /trusted/contract/tools/seam_contract.py run \
  --root /staged/odba --spec /external/release.json \
  --spec-sha256 <separately-reviewed-sha256> --receipt /external/result.json
```

The `preflight` and `verify-outputs` subcommands accept the same root/spec
arguments without a receipt, for independent consumers. The `run`
entrypoint verifies input hashes, requires clean output, runs both commands
in order, verifies the complete output set, bytes/hashes and consumption
schema/CSV headers, rechecks unchanged inputs, then exclusively creates
a PASS receipt outside the staging root. It records resolved package
versions, reference runtime, lock/registry/inventory pins and output
fingerprints. For the augmented profile, the receipt additionally records
the v1.1 schema, registration evidence/profile and verified staged count.
Failure leaves diagnostic logs and any partial artifacts
unpromoted; no PASS receipt. Use a new clean staging tree for another run.

Both profiles keep exactly the same nine **generated** paths (with pins
from their respective selected commit). DBDP-172's proposed companion is
a different seam review, not an extra output allowed here:

- `output/fact_budget_line_items.parquet`
- `output/ODBA_FY2027_Budget_Report.xlsx`
- `output/op5_o1_activity.csv`
- `output/op32_line_code.csv`
- `output/consumption/consumption_schema.json`
- `output/consumption/dim_agency.csv`
- `output/consumption/dim_budget_cycle.csv`
- `output/consumption/dim_program_hierarchy.csv`
- `output/consumption/fact_budget_long.csv`

The two companion CSVs are **outputs**, not inputs; checked-in copies are
reference artifacts only. Consumption meaning and grouping follow the
pinned schema (submission year and amount basis must not be added across
vintages). A required Windows or Power BI check remains a separate gate;
Linux byte parity is not a waiver. Fixture tests do not attest to the
full corpus or a native Windows replay.

## Changing or advancing the seam

Dot owns this public contract and offline tests; Claude independently
reviews the public change and owns the private pinned verification.
Merge the public contract first. Before any AWS pin advance, run the
offline checks against the selected public commit with fixtures, and
meet the full-corpus and platform gates that apply. A preview or successful
pin test is not authority to deploy. Private infrastructure and receipt
handling stay in the AWS repository.

Additive interface changes are minor versions; removing a field, changing
its meaning or changing a required path is breaking. Open a seam ticket,
agree both sides, expand the consumer/provider support, migrate the pin,
verify both paths, then retire the old interface. No unilateral pin bump,
live AWS change, deployment, trust change, or cost is authorized here.
