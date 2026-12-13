# Generated H.264 fixtures

These streams contain generated red pictures, without game assets. FFmpeg's
lavfi color source and libx264 generated them. The encoder is not shipped.

```sh
ffmpeg -f lavfi -i color=c=red:s=32x18:r=5:d=1.2 -c:v libx264 -profile:v main -bf 2 -x264-params aud=1:repeat-headers=1:keyint=10:b-adapt=0 red.mp4
ffmpeg -i red.mp4 -c copy -bsf:v h264_mp4toannexb -f h264 red-32x18.h264
ffmpeg -f lavfi -i color=c=red:s=48x32:r=5:d=0.2 -c:v libx264 -profile:v baseline -bf 0 -x264-params aud=1:repeat-headers=1 -f h264 red-48x32.h264
```

The pictures have Y=81, U=90 and V=240, which detect swapped chroma planes.
The 18-line picture checks vertical padding. Its six access units have PTS
0, 0.6, 0.2, 0.4, 1.0, 0.8 seconds in decode order; the test requires them
back in presentation order and drains the delayed B-frames.
