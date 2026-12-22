# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Exercise layout evidence and simulator recovery without a macOS simulator."""
import ast
from copy import deepcopy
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


class LayoutEvidenceChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = (ROOT / 'tests/ui/check-library-layout.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {'check', 'toolbar_control', 'check_window_capture'}]
        cls.checks = {}
        exec(compile(ast.Module(body=functions, type_ignores=[]), '<layout checks>', 'exec'), cls.checks)

    def report(self):
        def rect(x, y, width, height):
            return dict(x=x, y=y, width=width, height=height)
        identity = {'app-identity': rect(14, 34, 150, 42),
                    'app-identity-title': rect(26, 35, 58, 26),
                    'app-identity-build': rect(26, 62, 109, 14)}
        detail = {'settings-detail': rect(340, 90, 870, 744),
                  'settings-section': rect(360, 110, 830, 84),
                  'settings-row-content': rect(380, 122, 790, 60)}
        return dict(window=rect(0, 0, 1210, 834), safeTop=32,
                    frames={**identity, **detail, 'settings-done': rect(1140, 36, 56, 36)},
                    visibleFrames=deepcopy({**identity, **detail}),
                    navigationBars=[rect(0, 32, 1210, 54)], buttons=[],
                    captureScale=2, captureMethod='UIWindow.drawHierarchy',
                    settingsSectionColors={
                        'topLeading': [242, 242, 247], 'topTrailing': [242, 242, 247],
                        'outsideLeading': [242, 242, 247], 'outsideTrailing': [242, 242, 247],
                        'insideLeading': [255, 255, 255], 'insideTrailing': [255, 255, 255]})

    def test_visible_settings_header_passes(self):
        self.checks['check'](self.report(), 'settings-collapsed')

    def test_detail_flush_with_sidebar_fails(self):
        report = self.report()
        report['visibleFrames']['settings-section'].update(x=340, width=850)
        with self.assertRaisesRegex(AssertionError, 'touches detail edge'):
            self.checks['check'](report, 'settings')

    def test_unequal_detail_margins_fail(self):
        report = self.report()
        report['visibleFrames']['settings-section'].update(width=810)
        with self.assertRaisesRegex(AssertionError, 'asymmetric'):
            self.checks['check'](report, 'settings')

    def test_outer_padding_cannot_hide_square_cards(self):
        report = self.report()
        report['settingsSectionColors']['topLeading'] = [255, 255, 255]
        with self.assertRaisesRegex(AssertionError, 'corner is square or clipped'):
            self.checks['check'](report, 'settings')

    def test_missing_row_padding_fails(self):
        report = self.report()
        report['visibleFrames']['settings-row-content'].update(x=360)
        with self.assertRaisesRegex(AssertionError, 'lost leading padding'):
            self.checks['check'](report, 'settings')

    def test_stale_frames_cannot_replace_a_missing_header(self):
        report = self.report()
        report['visibleFrames'] = {}
        with self.assertRaisesRegex(AssertionError, 'identity missing from visible hierarchy'):
            self.checks['check'](report, 'settings-collapsed')

    def test_capture_must_match_the_landscape_window(self):
        with patch.dict(self.checks, image_dimensions=lambda path: (2420, 1668)):
            self.assertEqual(self.checks['check_window_capture']('capture.png', self.report()), (2420, 1668))
        with patch.dict(self.checks, image_dimensions=lambda path: (1668, 2420)):
            with self.assertRaises(AssertionError):
                self.checks['check_window_capture']('capture.png', self.report())

    def test_fixture_extracts_settings_margin_probe_and_asymmetric_scenario(self):
        source = (ROOT / 'tests/ui/check-library-layout.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        funcs = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {'block', 'fixture'}]
        namespace = {'ROOT': ROOT}
        exec(compile(ast.Module(body=funcs, type_ignores=[]), '<layout fixture>', 'exec'), namespace)
        library = (ROOT / 'app/Madeira/Library.swift').read_text(encoding='utf-8')
        fixture_swift = namespace['fixture'](library)
        self.assertIn('DetailMarginProbe', fixture_swift)
        self.assertIn('computeAdjustment(', fixture_swift)
        self.assertIn('settings-asymmetric', fixture_swift)
        self.assertIn("'settings-asymmetric'", source)
        self.assertNotIn('LogStore', fixture_swift)
        self.assertNotIn('oneDisplaceSecondary', fixture_swift)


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
