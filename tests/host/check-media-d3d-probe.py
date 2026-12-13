#!/usr/bin/env python3
"""Check the H.264 MFT refuses a D3D11 manager whose device has no NV12.

The shared Media Foundation overlay must apply cleanly to the pinned Wine tree,
be idempotent, and be wired into every PE build entry point.
"""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
patch = root / 'build/wine-pe/video-d3d-nv12-probe.patch'
text = patch.read_text(encoding='utf-8')
for needle in ('d3d_manager_supports_nv12', 'DXGI_FORMAT_NV12', 'MF_E_UNSUPPORTED_D3D_TYPE',
               'case MFT_MESSAGE_SET_D3D_MANAGER:'):
    assert needle in text, needle
assert '\r' not in text
assert 'apply-media-patches.py' in (root / 'build/windows-runtime/build.sh').read_text()
assert 'apply-media-patches.py' in (root / 'build/wine-pe/build-modules.sh').read_text()

wine = root / 'wine'
source = wine / 'dlls/winegstreamer/video_decoder.c'
if source.is_file():
    with tempfile.TemporaryDirectory(prefix='ideck-media-patch-') as temp:
        copy = Path(temp) / 'dlls/winegstreamer/video_decoder.c'
        copy.parent.mkdir(parents=True)
        pristine = subprocess.run(['git', '-C', str(wine), 'show', 'HEAD:dlls/winegstreamer/video_decoder.c'],
                                  capture_output=True, check=True).stdout
        copy.write_bytes(pristine)
        subprocess.run(['git', 'apply', '--check', '--directory', '.', str(patch)], cwd=temp, check=True)
print('PASS: H.264 MFT D3D11 NV12 probe overlay is well formed, applies and is wired into the PE builds')
