"""Scan tracked production Python, not downloaded sources or test fixtures."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    tracked = subprocess.check_output(["git", "ls-files", "-z", "*.py"], cwd=ROOT)
    selected = [name for name in tracked.decode("utf-8").split("\0") if name
                and not name.startswith("tests/") and not Path(name).name.startswith("test_")]
    if not selected or any(not (ROOT / name).is_file() or (ROOT / name).is_symlink()
                           for name in selected):
        print("BLOCKED: missing tracked Python scan input", file=sys.stderr)
        return 1
    print(f"Bandit scans {len(selected)} tracked production Python files", flush=True)
    # Report every severity; no baseline, blanket suppression, --exit-zero,
    # or credentials. Findings make this visible informational check red.
    return subprocess.run([sys.executable, "-m", "bandit", *("./" + name for name in selected)],
                          cwd=ROOT, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
