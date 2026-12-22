#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Run CI release unit tests and host policy/regression checks in parallel."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]

HOST_CHECKS = [
    ('policy', 'tests/host/check-development-signing.py', ()),
    ('policy', 'tests/host/check-jit-ddi-download.py', ('--require-swift',)),
    ('policy', 'tests/host/check-jit-method.py', ()),
    ('policy', 'tests/host/check-jit-network.py', ('--require-swift',)),
    ('policy', 'tests/host/check-library-sections.py', ()),
    ('policy', 'tests/host/check-ideck.py', ()),
    ('policy', 'tests/host/check-config-catalog.py', ()),
    ('policy', 'tests/host/check-console-headless.py', ()),
    ('policy', 'tests/host/check-steam-crashhandler-settings.py', ()),
    ('policy', 'tests/host/check-steam-account-profile.py', ('--require-swift',)),
    ('policy', 'tests/host/check-app-menus.py', ('--require-swift',)),
    ('policy', 'tests/host/check-steam-offline-launch.py', ()),
    ('policy', 'tests/host/check-steam-cloud-launch.py', ('--require-swift',)),
    ('policy', 'tests/host/check-steam-cm-transport.py', ('--require-swift',)),
    ('policy', 'tests/host/check-child-launch-arguments.py', ('--require-swift',)),
    ('policy', 'tests/host/check-dotnet-gc.py', ()),
    ('policy', 'tests/host/check-launch-routing.py', ()),
    ('policy', 'tests/host/check-legacy-runtime.py', ('--require-swift',)),
    ('policy', 'tests/host/check-external-storage.py', ('--require-swift',)),
    ('policy', 'tests/host/check-download-recovery.py', ('--require-swift',)),
    ('policy', 'tests/host/check-steam-cdn.py', ('--require-swift',)),
    ('policy', 'tests/host/check-network-session-lifetime.py', ('--require-swift',)),
    ('policy', 'tests/host/check-steam-artwork.py', ('--require-swift',)),
    ('policy', 'tests/host/check-steam-games.py', ()),
    ('policy', 'tests/host/check-steam-updates.py', ('--require-swift',)),
    ('policy', 'tests/host/check-dock-contract.py', ()),
    ('policy', 'tests/host/check-syscall-bus-recovery.py', ('--require-native',)),
    ('policy', 'tests/host/check-dock-start-screen.py', ()),
    ('policy', 'tests/host/check-dock-installers.py', ('--require-swift',)),
    ('audio', 'tests/host/check-audio-period.py', ()),
    ('audio', 'tests/host/check-audio-downmix.py', ()),
    ('audio', 'tests/host/check-audio-wow64.py', ()),
    ('input', 'tests/host/check-hardware-input.py', ()),
    ('input', 'tests/host/check-mouse-buttons.py', ()),
    ('input', 'tests/host/check-input-queue.py', ()),
    ('policy', 'tests/host/check-media-d3d-probe.py', ()),
    ('policy', 'tests/host/check-aac-transform.py', ()),
    ('input', 'tests/host/check-crosshair-input.py', ()),
    ('input', 'tests/host/check-game-surface-routing.py', ()),
    ('input', 'tests/host/check-touch-gamepad.py', ()),
    ('input', 'tests/host/check-touch-mapped-input.py', ()),
    ('input', 'tests/host/check-gamepad.py', ()),
]

HEAVY_FIRST = {
    'tests/host/check-h264-transform.py': 0,
    'tests/host/check-config-catalog.py': 1,
    'tests/host/check-download-recovery.py': 2,
    'tests/host/check-external-storage.py': 3,
    'tests/release/test_shell_folder_view.py': 4,
    'tests/release/test_build_ipa_workflow.py': 5,
    'tests/host/check-jit-ddi-download.py': 6,
    'tests/host/check-steam-cdn.py': 7,
    'tests/host/check-steam-artwork.py': 8,
}


def priority(item):
    _, label, cmd = item
    if label in HEAVY_FIRST:
        return (0, HEAVY_FIRST[label], label)
    if '--require-swift' in cmd or '--require-native' in cmd:
        return (1, 0, label)
    return (2, 0, label)


def run_one(item):
    group, label, cmd = item
    start = time.monotonic()
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    elapsed = time.monotonic() - start
    return group, label, result.returncode, elapsed, result.stdout, result.stderr


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--with-h264', action='store_true',
                        help='Include tests/host/check-h264-transform.py')
    parser.add_argument('--release-only', action='store_true',
                        help='Run only tests/release/test_*.py')
    parser.add_argument('--jobs', type=int,
                        default=int(os.environ.get('JOBS') or os.cpu_count() or 8))
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')

    tasks = []
    if args.with_h264 and not args.release_only:
        tasks.append(('media', 'tests/host/check-h264-transform.py',
                      [sys.executable, '-B', 'tests/host/check-h264-transform.py']))

    for path in sorted((ROOT / 'tests/release').glob('test_*.py')):
        rel = f'tests/release/{path.name}'
        tasks.append(('release', rel,
                      [sys.executable, '-B', '-m', 'unittest', 'discover',
                       '-s', 'tests/release', '-p', path.name]))

    if not args.release_only:
        for group, script, flags in HOST_CHECKS:
            tasks.append((group, script, [sys.executable, '-B', script, *flags]))

    tasks.sort(key=priority)
    wall_start = time.monotonic()
    results = []
    with ThreadPoolExecutor(max_workers=min(args.jobs, len(tasks))) as pool:
        for res in pool.map(run_one, tasks):
            results.append(res)
            group, label, code, elapsed, _, _ = res
            status = 'PASS' if code == 0 else f'FAIL({code})'
            print(f'[{group}] {label}: {status} ({elapsed:.1f}s)', flush=True)

    wall = time.monotonic() - wall_start
    failures = [r for r in results if r[2] != 0]
    print(f'\nCompleted {len(results)} checks in {wall:.1f}s ({len(failures)} failed)', flush=True)
    for group, label, code, elapsed, stdout, stderr in failures:
        print(f'\n=== FAILED [{group}] {label} (exit {code}, {elapsed:.1f}s) ===', file=sys.stderr)
        if stdout:
            print(stdout, file=sys.stderr, end='' if stdout.endswith('\n') else '\n')
        if stderr:
            print(stderr, file=sys.stderr, end='' if stderr.endswith('\n') else '\n')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
