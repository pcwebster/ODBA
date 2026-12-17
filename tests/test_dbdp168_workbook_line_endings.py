"""Check that the deterministic Excel export preserves worksheet XML across OSes."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import query_budget  # choose the standard-library writer before loading openpyxl
from et_xmlfile import incremental_tree
from openpyxl import Workbook, load_workbook


class WorkbookLineEndingTests(unittest.TestCase):
    def test_multiline_cells_retain_the_linux_worksheet_bytes(self):
        values = ("a\nb", "c\r\nd", "e\rf", "literal &#13;", "plain")
        sheet_part = "xl/worksheets/sheet1.xml"
        builtin_open = open

        def save(path, *, apply_fix, forced_newline=None):
            wb = Workbook()
            for value in values:
                wb.active.append([value])

            def open_with_newline(*args, **kwargs):
                return builtin_open(*args, **kwargs, newline=forced_newline)

            # Override only the actual worksheet writer's file open, not the
            # workbook ZIP or the cell values. None uses the OS default.
            with (
                patch.object(incremental_tree, "open", open_with_newline, create=True),
                patch.object(query_budget, "_WINDOWS_WORKSHEET_TEXT", apply_fix),
            ):
                query_budget.save_workbook_deterministic(wb, path, "2026-01-01")

        with tempfile.TemporaryDirectory() as tmp:
            lf, broken, fixed = (Path(tmp) / name for name in ("lf.xlsx", "broken.xlsx", "fixed.xlsx"))
            save(lf, apply_fix=False, forced_newline="\n")
            windows_newline = None if os.name == "nt" else "\r\n"
            save(broken, apply_fix=False, forced_newline=windows_newline)
            save(fixed, apply_fix=True, forced_newline=windows_newline)

            with zipfile.ZipFile(lf) as expected, zipfile.ZipFile(broken) as before:
                xml = expected.read(sheet_part)
                self.assertIn(b"a\nb", xml)
                self.assertIn(b"c\r\nd", xml)
                self.assertIn(b"e\rf", xml)
                self.assertEqual(expected.namelist(), before.namelist())
                self.assertEqual(
                    [name for name in expected.namelist() if expected.read(name) != before.read(name)],
                    [sheet_part],
                )
                self.assertEqual(before.read(sheet_part), xml.replace(b"\n", b"\r\n"))
            self.assertEqual(fixed.read_bytes(), lf.read_bytes())
            wb = load_workbook(fixed)
            try:
                # Excel's XML parser normalizes CR and CRLF on read, whereas
                # the byte assertions ensure the writer preserves each form.
                self.assertEqual([row[0] for row in wb.active.values],
                                 ["a\nb", "c\nd", "e\nf", values[3], values[4]])
            finally:
                wb.close()


if __name__ == "__main__":
    unittest.main()
