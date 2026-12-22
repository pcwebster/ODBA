# ODBA engine / AWS seam contract v1.0

DBDP-160: Peter approved the interface in Jira c11153; Claude agreed in
c11143 and confirmed the generated-output correction in c11154. This is
an offline, account-agnostic contract, not deployment authority.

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
five recovered links are not part of this source gate.

AWS supplies local staging/output locations to its own wrapper. Extract
sources to a dedicated directory and verify them against the independently
pinned inventory using `tools/verify_source_archive.py`. Stage those exact
paths into the pinned checkout, with its tracked data and lock intact.
Do not fetch sources or change the tree during ETL. A separately pinned
DBDP-148 version-aware S3 receipt (see
`data/source_archive/s3_receipts.schema.json`) provides transport evidence
on the private side, not a substitute for file verification. The public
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
fingerprints. Failure leaves diagnostic logs and any partial artifacts
unpromoted; no PASS receipt. Use a new clean staging tree for another run.

All nine **generated** files:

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
