"""Refresh the README command block from native help."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
START, END = "<!-- command-inventory:start -->", "<!-- command-inventory:end -->"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    help_text = subprocess.check_output(
        [sys.executable, "-m", "arkantranscripter.main", "--help"], cwd=ROOT, text=True,
        env={**os.environ, "COLUMNS": "88", "NO_COLOR": "1"},
    ).rstrip()
    readme = ROOT / "README.md"
    current = readme.read_text(encoding="utf-8")
    block = f"{START}\n```text\n{help_text}\n```\n{END}"
    updated, count = re.subn(re.escape(START) + r".*?" + re.escape(END),
                             lambda _: block, current, flags=re.DOTALL)
    if count != 1:
        parser.exit(1, "README must contain one command block.\n")
    if updated != current:
        if args.check:
            parser.exit(1, "README help is stale. Run scripts/command-inventory.py.\n")
        readme.write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    main()
