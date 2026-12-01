#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md.
"""Apply shared console fixes without replacing unrelated Wine working-tree edits."""
from pathlib import Path
import subprocess
import sys


PATCH = Path(__file__).resolve().with_name("console-cell-width.patch")
VT_PATCH = Path(__file__).resolve().with_name("console-vt-processing.patch")
WINE = PATCH.parents[2] / "wine"


def apply(wine=WINE):
    for patch, description in ((PATCH, "console cell-width"), (VT_PATCH, "console VT processing")):
        command = ["git", "-C", str(wine), "apply"]
        if subprocess.run(command + ["--reverse", "--check", str(patch)],
                          capture_output=True).returncode == 0:
            print(f"Shared {description} overlay already applied")
            continue
        subprocess.run(command + ["--check", str(patch)], check=True)
        subprocess.run(command + [str(patch)], check=True)
        print(f"Applied shared {description} overlay")


if __name__ == "__main__":
    apply(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else WINE)
