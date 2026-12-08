import copy
import hashlib
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import sys
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import source_archive_recovery as recovery


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.data = b"abc"
        self.digest = hashlib.sha256(self.data).hexdigest()
        (self.source / "file").write_bytes(self.data)
        self.expected = {"file": (self.digest, len(self.data))}
        self.pin = hashlib.sha256(b"inventory").hexdigest()
        self.inv = self.root / "inventory.json"
        self.inv.write_bytes(b"inventory")
        self.doc = {"schema_version": 1, "inventory_sha256": self.pin, "objects": {
            self.digest: {"key": recovery.key(self.digest), "version_id": "v1",
                          "verified_sha256": self.digest, "verified_at_utc": "2026-12-08T00:00:00Z"}}}

    def test_receipt_contract_and_negatives(self):
        recovery.check_receipt(self.doc, self.pin, self.expected)
        for field, bad in [("key", "wrong"), ("verified_sha256", "f" * 64),
                           ("version_id", "null"), ("verified_at_utc", "2026-13-08T00:00:00Z")]:
            with self.subTest(field=field):
                doc = copy.deepcopy(self.doc)
                doc["objects"][self.digest][field] = bad
                with self.assertRaises(ValueError):
                    recovery.check_receipt(doc, self.pin, self.expected)
        self.doc["objects"] = {}
        with self.assertRaisesRegex(ValueError, "digest set"):
            recovery.check_receipt(self.doc, self.pin, self.expected)

    def test_bundle_round_trip_and_reject_existing_dest(self):
        bundle = self.root / "test.zip"
        recovery.pack(self.source, self.expected, self.inv, self.pin, bundle)
        dest = self.root / "restore"
        recovery.unpack(bundle, recovery.sha256_file(bundle), dest, self.expected, self.pin)
        self.assertEqual((dest / "file").read_bytes(), self.data)
        with self.assertRaises(FileExistsError):
            recovery.unpack(bundle, recovery.sha256_file(bundle), dest, self.expected, self.pin)

    def test_bundle_wrong_pin_and_extra_member(self):
        bundle = self.root / "test.zip"
        recovery.pack(self.source, self.expected, self.inv, self.pin, bundle)
        dest = self.root / "restore"
        with self.assertRaisesRegex(ValueError, "bundle pin"):
            recovery.unpack(bundle, "f" * 64, dest, self.expected, self.pin)
        with ZipFile(bundle, "a") as z:
            z.writestr("../unexpected", "bad")
        with self.assertRaisesRegex(ValueError, "archive members"):
            recovery.unpack(bundle, recovery.sha256_file(bundle), dest, self.expected, self.pin)
        self.assertFalse(dest.exists())

    def test_sdk_role_guard_and_fixture_version(self):
        with patch.object(recovery.Aws, "call", return_value={
            "Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/admin"
        }):
            with self.assertRaisesRegex(ValueError, "intended archive role"):
                recovery.Aws("restore", "123456789012", "odba-archive-restore", "odba-source-archive-test")
        with self.assertRaisesRegex(ValueError, "named profile"):
            recovery.Aws("default", "123456789012", "odba-archive-restore", "odba-source-archive-test")
        mock = Mock()
        with self.assertRaisesRegex(ValueError, "wrong setup fixture"):
            recovery.deny_probe(mock, self.source / "file", self.digest, "fixture-v1")
        mock.put.assert_not_called()

    def test_conflict_is_not_access_denial(self):
        mock = Mock()
        mock.exact_current.return_value = "fixture-v1"
        for code in ("PreconditionFailed", "AccessDenied"):
            mock.put.side_effect = recovery.AwsError("put-object", code)
            with patch.object(Path, "stat", return_value=Mock(st_size=31)):
                if code == "AccessDenied":
                    recovery.deny_probe(mock, self.source / "file", self.digest, "fixture-v1")
                else:
                    with self.assertRaisesRegex(ValueError, "expected restore-role access denial"):
                        recovery.deny_probe(mock, self.source / "file", self.digest, "fixture-v1")

    def test_s3_exact_version_and_wrong_hash(self):
        owner = "123456789012"
        calls = []
        def stub(cmd, **kwargs):
            calls.append(cmd)
            if "get-caller-identity" in cmd:
                return subprocess.CompletedProcess(cmd, 0, '{"Account":"123456789012","Arn":"arn:aws:sts::123456789012:assumed-role/odba-archive-restore/test"}', "")
            self.assertEqual(cmd[cmd.index("--version-id")+1], "v1")
            self.assertEqual(cmd[cmd.index("--expected-bucket-owner")+1], owner)
            Path(cmd[cmd.index("--version-id")+2]).write_bytes(self.data)
            return subprocess.CompletedProcess(cmd, 0, '{"VersionId":"v1"}', "")
        with patch.object(recovery.subprocess, "run", side_effect=stub):
            reader = recovery.Aws("restore", owner, "odba-archive-restore", "odba-source-archive-test")
            known = recovery.check_receipt(self.doc, self.pin, self.expected)
            got = recovery.restore_s3(reader, self.expected, self.pin, self.root / "copy", known)
            self.assertEqual(got["objects"][self.digest]["verified_sha256"], self.digest)
            self.data = b"xyz"
            with self.assertRaisesRegex(ValueError, "checksum failed"):
                recovery.restore_s3(reader, self.expected, self.pin, self.root / "corrupt", known)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
