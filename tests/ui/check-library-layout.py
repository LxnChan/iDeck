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
from simulator_runtime import wait_for_runtime_mounts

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
    types += '\n' + block(source, 'private struct LibrarySettingsDetailMargins:')
    navigation = block(source, '@ToolbarContentBuilder private var libraryToolbar:')
    navigation += '\n' + block(source, '@ToolbarContentBuilder private var settingsToolbar:')
    for identifier in ['library-settings', 'library-sort', 'library-add', 'settings-done']:
        marker = f'.accessibilityIdentifier("{identifier}")'
        navigation = navigation.replace(marker, marker + f'.background(Measure(id: "{identifier}"))')
    for marker in ['private var navigation:', 'private var padNavigation:', 'private var phoneNavigation:',
                   '@ViewBuilder private var settingsSelection:', 'private var settings:',
                   'private func switchTab(to']:
        navigation += '\n' + block(source, marker)
    introduction = block(source, 'private func settingsIntroduction(')
    navigation += '\n' + introduction.replace('.padding(.vertical, 6)',
        '.padding(.vertical, 6).background(Measure(id: "settings-row-content"))')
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


def check_window_capture(path, report):
    width, height = image_dimensions(path)
    scale = report['captureScale']
    assert report['captureMethod'] == 'UIWindow.drawHierarchy', report
    assert abs(width - report['window']['width'] * scale) <= 1, (width, report)
    assert abs(height - report['window']['height'] * scale) <= 1, (height, report)
    return width, height


def check(report, name):
    assert report['window']['width'] > report['window']['height'], (name, 'window is not landscape', report['window'])
    frames = report['frames']
    for identifier in ['app-identity', 'app-identity-title', 'app-identity-build']:
        assert identifier in report['visibleFrames'], (name, 'identity missing from visible hierarchy', identifier, report)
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
        detail = report['visibleFrames']['settings-detail']
        section = report['visibleFrames']['settings-section']
        leading = section['x'] - detail['x']
        trailing = detail['x'] + detail['width'] - section['x'] - section['width']
        assert min(leading, trailing) >= 16, (name, 'settings section touches detail edge', leading, trailing)
        assert abs(leading - trailing) <= 2, (name, 'settings detail margins are asymmetric', leading, trailing)
        content = report['visibleFrames']['settings-row-content']
        assert content['x'] - section['x'] >= 12, (name, 'settings row lost leading padding', content, section)
        assert section['x'] + section['width'] - content['x'] - content['width'] >= 12, (name, 'settings row lost trailing padding', content, section)
        colors = report['settingsSectionColors']
        for edge in ['Leading', 'Trailing']:
            corner, outside = colors['top' + edge], colors['outside' + edge]
            inside = colors['inside' + edge]
            assert max(abs(a - b) for a, b in zip(corner, outside)) <= 6, (name, 'settings card corner is square or clipped', edge, colors)
            assert max(abs(a - b) for a, b in zip(inside, outside)) >= 8, (name, 'settings card background missing', edge, colors)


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


def safe_run(*args, timeout=15):
    try:
        return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout, check=False)
    except Exception as exc:
        print(f"safe_run {args} failed: {exc}", flush=True)
        return None


def reset_simulator_services():
    safe_run('xcrun', 'simctl', 'shutdown', 'all', timeout=15)
    safe_run('killall', '-9', 'Simulator', 'com.apple.CoreSimulator.CoreSimulatorService',
             'SimLaunchHost.arm64', 'launchd_sim', timeout=10)


def prepare_simulator_environment():
    developer_dir = Path(output('xcode-select', '-p'))
    print('Selected Xcode:', developer_dir, flush=True)
    subprocess.run(['xcodebuild', '-version'], check=False)
    first_launch = subprocess.run(['xcodebuild', '-checkFirstLaunchStatus'], capture_output=True, text=True)
    if first_launch.returncode != 0:
        print('Running xcodebuild -runFirstLaunch...', flush=True)
        safe_run('sudo', '-n', 'xcodebuild', '-runFirstLaunch', timeout=120)
    wait_for_runtime_mounts(OUT, stable_seconds=10)
    # Hosted images may boot their provisioned devices before runtime cleanup.
    # Retire those launch hosts only after image migration has settled.
    reset_simulator_services()
    wait_for_runtime_mounts(OUT, stable_seconds=5)


