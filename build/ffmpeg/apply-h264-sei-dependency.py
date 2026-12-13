#!/usr/bin/env python3
"""Apply the minimal H.264 dependency and ARM weighted B-frame fixes.

The second replacement is upstream FFmpeg commit
9ddab572c0bae2cbde7f15f2c56911e8a48dea3b (ticket 11357).
See h264-arm-bipred.patch for its original attribution and commit message.
"""
from pathlib import Path
import sys

makefile = Path(sys.argv[1]) / 'libavcodec/Makefile'
source = makefile.read_text()
before = 'OBJS-$(CONFIG_H264_SEI)                += h264_sei.o h2645_sei.o'
after = before + ' aom_film_grain.o'
if after in source:
    pass
elif source.count(before) == 1:
    makefile.write_text(source.replace(before, after))
else:
    raise SystemExit('Unexpected FFmpeg H.264 SEI object rule')

decoder = Path(sys.argv[1]) / 'libavcodec/h264_mb.c'
source = decoder.read_text()
before = 'uint8_t *tmp_cr = sl->bipred_scratchpad + (16 << pixel_shift);'
after = 'uint8_t *tmp_cr = sl->bipred_scratchpad + (8 << pixel_shift + (chroma_idc == 3));'
if after in source:
    pass
elif source.count(before) == 1:
    decoder.write_text(source.replace(before, after))
else:
    raise SystemExit('Unexpected FFmpeg H.264 weighted chroma scratch layout')
