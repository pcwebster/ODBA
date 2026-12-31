"""DBDP-179: input-only seam extension. Synthetic bytes are not corpus proof."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import seam_contract as seam

REPO = Path(__file__).resolve().parents[1]


class ReviewedRegistration(unittest.TestCase):
    def test_real_pins_and_exact_dispositions(self):
        metadata = seam.registration_metadata(REPO, seam.FROZEN_INVENTORY_SHA256)
        self.assertEqual(metadata["profile"], seam.AUGMENTED_PROFILE)
        rows = metadata["registered_entries"]
        self.assertEqual(len(rows), 5)
        parsed = [r for r in rows.values() if r["ingest_status"] == "parsed"]
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["source_file"], "FY2026_SOCOM_OP-5.json")
        self.assertTrue(all(r["budget_year"] == 2026 for r in rows.values()))
        self.assertEqual(metadata["approvals"][0]["approval_sha256"],
                         "559bac919f1101f4a1bebc017702b812d6ea5f0fdbc84426c28abfb605e5afa4")
        self.assertEqual(metadata["approvals"][0]["plan_entries_sha256"],
                         "f6ecbf7db0cbea3b2080c105b6dd5d6f6742e5ecb35ddaf5ca571e3ce0c3a5e3")
        self.assertEqual(parsed[0]["sha256"],
                         "b764d43f252c4bfd2c5bc8aa48742c497f0241cfaaa557e8c76a6eea58723a56")
        self.assertEqual(parsed[0]["size_bytes"], 5092881)


class ProfileTests(unittest.TestCase):
    """Full shape, small deterministic contents; only test constants differ."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "stage"
        self.root.mkdir()
        inv = json.loads((REPO / seam.INVENTORY).read_bytes())
        self.base = json.loads((REPO / seam.REGISTRY).read_bytes())
        # The source manifest may later include the recovered registrations.
        # Keep this fixture tied to the original 188-entry historical projection.
        approved_paths = set(seam.rekey.REGISTRATIONS[0]["ingest_status"])
        self.base = {k: v for k, v in self.base.items() if v["path"] not in approved_paths}
        self.assertEqual(len(self.base), 188)
        for row in inv["files"]:
            path = row["path"]
            content = path.encode()
            self.write(path, content)
            row.update(seam.fingerprint(content))
            self.base[seam.rekey.manifest_key(row["budget_year"], path)]["sha256"] = row["sha256"]
        inv["source_manifest_sha256"] = seam.digest(seam.rekey.dump(
            seam.rekey.legacy_projection(self.base)))
        self.write(seam.INVENTORY, seam.encode(inv))
        self.write(seam.REGISTRY, seam.rekey.dump(self.base))
        self.write(seam.PLAN, (REPO / seam.PLAN).read_bytes())
        approval = json.loads((REPO / seam.APPROVAL).read_bytes())
        self.added_content = {}
        for row in approval["approved"]:
            content = ("new " + row["path"]).encode()
            self.added_content[row["path"]] = content
            row.update(seam.fingerprint(content))
        self.write(seam.APPROVAL, seam.encode(approval))
        rules = copy.deepcopy(seam.rekey.REGISTRATIONS)
        rules[0]["approval_sha256"] = seam.digest((self.root / seam.APPROVAL).read_bytes())
        inventory_sha = seam.digest((self.root / seam.INVENTORY).read_bytes())
        for patcher in (patch.object(seam, "FROZEN_INVENTORY_SHA256", inventory_sha),
                        patch.object(seam.rekey, "REGISTRATIONS", rules)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for path in seam.ENGINE_FILES:
            self.write(path, b"fixture")
        self.outputs = {path: b"fixture" for path in seam.OUTPUTS}
        schema = {"_schema": "fixture/schema/1", "tables": {}}
        for name in seam.OUTPUTS:
            if name.startswith("output/consumption/") and name.endswith(".csv"):
                schema["tables"][Path(name).name] = {"columns": {"id": "Text"}}
                self.outputs[name] = b"id\n001\n"
        self.outputs["output/consumption/consumption_schema.json"] = seam.encode(schema)
        self.frozen = {
            "schema": seam.SCHEMA, "reference_python": seam.REFERENCE_PYTHON,
            "engine_commit": "a" * 40,
            "inventory_registry_commit": inv["source_manifest_commit"],
            "inventory_registry_sha256": inv["source_manifest_sha256"],
            "tracked_inputs": {p: seam.fingerprint((self.root / p).read_bytes())
                               for p in seam.ENGINE_FILES | seam.REGISTRATION_INPUTS},
            "outputs": {p: seam.fingerprint(b) for p, b in self.outputs.items()},
            "consumption_schema": schema["_schema"],
        }
        self.metadata = seam.registration_metadata(self.root, inventory_sha)
        self.registration = copy.deepcopy(self.base)
        for key, row in self.metadata["registered_entries"].items():
            entry = {k: v for k, v in row.items() if k != "size_bytes"}
            entry["provenance_note"] = (f"operator-attested; {row['size_bytes']} bytes; "
                                        "approvals/fy2026-recovered-links.json")
            self.registration[key] = entry
        self.augmented = copy.deepcopy(self.frozen)
        self.augmented.update(schema=seam.SCHEMA_AUGMENTED, registration=self.metadata)
        self.augmented["tracked_inputs"][seam.REGISTRY] = seam.fingerprint(
            seam.rekey.dump(self.registration))
        self.parsed = next(r for r in self.metadata["registered_entries"].values()
                           if r["ingest_status"] == "parsed")
        self.skipped = next(r for r in self.metadata["registered_entries"].values()
                            if r["ingest_status"] == "overlap-skipped")
        self.registry_only = next(row["path"] for row in self.base.values()
                                  if row["ingest_status"] == "overlap-skipped")

    def write(self, name, raw):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    def stage_augmented(self):
        self.write(seam.REGISTRY, seam.rekey.dump(self.registration))
        for name, raw in self.added_content.items():
            self.write(name, raw)

    def stage_outputs(self):
        for name, raw in self.outputs.items():
            self.write(name, raw)

    def test_exact_175_and_exact_180_are_distinct_profiles(self):
        self.assertEqual(seam.verify_inputs(self.root, self.frozen), 175)
        self.write(self.parsed["path"], self.added_content[self.parsed["path"]])
        with self.assertRaisesRegex(ValueError, "source set mismatch"):
            seam.verify_inputs(self.root, self.frozen)
        self.stage_augmented()
        with self.assertRaises(ValueError):
            seam.verify_inputs(self.root, self.frozen)
        # Even repinning the active manifest cannot waive the v1 projection.
        strict = copy.deepcopy(self.frozen)
        strict["tracked_inputs"][seam.REGISTRY] = self.augmented["tracked_inputs"][seam.REGISTRY]
        with self.assertRaises(ValueError):
            seam.verify_inputs(self.root, strict)
        self.assertEqual(seam.verify_inputs(self.root, self.augmented), 180)
        self.stage_outputs()
        seam.verify_outputs(self.root, self.augmented)
        seam.verify_inputs(self.root, self.augmented, clean=False)

    def test_registry_only_aggregates_never_staged(self):
        self.write(self.registry_only, b"extra")
        with self.assertRaisesRegex(ValueError, "extra="):
            seam.verify_inputs(self.root, self.frozen)
        (self.root / self.registry_only).unlink()
        self.stage_augmented()
        self.write(self.registry_only, b"extra")
        with self.assertRaisesRegex(ValueError, "extra="):
            seam.verify_inputs(self.root, self.augmented)

    def test_skipped_physical_input_missing_or_changed_fails(self):
        self.stage_augmented()
        (self.root / self.skipped["path"]).unlink()
        with self.assertRaisesRegex(ValueError, "missing="):
            seam.verify_inputs(self.root, self.augmented)
        self.write(self.skipped["path"], b"tampered")
        with self.assertRaisesRegex(ValueError, "mismatch"):
            seam.verify_inputs(self.root, self.augmented)

    def test_same_basename_swap_or_symlink_fails(self):
        self.stage_augmented()
        old = next(r["path"] for r in self.base.values() if r["source_file"] == "SOCOM_OP-5.json")
        new = self.parsed["path"]
        old_bytes = (self.root / old).read_bytes()
        self.write(new, old_bytes)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            seam.verify_inputs(self.root, self.augmented)
        (self.root / new).unlink()
        (self.root / new).symlink_to(self.root / old)
        with self.assertRaisesRegex(ValueError, "ordinary file"):
            seam.verify_inputs(self.root, self.augmented)

    def test_extra_unapproved_file_fails(self):
        self.stage_augmented()
        self.write("FY2026/02_Procurement/unapproved.xml", b"extra")
        with self.assertRaisesRegex(ValueError, "extra="):
            seam.verify_inputs(self.root, self.augmented)

    def test_replaced_staged_plan_and_approval_cannot_be_repinned(self):
        self.stage_augmented()
        for path, mutate in [
            (seam.PLAN, lambda d: d["entries"][0].update(url="https://example.org/wrong")),
            (seam.APPROVAL, lambda d: d["approved"][0].update(acquisition_sha256="1" * 64)),
        ]:
            with self.subTest(path=path):
                original = (self.root / path).read_bytes()
                doc = json.loads(original)
                mutate(doc)
                self.write(path, seam.encode(doc))
                spec = copy.deepcopy(self.augmented)
                spec["tracked_inputs"][path] = seam.fingerprint(seam.encode(doc))
                with self.assertRaisesRegex(ValueError, "pinned"):
                    seam.verify_inputs(self.root, spec)
                self.write(path, original)
        # A valid synthetic staged approval differs from the verifier's real
        # approval, proving that its checkout is not used instead.
        self.assertNotEqual((self.root / seam.APPROVAL).read_bytes(),
                            (REPO / seam.APPROVAL).read_bytes())
        self.assertEqual(seam.verify_inputs(self.root, self.augmented), 180)

    def test_mutated_registry_rejected_even_after_repin(self):
        self.stage_augmented()
        key = seam.rekey.manifest_key(self.parsed["budget_year"], self.parsed["path"])
        for field, value in [("source_file", "SOCOM_OP-5.json"), ("budget_year", 2027),
                             ("ingest_status", "overlap-skipped"), ("acquisition_date", "2026-01-01"),
                             ("sha256", "0" * 64), ("path", "../wrong")]:
            with self.subTest(field=field):
                doc = copy.deepcopy(self.registration)
                doc[key][field] = value
                raw = seam.rekey.dump(doc)
                self.write(seam.REGISTRY, raw)
                spec = copy.deepcopy(self.augmented)
                spec["tracked_inputs"][seam.REGISTRY] = seam.fingerprint(raw)
                with self.assertRaises(ValueError):
                    seam.verify_inputs(self.root, spec)
        self.write(seam.REGISTRY, seam.rekey.dump(self.registration))

    def test_no_pass_receipt_for_preflight_failure(self):
        self.stage_augmented()
        (self.root / self.skipped["path"]).unlink()
        receipt = self.root.parent / "result.json"
        with patch.object(seam.platform, "system", return_value="Linux"), \
             patch.object(seam.platform, "python_implementation", return_value="CPython"), \
             patch.object(seam.platform, "python_version", return_value=seam.REFERENCE_PYTHON), \
             patch.object(seam.subprocess, "run") as invoke:
            with self.assertRaises(ValueError):
                seam.run(self.root, self.augmented, "a" * 64, receipt)
            invoke.assert_not_called()
        self.assertFalse(receipt.exists())

    def test_receipt_records_augmented_profile_only_after_outputs_and_recheck(self):
        self.stage_augmented()
        receipt = self.root.parent / "result.json"

        def fake_engine(argv, **kwargs):
            if argv[-1] == "query_budget.py":
                self.stage_outputs()

        with patch.object(seam.platform, "system", return_value="Linux"), \
             patch.object(seam.platform, "python_implementation", return_value="CPython"), \
             patch.object(seam.platform, "python_version", return_value=seam.REFERENCE_PYTHON), \
             patch.object(seam.platform, "platform", return_value="fixture"), \
             patch.object(seam.subprocess, "run", side_effect=fake_engine) as invoke:
            seam.run(self.root, self.augmented, "a" * 64, receipt)
            self.assertEqual(invoke.call_count, 2)
        result = json.loads(receipt.read_bytes())
        self.assertEqual(result["registration"], self.metadata)
        self.assertEqual(result["staged_source_count"], 180)
        self.assertEqual(result["outputs"], self.augmented["outputs"])

    def test_postflight_mutation_cannot_write_pass_receipt(self):
        self.stage_augmented()
        receipt = self.root.parent / "result.json"

        def fake_engine(argv, **kwargs):
            if argv[-1] == "query_budget.py":
                self.stage_outputs()
                self.write(self.skipped["path"], b"changed during run")

        with patch.object(seam.platform, "system", return_value="Linux"), \
             patch.object(seam.platform, "python_implementation", return_value="CPython"), \
             patch.object(seam.platform, "python_version", return_value=seam.REFERENCE_PYTHON), \
             patch.object(seam.subprocess, "run", side_effect=fake_engine):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                seam.run(self.root, self.augmented, "a" * 64, receipt)
        self.assertFalse(receipt.exists())

    def test_pin_from_git_objects_and_load_independent_digest(self):
        self.stage_augmented()
        self.stage_outputs()
        # Commit only synthetic tracked files, not the actual source stage.
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), *args],
                                           stderr=subprocess.DEVNULL).decode().strip()
        git("init", "-q")
        git("add", "--", *sorted(seam.ENGINE_FILES | seam.REGISTRATION_INPUTS | seam.OUTPUTS))
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "synthetic profile")
        sha = git("rev-parse", "HEAD")
        spec = seam.make_spec(self.root, sha, seam.AUGMENTED_PROFILE)
        self.assertEqual(spec["registration"], self.metadata)
        self.assertEqual(spec["outputs"], self.augmented["outputs"])
        # Alter the working tree; pinning the same immutable Git objects is stable.
        self.write(seam.APPROVAL, b"not the Git object")
        self.assertEqual(seam.make_spec(self.root, sha, seam.AUGMENTED_PROFILE), spec)
        path = self.root.parent / "spec.json"
        path.write_bytes(seam.encode(spec))
        self.assertEqual(seam.load_spec(path, seam.digest(path.read_bytes())), spec)
        with self.assertRaisesRegex(ValueError, "trusted pin"):
            seam.load_spec(path, "0" * 64)


if __name__ == "__main__":
    unittest.main()
