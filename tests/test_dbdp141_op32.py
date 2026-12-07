"""DBDP-141: current and legacy OP-32A metadata contracts."""
import tempfile
import unittest
from pathlib import Path

from op32_codes import FILENAME, read_codes


class TestOp32Codes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / FILENAME
        self.current = [("row-a", ""), ("row-b", "")]

    def write(self, rows):
        self.path.write_text("record_id,op32_line_code\n" + rows, encoding="utf-8")

    def test_legacy_without_companion(self):
        self.assertEqual(read_codes(self.path, [("row-a", "010")]), {"row-a": "010"})
        self.assertEqual(read_codes(self.path, []), {})

    def test_preserves_text_and_repeated_display_codes(self):
        self.write("row-a,010\nrow-b,010\n")
        self.assertEqual(read_codes(self.path, self.current), {"row-a": "010", "row-b": "010"})

    def test_missing_or_wrong_snapshot_is_loud(self):
        with self.assertRaisesRegex(ValueError, "Missing"):
            read_codes(self.path, self.current)
        self.write("row-a,010\nrow-c,010\n")
        with self.assertRaisesRegex(ValueError, "cover exactly"):
            read_codes(self.path, self.current)
        with self.assertRaisesRegex(ValueError, "legacy"):
            read_codes(self.path, [("row-a", "010")])

    def test_duplicate_or_blank_is_loud(self):
        for rows in ("row-a,010\nrow-a,011\n", "row-a,\n"):
            with self.subTest(rows=rows):
                self.write(rows)
                with self.assertRaisesRegex(ValueError, "Invalid or duplicate"):
                    read_codes(self.path, self.current)
