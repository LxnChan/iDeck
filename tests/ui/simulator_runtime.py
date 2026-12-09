# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Wait for the hosted runner's shared simulator image service before booting."""
import json
import os
import subprocess
import time


def runtime_mounts_ready(images, mounted=os.path.ismount):
    """Ignore unusable duplicates, but wait for every usable image to mount.

    CoreSimulator shares its image daemon across platforms. Even an unrelated
    watchOS image being replaced can invalidate the iOS launch service.
    """
    usable = [image for image in images.values() if image.get('state') != 'Unusable']
    return bool(usable) and all(
        image.get('state') == 'Ready'
        and bool(image.get('mountPath')) and mounted(image['mountPath'])
        for image in usable
    )


def wait_for_runtime_mounts(out, timeout=180, stable_seconds=30):
    # Xcode 27 image cleanup can replace a mounted runtime after its first Ready
    # report. Wait for a stable snapshot before booting, rather than killing the
    # service while it is mounting images. See actions/runner-images#14946.
    deadline = time.monotonic() + timeout
    stable_since = None
    previous = None
    while time.monotonic() < deadline:
        result = subprocess.run(['xcrun', 'simctl', 'runtime', 'list', '--json'],
                                capture_output=True, text=True, check=True, timeout=30)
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
