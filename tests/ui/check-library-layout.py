#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Render the production navigation/header on iPad and check their actual frames."""
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'output/ui-layout'
OUT.mkdir(parents=True, exist_ok=True)


def run(*args, **kwargs):
    print('+', ' '.join(args), flush=True)
    return subprocess.run(args, check=True, text=True, timeout=300, **kwargs)


def output(*args):
    return subprocess.check_output(args, text=True, timeout=180).strip()


def block(source, marker):
    start = source.index(marker)
    opening = source.index('{', start)
    depth = 1
    for index in range(opening + 1, len(source)):
        depth += (source[index] == '{') - (source[index] == '}')
        if depth == 0:
            return source[start:index + 1]
    raise AssertionError(marker)


def fixture(source):
    header = source[source.index('struct LibraryAppHeader:'):source.index('/// Whether JIT is available')]
    for identifier in ['app-identity-title', 'app-identity-build', 'app-identity']:
        marker = f'.accessibilityIdentifier("{identifier}")'
        header = header.replace(marker, marker + f'.background(Measure(id: "{identifier}"))')
    external = (ROOT / 'app/Madeira/ExternalStorageUI.swift').read_text(encoding='utf-8')
    types = header + '\n' + block(external, 'struct ExternalStorageIndicator: View')
    types += '\n' + block(source, 'private enum LibrarySettingsPage:')
    navigation = block(source, '@ToolbarContentBuilder private var libraryToolbar:')
    navigation += '\n' + block(source, '@ToolbarContentBuilder private var settingsToolbar:')
    for identifier in ['library-settings', 'library-sort', 'library-add', 'settings-done']:
        marker = f'.accessibilityIdentifier("{identifier}")'
        navigation = navigation.replace(marker, marker + f'.background(Measure(id: "{identifier}"))')
    for marker in ['private var navigation:', 'private var padNavigation:', 'private var phoneNavigation:',
                   '@ViewBuilder private var settingsSelection:', 'private var settings:',
                   'private func switchTab(to']:
        navigation += '\n' + block(source, marker)
    start = source.index('    private var settingsMenu: some View')
    end = source.index('        .onChange(of: settingsSearch)', start)
    navigation += '\n' + source[start:end] + '\n    }\n'
    template = (ROOT / 'tests/ui/LibraryLayoutFixture.swift').read_text(encoding='utf-8')
    return template.replace('// PRODUCTION_TYPES', types).replace('// PRODUCTION_NAVIGATION_ROOT', 'navigation') \
        .replace('// PRODUCTION_NAVIGATION', navigation)


def toolbar_control(report, identifier):
    snapshot = report['frames'][identifier]
    if snapshot['x'] >= 0 and snapshot['y'] >= 0:
        return snapshot
    # Native toolbar glyphs use offscreen SwiftUI snapshots. Measure the rendered
    # UIButton instead, matching its identifier or distinct intrinsic glyph size.
    buttons = report['buttons']
    matches = [button for button in buttons if button.get('identifier') == identifier]
    if not matches:
        matches = [button for button in buttons
                   if abs(button['frame']['width'] - snapshot['width']) <= 0.5
                   and abs(button['frame']['height'] - snapshot['height']) <= 0.5]
    assert len(matches) == 1, ('could not identify rendered toolbar control', identifier, snapshot, buttons)
    return matches[0]['frame']


def image_dimensions(path):
    details = output('sips', '-g', 'pixelWidth', '-g', 'pixelHeight', str(path))
    width = int(next(line.split(':')[1] for line in details.splitlines() if 'pixelWidth:' in line))
    height = int(next(line.split(':')[1] for line in details.splitlines() if 'pixelHeight:' in line))
    return width, height


def ensure_landscape_upright(path, report):
    width, height = image_dimensions(path)
    if width <= height:
        top = report.get('topFixed') or {}
        fixed = report.get('fixedScreen') or {}
        if fixed.get('width', 0) > 0 and top.get('x', -1) >= 0:
            angle = '90' if top['x'] < 20 else '270' if top['x'] > fixed['width'] - 20 else '90'
        else:
            angle = '90'
        run('sips', '-r', angle, str(path))
        width, height = image_dimensions(path)
    return width, height


