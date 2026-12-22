# DBDP-109 source recovery inventory

`inventory.json` pins the 175 public-source files in the first recovery gate.
The exact paths match the verified PR #34 replay layout: PB27 folders are at the
root and PB26 is under `FY2026/`. It contains 88 PB26 parsed files, three PB26
controls, and 84 PB27 parsed files. The other 13 entries from the as-registered
manifest are not in the gate. O-1 and DD 1414 remain on their separate pins.
This is a local preflight, not proof that either provider has the full corpus.

The inventory was compared to `data/source_manifest.json` at its recorded
commit and to the retained replay bundle. DBDP-154 later re-keyed that
manifest by submission year plus path (`"<budget_year>:<path>"`, each entry
adding `path` and `source_file`). Its legacy projection
(`tools/dbdp154_rekey_manifest.py --check`) is still byte for byte the
registry this inventory pins, and each archived input's `path` here equals
its manifest `path`.
`inventory.sha256` duplicates the reviewed pin for portability. Obtain the
expected digest separately from the restored copy, from the reviewed Git commit
or a separate trusted recovery record. Do not trust a pin solely because it is
inside or beside the bundle being checked.

Restore into a dedicated empty source directory. Keep the inventory, digest
file, bundle, and receipts outside that directory. Install nothing and run
no ETL until this exit code is zero:

```sh
python tools/verify_source_archive.py --root restored_sources \
  --inventory data/source_archive/inventory.json \
  --expected-inventory-sha256 <independently-recorded-hex-digest>
```

The verifier checks exact path spelling, expected size, and SHA-256 in both
directions. Missing, extra, swapped or corrupt files fail. It rejects linked
files and directories. Do not modify the tree between verification and rebuild.
This directory verifier does not extract ZIPs or use an AWS client.

## S3 receipt sidecar contract (DBDP-148 populates it)

Use `s3_receipts.schema.json` for the separately versioned, verified index.
Its `inventory_sha256` identifies the inventory bytes. For each inventory row,
its digest is the key in `objects`; the value records the corresponding
`archive/sha256/<digest>` key, the verified S3 version ID, the independently
recomputed SHA-256 from that exact version, and verification time (UTC).
Beyond schema validation, the writer must require exact equality of the receipt
and inventory digest sets, and each key and recomputed digest must match the
index digest. Never infer version IDs or record an upload alone as verification.
No credentials, signed URLs, or account identifiers belong in this index.
This change does not publish a populated receipt or change the archive,
existing manifest, source originals, pipeline, or generated data.

## New sources at download (DBDP-149)

Sources registered after the 175-file gate are captured with
`tools/source_capture.py`, following `DBDP-149-capture-runbook.md`. A plan
under `capture_plans/` names each file's path and URL basis; the tool keeps
observed download evidence apart from that plan, archives create-only by
digest only the bytes named in a separate approval of exact path, SHA-256
and size, and writes a `capture_receipts.schema.json` receipt only after an
exact-version read-back of every approved file. It refuses any path in this inventory, so the
175-file gate never grows silently.
