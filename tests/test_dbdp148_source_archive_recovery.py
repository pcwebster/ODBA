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

    def test_real_aws_cli_error_text(self):
        import base64
        def call(cmd, **kwargs):
            if "get-caller-identity" in cmd:
                role = "odba-archive-uploader" if "writer" in cmd else "odba-archive-restore"
                return subprocess.CompletedProcess(cmd, 0,
                    '{"Account":"123456789012","Arn":"arn:aws:sts::123456789012:assumed-role/' + role + '/test"}', "")
            self.assertIn("--if-none-match", cmd)
            key = cmd[cmd.index("--key") + 1]
            profile = cmd[cmd.index("--profile") + 1]
            if profile == "reader":
                code, msg = "AccessDenied", "User is not authorized to perform: s3:PutObject"
            elif key not in self.written:
                self.written.add(key)
                return subprocess.CompletedProcess(cmd, 0, '{"VersionId":"v1","ChecksumSHA256":"' +
                    base64.b64encode(bytes.fromhex(self.digest)).decode("ascii") + '"}', "")
            else:
                code, msg = "PreconditionFailed", "At least one precondition failed"
            prefix = "aws: [ERROR]: " if code == "PreconditionFailed" else ""
            return subprocess.CompletedProcess(cmd, 254, "",
                f"\n{prefix}An error occurred ({code}) when calling the PutObject operation: {msg}\n")
        self.written = set()
        with patch.object(recovery.subprocess, "run", side_effect=call):
            writer = recovery.Aws("writer", "123456789012", "odba-archive-uploader", "odba-source-archive-test")
            reader = recovery.Aws("reader", "123456789012", "odba-archive-restore", "odba-source-archive-test")
            with self.assertRaises(recovery.AwsError) as err:
                reader.put(self.digest, self.source / "file")
            self.assertEqual(err.exception.code, "AccessDenied")
            recovery.upload(writer, self.expected, self.source)
            with self.assertRaises(recovery.AwsError) as err:
                writer.put(self.digest, self.source / "file")
            self.assertEqual(err.exception.code, "PreconditionFailed")
            recovery.upload(writer, self.expected, self.source)

    def test_stage_only_pinned_paths_and_reject_wrong_source(self):
        fy26 = self.root / "snapshot"
        fy26.mkdir()
        (fy26 / "prior").write_bytes(b"old")
        (self.source / "extra").write_bytes(b"do not copy")
        expected = dict(self.expected, **{"FY2026/prior": (hashlib.sha256(b"old").hexdigest(), 3)})
        dest = self.root / "staged"
        recovery.stage_sources(self.source, fy26, dest, expected)
        self.assertEqual(set(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()), set(expected))
        (fy26 / "prior").write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "original hash mismatch"):
            recovery.stage_sources(self.source, fy26, self.root / "wrong", expected)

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