def check(report, name):
    assert report['window']['width'] > report['window']['height'], (name, 'window is not landscape', report['window'])
    frames = report['frames']
    header = frames['app-identity']
    title = frames['app-identity-title']
    build = frames['app-identity-build']
    assert title['width'] >= 40, (name, 'title collapsed', title)
    assert build['width'] >= 100, (name, 'build collapsed', build)
    assert title['x'] >= 24 and build['x'] >= 24, (name, 'identity too close to window edge', title, build)
    assert header['height'] < 90, (name, 'header escaped toolbar height', header)
    for label, rect in [('title', title), ('build', build), ('header', header)]:
        assert rect['x'] >= 0 and rect['y'] >= report['safeTop'] - 1, (name, label, 'under status bar', rect)
        assert rect['x'] + rect['width'] <= report['window']['width'], (name, label, 'outside window', rect)
        assert rect['y'] >= header['y'] - 1, (name, label, 'above header', rect, header)
        assert rect['y'] + rect['height'] <= header['y'] + header['height'] + 1, (name, label, 'below header', rect, header)
    assert title['y'] + title['height'] <= build['y'] + 1, (name, 'title and build overlap', frames)
    assert any(header['y'] >= bar['y'] - 1 and
               header['y'] + header['height'] <= bar['y'] + bar['height'] + 1
               for bar in report['navigationBars']), (name, 'header is outside navigation bars', report)
    if name.startswith('library'):
        identifiers = ['library-settings', 'library-sort', 'library-add']
        controls = [toolbar_control(report, key) for key in identifiers]
        for identifier, rect in zip(identifiers, controls):
            intrinsic = frames[identifier]
            assert rect['width'] >= intrinsic['width'] - 0.5 and rect['height'] >= intrinsic['height'] - 0.5, (name, 'toolbar action collapsed', rect, intrinsic)
            assert min(rect['width'], rect['height']) >= 16, (name, 'toolbar glyph missing', rect)
            assert rect['x'] >= header['x'] + header['width'], (name, 'toolbar overlaps identity', rect, header)
            assert rect['x'] + rect['width'] <= report['window']['width'], (name, 'toolbar action outside window', rect)
            assert any(rect['y'] >= bar['y'] and rect['y'] + rect['height'] <= bar['y'] + bar['height']
                       for bar in report['navigationBars']), (name, 'action outside navigation bar', rect)
        assert all(left['x'] + left['width'] <= right['x'] + 1
                   for left, right in zip(controls, controls[1:])), (name, 'incorrect toolbar order', controls)
        centers = [rect['y'] + rect['height'] / 2 for rect in controls]
        assert max(centers) - min(centers) <= 4, (name, 'toolbar actions wrap', controls)
    else:
        assert frames['settings-done']['width'] >= 30, (name, 'return to library action missing', frames)


source = (ROOT / 'app/Madeira/Library.swift').read_text(encoding='utf-8')
swift = OUT / 'Fixture.swift'
swift.write_text(fixture(source), encoding='utf-8')
app = OUT / 'LibraryLayoutSmoke.app'
app.mkdir(exist_ok=True)
bundle = 'org.ideck.tests.library-layout'
info = dict(CFBundleIdentifier=bundle, CFBundleExecutable='LibraryLayoutSmoke', CFBundleName='iDeck',
            CFBundlePackageType='APPL', CFBundleVersion='311', CFBundleShortVersionString='1.0',
            IDeckSourceCommit=os.environ.get('GITHUB_SHA', 'abcdef0123456789'),
            MinimumOSVersion='17.0', UIDeviceFamily=[1, 2], UILaunchScreen={},
            UIRequiresFullScreen=True,
            UIApplicationSceneManifest={'UIApplicationSupportsMultipleScenes': False},
            UISupportedInterfaceOrientations=['UIInterfaceOrientationLandscapeLeft',
                                              'UIInterfaceOrientationLandscapeRight'])
info['UISupportedInterfaceOrientations~ipad'] = ['UIInterfaceOrientationLandscapeLeft',
                                                 'UIInterfaceOrientationLandscapeRight']
(app / 'Info.plist').write_bytes(plistlib.dumps(info))
sdk = output('xcrun', '--sdk', 'iphonesimulator', '--show-sdk-path')
run('xcrun', '--sdk', 'iphonesimulator', 'swiftc', '-parse-as-library', '-sdk', sdk,
    '-target', 'arm64-apple-ios17.0-simulator', '-module-cache-path', str(OUT / 'module-cache'),
    str(swift), '-o', str(app / 'LibraryLayoutSmoke'))
run('codesign', '--force', '--sign', '-', str(app))
def ipad_rank(name: str):
    is_11 = 'iPad Pro 11-inch' in name or 'iPad Pro (11-inch)' in name
    if not is_11:
        return None
    for rank, marker in enumerate(['M5', 'M4', 'M2', '4th', '3rd', '2nd', '5'], start=1):
        if marker in name:
            return 100 - rank
    return 50


