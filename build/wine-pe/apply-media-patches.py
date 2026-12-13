#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md.
"""Apply shared Media Foundation fixes without replacing unrelated Wine edits."""
from pathlib import Path
import subprocess
import sys


PATCHES = (
    (Path(__file__).resolve().with_name("video-d3d-nv12-probe.patch"), "H.264 D3D11 NV12 probe"),
)
WINE = PATCHES[0][0].parents[2] / "wine"


def apply(wine=WINE):
    for patch, description in PATCHES:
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
