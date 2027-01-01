"""Independent file set validation for the DBDP-109 recovery gate."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from tools import dbdp154_rekey_manifest as rekey
from tools.verify_source_archive import load_inventory, main, verify_tree

REPO = Path(__file__).resolve().parents[1]
INVENTORY = REPO / "data/source_archive/inventory.json"


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.contents = {"nested/a.json": b"abc", "b.xml": b"xyz"}
        self.expected = {}
        for name, content in self.contents.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            self.expected[name] = (hashlib.sha256(content).hexdigest(), len(content))

    def test_exact_tree(self):
        self.assertEqual(verify_tree(self.root, self.expected), [])

    def test_missing(self):
        (self.root / "b.xml").unlink()
        self.assertEqual(verify_tree(self.root, self.expected), ["MISSING b.xml"])

    def test_extra(self):
        (self.root / "other.pdf").touch()
        self.assertEqual(verify_tree(self.root, self.expected), ["EXTRA other.pdf"])

    def test_swapped_equal_size_files(self):
        (self.root / "b.xml").write_bytes(self.contents["nested/a.json"])
        (self.root / "nested/a.json").write_bytes(self.contents["b.xml"])
        self.assertEqual(verify_tree(self.root, self.expected),
                         ["MISMATCH b.xml", "MISMATCH nested/a.json"])

    def test_corrupt_equal_size_file(self):
        (self.root / "nested/a.json").write_bytes(b"abC")
        self.assertEqual(verify_tree(self.root, self.expected), ["MISMATCH nested/a.json"])

    def test_wrong_location_is_missing_and_extra(self):
        (self.root / "b.xml").rename(self.root / "nested/b.xml")
        self.assertEqual(verify_tree(self.root, self.expected),
                         ["MISSING b.xml", "EXTRA nested/b.xml"])

    def test_symlink_rejected(self):
        try:
            (self.root / "link").symlink_to(self.root / "b.xml")
        except (OSError, NotImplementedError):
            self.skipTest("filesystem does not permit symlinks")
        with self.assertRaisesRegex(ValueError, "not an ordinary file"):
            verify_tree(self.root, self.expected)

    def test_actual_inventory_against_original_manifest(self):
        expected_digest = INVENTORY.with_suffix(".sha256").read_text().split()[0]
        inventory = load_inventory(INVENTORY, expected_digest)
        registered = (REPO / "data/source_manifest.json").read_bytes()
        # The archived manifest pin is for the Git LF version, not a CRLF checkout.
        registered = registered.replace(b"\r\n", b"\n")
        # DBDP-154: the registry is now keyed by year + path. Its legacy
        # projection (source_file keys, the two added fields dropped) must
        # still be the reviewed registry the inventory pins, byte for byte.
        # DBDP-173: the five approved FY26 additions are registered on top of
        # the re-key and sit outside this 175-file gate, which is unchanged.
        manifest, added = rekey.split_registered(json.loads(registered),
                                                 rekey.expected_registrations())
        self.assertEqual(len(added), 5)
        self.assertEqual(hashlib.sha256(rekey.dump(rekey.legacy_projection(manifest))).hexdigest(),
                         json.loads(INVENTORY.read_bytes())["source_manifest_sha256"])
        required = {v["path"]: v["sha256"] for v in manifest.values()
                    if v["ingest_status"] in {"parsed", "control-only"}}
        self.assertEqual(len(required), 175)
        self.assertEqual({k: v[0] for k, v in inventory.items()}, required)
        self.assertEqual(sum(size for _, size in inventory.values()), 214303117)
        self.assertFalse({v["path"] for v in added.values()} & set(inventory))

    def test_changed_pin_fails_cli(self):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            result = main(["--root", str(self.root), "--inventory", str(INVENTORY),
                           "--expected-inventory-sha256", "0" * 64])
        self.assertEqual(result, 1)
        self.assertNotIn("PASS", stdout.getvalue())
        self.assertIn("independent pin", stderr.getvalue())

    def test_invalid_portable_path_fails_even_with_matching_pin(self):
        bad = json.loads(INVENTORY.read_bytes())
        for value in ("../bad", "F:/bad", "bad\\part", "/bad"):
            with self.subTest(value=value):
                bad["files"][0]["path"] = value
                raw = json.dumps(bad).encode()
                path = self.root / "inventory.json"
                path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, "unsafe inventory path"):
                    load_inventory(path, hashlib.sha256(raw).hexdigest())


if __name__ == "__main__":
    unittest.main()