runtimes = sorted(
    [item for item in json.loads(output('xcrun', 'simctl', 'list', 'runtimes', '--json'))['runtimes']
     if item.get('isAvailable') and item['name'].startswith('iOS')],
    key=lambda item: (tuple(int(part) for part in item['version'].split('.')),
                      len(item.get('supportedDeviceTypes', []))),
    reverse=True,
)
all_types = json.loads(output('xcrun', 'simctl', 'list', 'devicetypes', '--json'))['devicetypes']
available_devices = json.loads(output('xcrun', 'simctl', 'list', 'devices', 'available', '--json'))['devices']

runtime_item, device_type, existing_udid = None, None, None
for candidate in runtimes:
    candidates_for_runtime = []
    for dev in available_devices.get(candidate['identifier'], []):
        if dev.get('isAvailable', True):
            score = ipad_rank(dev.get('name', ''))
            if score is not None:
                candidates_for_runtime.append((score, dev))
    if candidates_for_runtime:
        candidates_for_runtime.sort(key=lambda pair: pair[0], reverse=True)
        chosen = candidates_for_runtime[0][1]
        runtime_item = candidate
        device_type = chosen.get('deviceTypeIdentifier', chosen['name'])
        existing_udid = chosen['udid']
        break

    supported = candidate.get('supportedDeviceTypes') or all_types
    ranked_types = []
    for dt in supported:
        score = ipad_rank(dt.get('name', ''))
        if score is not None:
            ranked_types.append((score, dt))
    if ranked_types:
        ranked_types.sort(key=lambda pair: pair[0], reverse=True)
        runtime_item = candidate
        device_type = ranked_types[0][1]['identifier']
        break

assert runtime_item is not None and device_type is not None, ('no compatible iPad Pro 11-inch runtime found', runtimes)
runtime = runtime_item['identifier']
created_device = existing_udid is None
if existing_udid is not None:
    device = existing_udid
    print(f"Reusing simulator runtime: {runtime_item['name']} ({runtime}), device: {device_type} ({device})", flush=True)
else:
    print(f"Creating simulator runtime: {runtime_item['name']} ({runtime}), device: {device_type}", flush=True)
    device = output('xcrun', 'simctl', 'create', 'iDeck UI Layout', device_type, runtime)
try:
    boot_proc = subprocess.run(['xcrun', 'simctl', 'boot', device], capture_output=True, text=True)
    if boot_proc.returncode != 0 and 'current state: Booted' not in (boot_proc.stderr or ''):
        raise subprocess.CalledProcessError(boot_proc.returncode, boot_proc.args, boot_proc.stdout, boot_proc.stderr)
    run('xcrun', 'simctl', 'bootstatus', device, '-b')
    try:
        subprocess.run(
            ['xcrun', 'simctl', 'status_bar', device, 'override', '--time', '12:10', '--batteryState', 'charged', '--batteryLevel', '100'],
            timeout=12,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print('Warning: simctl status_bar override timed out; continuing without status bar override', flush=True)
    run('xcrun', 'simctl', 'install', device, str(app))
    reports = {}
    for name, flags in [('library', []), ('settings', ['--settings']),
                        ('settings-collapsed', ['--settings', '--collapsed-sidebar']),
                        ('settings-round-trip', ['--settings', '--round-trip']),
                        ('library-round-trip', ['--round-trip'])]:
        subprocess.run(['xcrun', 'simctl', 'terminate', device, bundle], capture_output=True)
        container = Path(output('xcrun', 'simctl', 'get_app_container', device, bundle, 'data'))
        report_path = container / 'Documents/layout.json'
        report_path.unlink(missing_ok=True)
        run('xcrun', 'simctl', 'launch', device, bundle, *flags)
        for _ in range(60):
            if report_path.exists():
                break
            time.sleep(1)
        assert report_path.exists(), f'{name}: no layout report from simulator'
        report = json.loads(report_path.read_text())
        reports[name] = report
        shutil.copyfile(report_path, OUT / f'{name}.json')
        png_path = OUT / f'{name}.png'
        run('xcrun', 'simctl', 'io', device, 'screenshot', str(png_path))
        png_w, png_h = ensure_landscape_upright(png_path, report)
        assert png_w > png_h, (name, 'screenshot is not landscape', png_w, png_h)
    for name, report in reports.items():
        check(report, name)
    library = reports['library']['frames']['app-identity']
    for name in ['settings', 'settings-collapsed', 'settings-round-trip']:
        header = reports[name]['frames']['app-identity']
        assert abs(header['x'] - library['x']) <= 4, (name, 'header horizontal jump', library, header)
        assert abs(header['y'] - library['y']) <= 4, (name, 'header vertical jump', library, header)
    print('PASS: iPad landscape header alignment, Settings/Sort/Add order, return action, collapsed sidebar, and round trips')
finally:
    subprocess.run(['xcrun', 'simctl', 'shutdown', device], capture_output=True)
    if created_device:
        subprocess.run(['xcrun', 'simctl', 'delete', device], capture_output=True)
