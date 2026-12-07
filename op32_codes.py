"""DBDP-141: FY26 DHP OP-32A metadata, separate from procurement codes."""
import csv
from pathlib import Path

SOURCE = "00-DHP_Vol_III_PB26.json"
FILENAME = "op32_line_code.csv"
FIELDS = ("record_id", "op32_line_code")


def read_codes(path, wide_rows):
    """Read the companion, or the legacy codes from a pre-migration snapshot.

    wide_rows is an iterable of (record_id, line_item_number) from SOURCE.
    A missing companion is normal only when the old wide codes are present
    (or SOURCE is absent). Refuse a mixed or incomplete checkout.
    """
    wide = dict(wide_rows)
    path = Path(path)
    if not path.exists():
        if any(not code for code in wide.values()):
            raise ValueError(f"Missing {path.name} for migrated {SOURCE}")
        return wide
    if any(wide.values()):
        raise ValueError(f"Companion cannot be paired with legacy {SOURCE} codes")
    codes = {}
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError(f"Unexpected schema in {path.name}")
        for row in reader:
            rid, code = (row[k] for k in FIELDS)
            if not rid or not code or rid in codes or None in row:
                raise ValueError(f"Invalid or duplicate key/code in {path.name}")
            codes[rid] = code
    if codes.keys() != wide.keys():
        raise ValueError(f"{path.name} does not cover exactly the {SOURCE} records")
    return codes