def log_simulator_diagnostics(device_udid: str):
    print(f'--- Simulator diagnostics for {device_udid} ---', flush=True)
    for name, args in [
        ('runtime-images', ['xcrun', 'simctl', 'runtime', 'list', '--json']),
        ('mounts', ['mount']),
        ('memory', ['vm_stat']),
        ('runtime-service', ['/usr/bin/log', 'show', '--last', '10m', '--style', 'compact',
                             '--predicate', 'process == "simdiskimaged" OR process == "cryptexd"']),
    ]:
        result = safe_run(*args, timeout=15)
        if result:
            (OUT / f'{name}-{device_udid}.log').write_text(result.stdout + result.stderr, encoding='utf-8')
    core_log = Path.home() / 'Library/Logs/CoreSimulator/CoreSimulator.log'
    if core_log.is_file():
        shutil.copyfile(core_log, OUT / f'CoreSimulator-{device_udid}.log')
    ps_proc = safe_run('ps', '-ax', '-o', 'pid,ppid,stat,etime,comm', timeout=10)
    if ps_proc and ps_proc.stdout:
        interesting = [
            line for line in ps_proc.stdout.splitlines()
            if any(k in line for k in ('CoreSimulator', 'Simulator', 'launchd_sim', 'installd', 'SpringBoard'))
        ]
        print('Simulator processes:\n' + ('\n'.join(interesting[:30]) or '<none>'), flush=True)
    spawn_proc = safe_run('xcrun', 'simctl', 'spawn', device_udid, 'launchctl', 'list', timeout=8)
    if spawn_proc and spawn_proc.stdout:
        lines = [line for line in spawn_proc.stdout.splitlines() if any(k in line for k in ('install', 'SpringBoard', 'backboard'))]
        print('Matching launchd_sim services:\n' + ('\n'.join(lines[:20]) or '<none>'), flush=True)


try:
    prepare_simulator_environment()
except Exception:
    log_simulator_diagnostics('startup')
    raise

runtimes = sorted(
    [item for item in json.loads(output('xcrun', 'simctl', 'list', 'runtimes', '--json'))['runtimes']
     if item.get('isAvailable') and item['name'].startswith('iOS')],
    # Exercise the general-release iPad runtime first; newer device-specific
    # runtimes remain fallbacks alongside newer general-purpose runtimes.
    key=lambda item: (item['version'] == '27.0',
                      tuple(int(part) for part in item['version'].split('.')),
                      len(item.get('supportedDeviceTypes', []))),
    reverse=True,
)
all_types = json.loads(output('xcrun', 'simctl', 'list', 'devicetypes', '--json'))['devicetypes']
available_devices = json.loads(output('xcrun', 'simctl', 'list', 'devices', 'available', '--json'))['devices']

print('Available iOS runtimes:', ', '.join(f"{r['name']} ({r['identifier']})" for r in runtimes), flush=True)

candidates = []
for runtime_item in runtimes:
    candidates_for_runtime = []
    for dev in available_devices.get(runtime_item['identifier'], []):
        if dev.get('isAvailable', True):
            score = ipad_rank(dev.get('name', ''))
            if score is not None:
                candidates_for_runtime.append((score, dev))
    candidates_for_runtime.sort(key=lambda pair: pair[0], reverse=True)
    if candidates_for_runtime:
        chosen = candidates_for_runtime[0][1]
        reuse_udid = chosen.get('udid') if chosen.get('state') == 'Shutdown' else None
        candidates.append((runtime_item, chosen.get('deviceTypeIdentifier', chosen['name']), reuse_udid))
        continue

    supported = runtime_item.get('supportedDeviceTypes') or all_types
    ranked_types = []
    for dt in supported:
        score = ipad_rank(dt.get('name', ''))
        if score is not None:
            ranked_types.append((score, dt))
    ranked_types.sort(key=lambda pair: pair[0], reverse=True)
    if ranked_types:
        candidates.append((runtime_item, ranked_types[0][1]['identifier'], None))

assert candidates, ('no compatible iPad Pro 11-inch runtime found', runtimes)

