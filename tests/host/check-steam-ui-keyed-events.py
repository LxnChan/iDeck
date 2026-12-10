#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md.
"""Run shared keyed-event regressions, including ordinary application mode."""
from pathlib import Path
import runpy
import sys

tests = Path(__file__).resolve().parents[1] / "release"
sys.path.insert(0, str(tests))
runpy.run_path(str(tests / "test_keyed_events.py"), run_name="__main__")
