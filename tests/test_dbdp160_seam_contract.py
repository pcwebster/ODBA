"""Offline miniature source/output fixture; never evidence of full-corpus parity."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import seam_contract as seam

REPO = Path(__file__).resolve().parents[1]


class SeamTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "stage"
        self.root.mkdir()
        inv = json.loads((REPO / seam.INVENTORY).read_bytes())
        registry = json.loads((REPO / seam.REGISTRY).read_bytes())
        # This is the frozen v1 fixture, even after DBDP-173 lands. Only the
        # reviewed additions are projected out of the fixture (not the actual
        # verifier input); v1 preflight itself still rejects an augmented stage.
        registry, _ = seam.rekey.split_registered(
            registry, seam.rekey.expected_registrations())
        self.assertEqual(len(registry), 188)
        for row in inv["files"]:
            path = row["path"]
            content = path.encode()
            self.write(path, content)
            row.update(seam.fingerprint(content))
            registry[f'{row["budget_year"]}:{path}']["sha256"] = row["sha256"]
        inv["source_manifest_sha256"] = seam.digest(seam.rekey.dump(seam.rekey.legacy_projection(registry)))
        self.write(seam.INVENTORY, seam.encode(inv))
        self.write(seam.REGISTRY, seam.rekey.dump(registry))
        for path in seam.ENGINE_FILES:
            self.write(path, b"fixture")
        self.outputs = {path: b"fixture" for path in seam.OUTPUTS}
        self.schema = {"_schema": "fixture/schema/1", "tables": {}}
        for name in seam.OUTPUTS:
            if name.startswith("output/consumption/") and name.endswith(".csv"):
                self.schema["tables"][Path(name).name] = {"columns": {"id": "Text"}}
                self.outputs[name] = b"id\n001\n"
        self.outputs["output/consumption/consumption_schema.json"] = seam.encode(self.schema)
        self.spec = {
            "schema": seam.SCHEMA, "reference_python": seam.REFERENCE_PYTHON,
            "engine_commit": "a" * 40,
            "inventory_registry_commit": inv["source_manifest_commit"],
            "inventory_registry_sha256": inv["source_manifest_sha256"],
            "tracked_inputs": {p: seam.fingerprint((self.root / p).read_bytes())
                               for p in seam.ENGINE_FILES | {seam.INVENTORY, seam.REGISTRY}},
            "outputs": {p: seam.fingerprint(b) for p, b in self.outputs.items()},
            "consumption_schema": self.schema["_schema"],
        }
        self.first = inv["files"][0]["path"]

    def write(self, path, raw):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)

    def output_fixture(self):
        for path, content in self.outputs.items():
            self.write(path, content)

    def test_clean_preflight_and_exact_outputs(self):
        self.assertEqual(seam.verify_inputs(self.root, self.spec), 175)
        self.output_fixture()
        seam.verify_outputs(self.root, self.spec)
        seam.verify_inputs(self.root, self.spec, clean=False)

    def test_changed_input(self):
        self.write(self.first, b"x")
        with self.assertRaisesRegex(ValueError, "mismatch"):
            seam.verify_inputs(self.root, self.spec)

    def test_missing_input(self):
        (self.root / self.first).unlink()
        with self.assertRaisesRegex(ValueError, "source set mismatch"):
            seam.verify_inputs(self.root, self.spec)

    def test_extra_input(self):
        self.write("02_Procurement/extra.xml", b"x")
        with self.assertRaisesRegex(ValueError, "source set mismatch"):
            seam.verify_inputs(self.root, self.spec)

    def test_companion_is_not_input(self):
        self.write("output/op5_o1_activity.csv", b"x")
        with self.assertRaisesRegex(ValueError, "start empty"):
            seam.verify_inputs(self.root, self.spec)

    def test_historical_projection_fails_even_if_active_digest_repinned(self):
        raw = json.loads((self.root / seam.REGISTRY).read_bytes())
        row = next(iter(raw.values()))
        row["provenance_note"] += " changed"
        self.write(seam.REGISTRY, seam.rekey.dump(raw))
        self.spec["tracked_inputs"][seam.REGISTRY] = seam.fingerprint(seam.rekey.dump(raw))
        with self.assertRaisesRegex(ValueError, "legacy projection"):
            seam.verify_inputs(self.root, self.spec)

    def test_output_missing_extra_changed(self):
        self.output_fixture()
        p = self.root / "output/op32_line_code.csv"
        p.unlink()
        with self.assertRaisesRegex(ValueError, "output set mismatch"):
            seam.verify_outputs(self.root, self.spec)
        self.output_fixture()
        self.write("output/extra.csv", b"x")
        with self.assertRaisesRegex(ValueError, "output set mismatch"):
            seam.verify_outputs(self.root, self.spec)
        (self.root / "output/extra.csv").unlink()
        p.write_bytes(b"Fixture")
        with self.assertRaisesRegex(ValueError, "mismatch"):
            seam.verify_outputs(self.root, self.spec)

    def test_schema_mismatch_even_if_output_hashes_match(self):
        self.output_fixture()
        spec = copy.deepcopy(self.spec)
        spec["consumption_schema"] = "wrong"
        with self.assertRaisesRegex(ValueError, "schema mismatch"):
            seam.verify_outputs(self.root, spec)

    def test_bad_independent_spec_digest(self):
        path = self.root.parent / "spec.json"
        path.write_bytes(seam.encode(self.spec))
        with self.assertRaisesRegex(ValueError, "trusted pin"):
            seam.load_spec(path, "0" * 64)
        self.assertEqual(seam.load_spec(path, seam.digest(path.read_bytes())), self.spec)

    def test_failed_engine_no_receipt_and_no_query(self):
        import subprocess
        receipt = self.root.parent / "receipt.json"
        with patch.object(seam.platform, "system", return_value="Linux"), \
             patch.object(seam.platform, "python_implementation", return_value="CPython"), \
             patch.object(seam.platform, "python_version", return_value=seam.REFERENCE_PYTHON), \
             patch.object(seam.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "etl")) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                seam.run(self.root, self.spec, "a" * 64, receipt)
            self.assertEqual(run.call_count, 1)
            self.assertFalse(receipt.exists())