selected_reports = None
last_error = None
for runtime_item, device_type, existing_udid in candidates[:4]:
    runtime = runtime_item['identifier']
    created_device = existing_udid is None
    if existing_udid is not None:
        device = existing_udid
        print(f"Reusing simulator runtime: {runtime_item['name']} ({runtime}), device: {device_type} ({device})", flush=True)
    else:
        print(f"Creating simulator runtime: {runtime_item['name']} ({runtime}), device: {device_type}", flush=True)
        device = output('xcrun', 'simctl', 'create', 'iDeck UI Layout', device_type, runtime)

    try:
        boot_proc = subprocess.run(['xcrun', 'simctl', 'boot', device], capture_output=True, text=True, timeout=60)
        if boot_proc.returncode != 0 and not any(s in (boot_proc.stderr or '') for s in ('current state: Booted', 'current state: Booting')):
            raise subprocess.CalledProcessError(boot_proc.returncode, boot_proc.args, boot_proc.stdout, boot_proc.stderr)
        subprocess.run(['xcrun', 'simctl', 'bootstatus', device, '-b'], check=True, text=True, timeout=300)
        print(f'+ xcrun simctl install {device} {app}', flush=True)
        subprocess.run(['xcrun', 'simctl', 'install', device, str(app)], check=True, text=True, timeout=300)
        try:
            subprocess.run(
                ['xcrun', 'simctl', 'status_bar', device, 'override', '--time', '12:10', '--batteryState', 'charged', '--batteryLevel', '100'],
                timeout=8,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print('Warning: simctl status_bar override timed out; continuing without status bar override', flush=True)
        scenarios = [
            ('library', []),
            ('settings', ['--settings']),
            ('settings-diagnostics', ['--settings', '--diagnostics']),
            ('settings-collapsed', ['--settings', '--collapsed-sidebar']),
            ('settings-round-trip', ['--settings', '--round-trip']),
            ('library-round-trip', ['--round-trip']),
            ('settings-asymmetric', ['--settings', '--flush-leading']),
        ]
        container = Path(output('xcrun', 'simctl', 'get_app_container', device, bundle, 'data'))
        docs = container / 'Documents'
        done_marker = docs / 'all-scenarios-done.txt'
        done_marker.unlink(missing_ok=True)
        for name, _ in scenarios:
            (docs / f'{name}.json').unlink(missing_ok=True)
            (docs / f'{name}.png').unlink(missing_ok=True)
        run('xcrun', 'simctl', 'launch', device, bundle, '--all-scenarios')
        for _ in range(180):
            if done_marker.exists():
                break
            time.sleep(0.5)

        reports = {}
        fallback_needed = []
        for name, flags in scenarios:
            rpath = docs / f'{name}.json'
            cpath = docs / f'{name}.png'
            if not (done_marker.exists() and rpath.exists() and cpath.exists()):
                fallback_needed.append((name, flags))
                continue
            try:
                report = json.loads(rpath.read_text())
                shutil.copyfile(rpath, OUT / f'{name}.json')
                png_path = OUT / f'{name}.png'
                shutil.copyfile(cpath, png_path)
                png_w, png_h = check_window_capture(png_path, report)
                assert png_w > png_h, (name, 'screenshot is not landscape', png_w, png_h)
                check(report, name)
                reports[name] = report
            except Exception as batch_exc:
                print(f'Batch scenario {name} failed ({batch_exc}); retrying individually', flush=True)
                fallback_needed.append((name, flags))

        for name, flags in fallback_needed:
            safe_run('xcrun', 'simctl', 'terminate', device, bundle, timeout=15)
            report_path = docs / 'layout.json'
            report_path.unlink(missing_ok=True)
            capture_path = docs / 'layout.png'
            capture_path.unlink(missing_ok=True)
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
            shutil.copyfile(capture_path, png_path)
            png_w, png_h = check_window_capture(png_path, report)
            assert png_w > png_h, (name, 'screenshot is not landscape', png_w, png_h)
        selected_reports = reports
        break
    except Exception as exc:
        last_error = exc
        print(f"Simulator candidate {runtime_item['name']} ({device}) failed: {exc}", flush=True)
        log_simulator_diagnostics(device)
        reset_simulator_services()
        try:
            wait_for_runtime_mounts(OUT)
        except Exception as recovery_error:
            print(f'Simulator runtime recovery did not finish before the next candidate: {recovery_error}',
                  flush=True)
    finally:
        safe_run('xcrun', 'simctl', 'shutdown', device, timeout=15)
        safe_run('killall', '-9', 'Simulator', timeout=10)
        if created_device:
            safe_run('xcrun', 'simctl', 'delete', device, timeout=15)

assert selected_reports is not None, f'all simulator candidates failed; last error: {last_error}'
reports = selected_reports
for name, report in reports.items():
    check(report, name)
library = reports['library']['frames']['app-identity']
for name in ['settings', 'settings-collapsed', 'settings-round-trip']:
    header = reports[name]['frames']['app-identity']
    assert abs(header['x'] - library['x']) <= 4, (name, 'header horizontal jump', library, header)
    assert abs(header['y'] - library['y']) <= 4, (name, 'header vertical jump', library, header)
print('PASS: iPad landscape header alignment, Settings/Sort/Add order, return action, collapsed sidebar, and round trips')
