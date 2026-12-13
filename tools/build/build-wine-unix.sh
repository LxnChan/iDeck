#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
# Build Wine's iOS unix-side static libraries from the selected source pin.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
bash "$ROOT/build/ntdll-unix/build.sh"
bash "$ROOT/build/win32u-unix/build.sh"
WINE_REBUILD_ALL=1 bash "$ROOT/build/wineserver/build.sh"
