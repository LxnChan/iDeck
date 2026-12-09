# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Exercise simulator image replacement without starting a macOS simulator."""
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('simulator_runtime', ROOT / 'tests/ui/simulator_runtime.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def image(state='Ready', path='/runtime/iOS', platform='iphonesimulator'):
    return {'state': state, 'mountPath': path,
            'platformIdentifier': f'com.apple.platform.{platform}'}


class SimulatorImageChecks(unittest.TestCase):
    def test_ready_image_and_unusable_duplicate_are_safe(self):
        self.assertTrue(runner.runtime_mounts_ready(
            {'active': image(), 'duplicate': image('Unusable', None)}, lambda path: True))

    def test_replacement_on_another_platform_prevents_boot(self):
        self.assertFalse(runner.runtime_mounts_ready(
            {'ios': image(), 'watchos': image('Copying', None, 'watchsimulator')}, lambda path: True))

    def test_stale_ready_registration_on_another_platform_does_not_block_ios(self):
        self.assertTrue(runner.runtime_mounts_ready({
            'ios': image(),
            'watchos': image(path='/unmounted/watchOS', platform='watchsimulator'),
        }, lambda path: path == '/runtime/iOS'))

    def test_ready_but_unmounted_or_empty_inventory_prevents_boot(self):
        self.assertFalse(runner.runtime_mounts_ready({'ios': image()}, lambda path: False))
        self.assertFalse(runner.runtime_mounts_ready({'ios': image(path=None)}, lambda path: True))
        self.assertFalse(runner.runtime_mounts_ready({}, lambda path: True))

    def run_wait(self, snapshots, *, timeout=60):
        elapsed = [0]
        remaining = iter(snapshots)
        last = snapshots[-1]

        def query(*args, **kwargs):
            return SimpleNamespace(stdout=json.dumps(next(remaining, last)))

        def advance(seconds):
            elapsed[0] += seconds

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(runner.subprocess, 'run', side_effect=query), \
                 patch.object(runner.time, 'monotonic', side_effect=lambda: elapsed[0]), \
                 patch.object(runner.time, 'sleep', side_effect=advance), \
                 patch.object(runner, 'runtime_mounts_ready', side_effect=lambda images:
                              all(i['state'] == 'Ready' for i in images.values())):
                runner.wait_for_runtime_mounts(Path(directory), timeout=timeout, stable_seconds=10)
            self.assertTrue((Path(directory) / 'runtime-images.json').is_file())
        return elapsed[0]

    def test_remount_resets_the_stability_window(self):
        self.assertEqual(self.run_wait([
            {'ios': image()}, {'ios': image('Copying', None)},
            {'replacement': image(path='/new-runtime/iOS')},
        ]), 20)

    def test_unfinished_mount_fails_instead_of_accepting_no_validation(self):
        with self.assertRaises(TimeoutError):
            self.run_wait([{'ios': image('Copying', None)}], timeout=15)

    def test_runtime_query_timeout_restarts_services_and_retries(self):
        elapsed = [0]
        calls = [0]
        restarted = []

        def query(args, **kwargs):
            if args[:4] == ['xcrun', 'simctl', 'runtime', 'list']:
                calls[0] += 1
                if calls[0] == 1:
                    raise runner.subprocess.TimeoutExpired(args, kwargs['timeout'])
                return SimpleNamespace(stdout=json.dumps({'ios': image()}))
            restarted.append(args)
            return SimpleNamespace(stdout='')

        def advance(seconds):
            elapsed[0] += seconds

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(runner.subprocess, 'run', side_effect=query), \
                 patch.object(runner.time, 'monotonic', side_effect=lambda: elapsed[0]), \
                 patch.object(runner.time, 'sleep', side_effect=advance), \
                 patch.object(runner, 'runtime_mounts_ready', return_value=True):
                runner.wait_for_runtime_mounts(Path(directory), timeout=60, stable_seconds=10)
        self.assertGreaterEqual(calls[0], 3)
        self.assertEqual(restarted, [['killall', '-9', 'Simulator',
                                     'com.apple.CoreSimulator.CoreSimulatorService',
                                     'SimLaunchHost.arm64', 'launchd_sim']])


if __name__ == '__main__':
    unittest.main()
