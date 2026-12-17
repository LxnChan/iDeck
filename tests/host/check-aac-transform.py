#!/usr/bin/env python3
"""Verify the elementary-stream AAC MFT wiring and AudioToolbox bridge."""
from pathlib import Path
import argparse

root = Path(__file__).resolve().parents[2]
aac_src = (root / 'build/ntdll-unix/wg_aac_transform_ios.c').read_text(encoding='utf-8')
unixlib_src = (root / 'build/ntdll-unix/winegstreamer_unixlib_ios.c').read_text(encoding='utf-8')

for needle in (
    'WAVE_FORMAT_MPEG_HEAAC',
    'WAVE_FORMAT_RAW_AAC1',
    'WAVE_FORMAT_MPEG_ADTS_AAC',
    'mav_apple_audio_backend.open',
    'mav_apple_audio_backend.decode',
    'mav_apple_audio_backend.flush',
    'mav_apple_audio_backend.close',
    'MF_E_TRANSFORM_NEED_MORE_INPUT',
    'WG_SAMPLE_FLAG_INCOMPLETE',
):
    assert needle in aac_src, f'missing {needle} in wg_aac_transform_ios.c'

for needle in (
    '#include "wg_aac_transform_ios.c"',
    'if (aac_is_input_tag(',
    'if (aac_get(handle)) return aac_destroy(',
    'if (aac_get(handle)) return aac_push(',
    'if (aac_get(handle)) return aac_read(',
    'if (aac_get(handle)) return aac_get_output_type(',
    'if (aac_get(handle)) return aac_set_output_type(',
    'struct wg_aac_transform *aac = aac_get(',
    'if (aac_get(*(wg_transform_t *)args)) return aac_reset(',
):
    assert needle in unixlib_src, f'missing {needle} in winegstreamer_unixlib_ios.c'

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--source-only', action='store_true')
parser.parse_args()
print('PASS: elementary-stream AAC MFT transform and AudioToolbox wiring verified')
