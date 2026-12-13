#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Hash versioned runtime inputs, excluding generated build trees and assets."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]
GROUPS = {
    'dependency': ('build/gnutls-ios/', 'build/ffmpeg/', 'build/freetype-ios/'),
    'headers': ('tools/build/build-wine.sh', 'tools/build/setup-llvm-mingw.sh'),
    'windows': ('build/windows-runtime/', 'build/wine-pe/', 'build/wine-i386/',
                'build/faultrep/', 'build/wintypes-compat/',
                'build/fex-arm64ec/', 'build/fex-wow64/', 'build/fex-patches/',
                'build/fex-ios/apply-cpuid.sh', 'build/fex-ios/fex-cpuid-bmi-fma.patch',
                'build/dxmt-ios/build-pe.sh', 'build/dxmt-ios/xcode27-metal-atomic.patch',
                'build/dxmt-patches/', 'tools/build/build-windows-runtime.sh',
                'app/Madeira/arm64ec-windows/', 'app/Madeira/aarch64-windows/',
                'app/Madeira/i386-windows/'),
    'native': ('build/fex-ios/', 'build/fex-patches/', 'build/ntdll-unix/',
               'build/win32u-unix/', 'build/wineserver/', 'build/madsync/',
               'build/crypto-unix/', 'build/hidpad/', 'build/diagnostics/',
               'build/madeira_cfg.h', 'app/Madeira/SteamUIDiagnostics.h',
               'app/Madeira/Winios/WiniosGamepad.h', 'app/Madeira/Winios/WiniosPadEffects.h',
               'build/dxmt-ios/build.sh', 'build/dxmt-ios/xcode27-metal-atomic.patch',
               'build/dxmt-patches/',
               'build/madeira-d3d12/deps.sh', 'madeira-d3d12/src/',
               'madeira-d3d12/tests/native/msc_canary.mm',
               'madeira-d3d12/third_party/metal-shader-converter/',
               'tools/build/build-native-runtime.sh', 'tools/build/build-wine-unix.sh',
               'tools/build/build-llvm-ios.sh', 'tools/build/stage-metal-converter.sh',
               'tools/build/parallel-compile.py'),
    'native_fex': ('build/fex-ios/', 'build/fex-patches/'),
    'native_wine': ('build/ntdll-unix/', 'build/win32u-unix/', 'build/wineserver/',
                    'build/madsync/', 'build/crypto-unix/', 'build/hidpad/',
                    'build/diagnostics/', 'build/madeira_cfg.h',
                    'app/Madeira/SteamUIDiagnostics.h', 'app/Madeira/Winios/WiniosGamepad.h',
                    'app/Madeira/Winios/WiniosPadEffects.h', 'tools/build/build-wine-unix.sh',
                    'tools/build/parallel-compile.py'),
    'native_dxmt': ('build/dxmt-ios/build.sh', 'build/dxmt-ios/xcode27-metal-atomic.patch',
                    'build/dxmt-patches/', 'build/madeira-d3d12/deps.sh',
                    'madeira-d3d12/src/', 'madeira-d3d12/tests/native/msc_canary.mm',
                    'madeira-d3d12/third_party/metal-shader-converter/',
                    'tools/build/build-llvm-ios.sh', 'tools/build/stage-metal-converter.sh',
                    'tools/build/parallel-compile.py'),
}
PINS = {'dependency': (), 'headers': ('wine',),
        'windows': ('FEX', 'wine', 'dxmt'), 'native': ('FEX', 'wine', 'dxmt'),
        'native_fex': ('FEX',), 'native_wine': ('wine',), 'native_dxmt': ('dxmt',)}
SHARED = ('tools/build/build-wine.sh', 'tools/build/setup-llvm-mingw.sh')
SHADERS = ('tools/build/build-shader-headers.sh',)


def main():
    paths = subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '-z']).decode().split('\0')
    pins = {name: subprocess.check_output(
        ['git', '-C', str(ROOT), 'rev-parse', f'HEAD:{name}'], text=True).strip()
            for name in ('FEX', 'wine', 'dxmt')}
    results = {}
    for group, prefixes in GROUPS.items():
        inputs = {}
        for name in paths:
            shared = ((group in {'windows', 'native', 'native_wine'} and name.startswith(SHARED))
                      or (group in {'windows', 'native', 'native_dxmt'} and name.startswith(SHADERS))
                      or (group in {'dependency', 'native', 'native_wine'} and
                          (name.startswith(GROUPS['dependency']) or
                           name == 'tools/build/sync-gnutls-libs.sh')))
            # Build commands live in the versioned recipes above. Workflow
            # scheduling, reporting and artifact edits do not change binaries.
            if (name.startswith(prefixes) or shared) and not name.endswith('.md') and (ROOT / name).is_file():
                inputs[name] = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        payload = {'schema': 2, 'inputs': inputs,
                   'pins': {name: pins[name] for name in PINS[group]}}
        if group == 'windows':
            # The farm also contains externally owned D3D12/driver modules
            # staged from the selected companion IPA, not rebuilt by Wine.
            payload['companion_release'] = os.environ['RUNTIME_RELEASE_TAG']
        results[group] = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        output.write(''.join(f'{name}={value}\n' for name, value in results.items()))


if __name__ == '__main__':
    main()
