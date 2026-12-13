#!/usr/bin/env python3
"""Include FFmpeg 7.1.1's shared SEI cleanup in H.264-only builds."""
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
