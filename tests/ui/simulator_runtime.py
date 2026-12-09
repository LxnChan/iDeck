# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Wait for the hosted runner's shared simulator image service before booting."""
import json
import os
import subprocess
import time


def runtime_mounts_ready(images, mounted=os.path.ismount):
    """Wait for image migration to finish and for iOS images to mount.

    CoreSimulator shares its image daemon across platforms. Even an unrelated
    watchOS image being replaced can invalidate the iOS launch service.
    """
    if any(image.get('state') not in ('Ready', 'Unusable') for image in images.values()):
        return False
    ios_images = [image for image in images.values()
                  if image.get('platformIdentifier') == 'com.apple.platform.iphonesimulator'
                  and image.get('state') == 'Ready']
    # Other platforms can retain an unmounted Ready registration alongside a
    # mounted replacement after cleanup. They must not gate an iOS test.
    return bool(ios_images) and all(bool(image.get('mountPath')) and mounted(image['mountPath'])
                                    for image in ios_images)


def wait_for_runtime_mounts(out, timeout=180, stable_seconds=30):
    # Xcode 27 image cleanup can replace a mounted runtime after its first Ready
    # report. Wait for a stable snapshot before booting, rather than killing the
    # service while it is mounting images. See actions/runner-images#14946.
    deadline = time.monotonic() + timeout
    stable_since = None
    previous = None
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(['xcrun', 'simctl', 'runtime', 'list', '--json'],
                                    capture_output=True, text=True, check=True, timeout=10)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            print(f'Simulator runtime query failed; restarting the user simulator services: {exc}',
                  flush=True)
            subprocess.run(['killall', '-9', 'Simulator', 'com.apple.CoreSimulator.CoreSimulatorService',
                            'SimLaunchHost.arm64', 'launchd_sim'],
                           capture_output=True, text=True, check=False, timeout=10)
            stable_since = None
            previous = None
            time.sleep(min(5, max(0, deadline - time.monotonic())))
            continue
        (out / 'runtime-images.json').write_text(result.stdout, encoding='utf-8')
        images = json.loads(result.stdout)
        snapshot = sorted((key, item.get('state'), item.get('mountPath'))
                          for key, item in images.items())
        if snapshot != previous:
            print('Simulator runtime images:', snapshot, flush=True)
            stable_since = None
            previous = snapshot
        if runtime_mounts_ready(images):
            if stable_since is None:
                stable_since = time.monotonic()
            if time.monotonic() - stable_since >= stable_seconds:
                return
        else:
            stable_since = None
        time.sleep(5)
    raise TimeoutError('Simulator runtime images did not finish mounting')
