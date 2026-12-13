#!/usr/bin/env python3
"""Compile the production H.264 transform against a minimal host FFmpeg.

Uses generated red Annex B access units, never game files. Exercises the
real decoder, buffer layout, negotiation, timestamps, flush and drain.
Requires a POSIX host with clang and make; no Wine runtime or iOS SDK.
"""
from pathlib import Path
import os
import re
import subprocess
import tarfile

root = Path(__file__).resolve().parents[2]
out = root / 'output/host-h264-transform'
out.mkdir(parents=True, exist_ok=True)
prefix = Path(os.environ.get('H264_HOST_FFMPEG', out / 'prefix'))
if not (prefix / 'lib/libavcodec.a').exists():
    with tarfile.open(root / 'build/ffmpeg/src/ffmpeg-7.1.1.tar.xz') as archive:
        archive.extractall(out, filter='data')
    import sys
    subprocess.run([sys.executable, str(root / 'build/ffmpeg/apply-h264-sei-dependency.py'),
                    str(out / 'ffmpeg-7.1.1')], check=True)
    build = out / 'ffmpeg-build'
    build.mkdir(exist_ok=True)
    flags = ['--prefix=' + str(prefix), '--cc=clang', '--disable-everything',
             '--disable-autodetect', '--disable-gpl', '--disable-nonfree', '--disable-version3',
             '--disable-programs', '--disable-doc', '--disable-network', '--disable-avdevice',
             '--disable-avformat', '--disable-swscale', '--disable-swresample', '--disable-avfilter',
             '--disable-postproc', '--disable-asm', '--disable-shared', '--enable-static',
             '--enable-avcodec', '--enable-avutil', '--enable-decoder=h264']
    with (out / 'ffmpeg-build.log').open('w') as log:
        subprocess.run([str(out / 'ffmpeg-7.1.1/configure'), *flags], cwd=build,
                       stdout=log, stderr=subprocess.STDOUT, check=True)
        subprocess.run(['make', f'-j{os.cpu_count() or 4}', 'install'], cwd=build, stdout=log,
                       stderr=subprocess.STDOUT, check=True)

stubs = r'''
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <pthread.h>
#include <libavcodec/avcodec.h>
typedef uint32_t UINT32, DWORD; typedef uint8_t BYTE; typedef uintptr_t UINT_PTR;
typedef int BOOL, HRESULT, NTSTATUS;
#define TRUE 1
#define FALSE 0
#define STATUS_SUCCESS 0
#define STATUS_NO_MEMORY 1
#define STATUS_NOT_SUPPORTED 2
#define STATUS_INVALID_PARAMETER 3
#define STATUS_BUFFER_TOO_SMALL 4
#define E_FAIL -1
#define S_OK 0
#define MF_E_NOTACCEPTING -2
#define MF_E_TRANSFORM_NEED_MORE_INPUT -3
#define MF_E_INVALIDMEDIATYPE -4
#define MF_E_TRANSFORM_STREAM_CHANGE -5
#define MF_E_BUFFERTOOSMALL -6
#define WG_SAMPLE_FLAG_HAS_PTS 2
#define WG_SAMPLE_FLAG_HAS_DURATION 4
#define WG_SAMPLE_FLAG_SYNC_POINT 8
#define MAKEFOURCC(a,b,c,d) ((DWORD)(a) | ((DWORD)(b)<<8) | ((DWORD)(c)<<16) | ((DWORD)(d)<<24))
typedef struct { uint32_t Data1; uint16_t Data2, Data3; uint8_t Data4[8]; } GUID;
#define IsEqualGUID(a,b) (!memcmp(a,b,sizeof(GUID)))
typedef struct { struct { int cx,cy; } Area; } Area;
typedef struct { UINT32 dwWidth,dwHeight; Area MinimumDisplayAperture,GeometricAperture,PanScanAperture; } Info;
typedef struct { UINT32 dwSize; GUID guidFormat; Info videoInfo; } MFVIDEOFORMAT;
struct wg_media_type { GUID major; UINT32 format_size; union { void *format; MFVIDEOFORMAT *video; } u; };
typedef uint64_t wg_transform_t;
struct wg_transform_attrs { UINT32 output_plane_align; };
struct wg_transform_create_params { wg_transform_t transform; struct wg_media_type input_type,output_type; struct wg_transform_attrs attrs; };
struct wg_sample { int64_t pts; uint64_t duration; int refcount; UINT32 flags,max_size,size,stride; uint64_t data; };
'''

def packets(name):
    data = (root / 'tests/fixtures/h264' / name).read_bytes()
    starts = [m.start() for m in re.finditer(b'\x00\x00(?:\x00)?\x01\x09', data)]
    assert starts
    starts[0] = 0  # Include leading SEI and sequence headers with the first access unit.
    return [data[a:b] for a, b in zip(starts, starts[1:] + [len(data)])]

arrays = ''
for name, chunks in [('small', packets('red-32x18.h264')), ('large', packets('red-48x32.h264'))]:
    for i, packet in enumerate(chunks):
        arrays += f'static const unsigned char {name}{i}[] = {{{",".join(map(str, packet))}}};\n'
    arrays += f'static const struct {{const unsigned char *p; unsigned n;}} {name}[] = {{'
    arrays += ','.join(f'{{{name}{i},sizeof({name}{i})}}' for i in range(len(chunks))) + '};\n'

main = r'''
static struct wg_media_type type(MFVIDEOFORMAT *v) {
    return (struct wg_media_type){{0x73646976,0,0x10,{0x80,0,0,0xaa,0,0x38,0x9b,0x71}},sizeof(*v),{.video=v}};
}
static void check_pixels(const unsigned char *buf,unsigned stride,unsigned w,unsigned h,DWORD fmt) {
    unsigned rows=(h+15)&~15u, ch=(h+1)/2;
    for(unsigned y=0;y<h;y++) for(unsigned x=0;x<w;x++) {
        if(fmt==MAKEFOURCC('Y','U','Y','2')) {
            assert(buf[y*stride+x*2]==81); assert(buf[y*stride+x*2+1]==(x%2 ? 240 : 90));
        } else assert(buf[y*stride+x]==81);
    }
    if(fmt==MAKEFOURCC('Y','U','Y','2')) return;
    const unsigned char *uv=buf+stride*rows;
    if(fmt==MAKEFOURCC('N','V','1','2')) {
        for(unsigned y=0;y<ch;y++) for(unsigned x=0;x<w;x++) {
            if(uv[y*stride+x]!=(x%2 ? 240 : 90))
                fprintf(stderr,"NV12 mismatch width=%u height=%u stride=%u row=%u col=%u actual=%u expected=%u\n",w,h,stride,y,x,uv[y*stride+x],x%2 ? 240 : 90);
            assert(uv[y*stride+x]==(x%2 ? 240 : 90));
        }
    } else {
        for(unsigned plane=0;plane<2;plane++) for(unsigned y=0;y<ch;y++) for(unsigned x=0;x<(w+1)/2;x++)
            assert(uv[plane*(stride/2)*((rows+1)/2)+y*(stride/2)+x]==
                ((plane==0) == (fmt==MAKEFOURCC('Y','V','1','2')) ? 240 : 90));
    }
}
int main(void) {
    const DWORD formats[]={MAKEFOURCC('N','V','1','2'),MAKEFOURCC('I','4','2','0'),
        MAKEFOURCC('I','Y','U','V'),MAKEFOURCC('Y','V','1','2'),MAKEFOURCC('Y','U','Y','2')};
    for(unsigned k=0;k<sizeof(formats)/sizeof(*formats);k++) {
        MFVIDEOFORMAT in={.dwSize=sizeof(in)},out={.dwSize=sizeof(out)};
        out.guidFormat.Data1=formats[k];out.videoInfo.dwWidth=1920;out.videoInfo.dwHeight=1080;
        struct wg_transform_create_params p={.input_type=type(&in),.output_type=type(&out),.attrs={15}};
        assert(h264_create(&p)==STATUS_SUCCESS);
        struct wg_h264_transform *t=h264_get(p.transform); assert(t);
        unsigned char buf[16386]; HRESULT hr; unsigned frames=0;
        const int64_t packet_pts[]={0,6000000,2000000,4000000,10000000,8000000};
        for(unsigned n=0;n<sizeof(small)/sizeof(*small);n++) {
            struct wg_sample sample={.size=small[n].n,.pts=packet_pts[n],.duration=2000000,
                .flags=WG_SAMPLE_FLAG_HAS_PTS|WG_SAMPLE_FLAG_HAS_DURATION};
            assert(!h264_push(t,&sample,small[n].p,&hr)&&hr==S_OK);
            for(;;) {
                memset(buf,0xcc,sizeof(buf));
                sample=(struct wg_sample){.max_size=1,.stride=128};
                assert(!h264_read(t,&sample,buf+1,&hr));
                if(hr==MF_E_TRANSFORM_NEED_MORE_INPUT)break;
                if(hr==MF_E_TRANSFORM_STREAM_CHANGE) {
                    struct wg_media_type mt={0};
                    assert(h264_get_output(t,&mt)==STATUS_BUFFER_TOO_SMALL&&mt.format_size==sizeof(out));
                    mt.u.video=&out; assert(!h264_get_output(t,&mt));
                    assert(out.videoInfo.dwWidth==32&&out.videoInfo.dwHeight==32);
                    assert(out.videoInfo.MinimumDisplayAperture.Area.cy==18);
                    assert(!h264_set_output(t,&mt)); continue;
                }
                assert(hr==MF_E_BUFFERTOOSMALL); assert(buf[1]==0xcc);
                sample.max_size=sizeof(buf)-2;
                assert(!h264_read(t,&sample,buf+1,&hr)&&hr==S_OK);
                assert(buf[0]==0xcc&&buf[sizeof(buf)-1]==0xcc);
                assert(sample.pts==(int64_t)frames*2000000&&(sample.flags&WG_SAMPLE_FLAG_HAS_PTS));
                check_pixels(buf+1,sample.stride,32,18,formats[k]); frames++;
            }
        }
        assert(!h264_reset(t,TRUE));
        struct wg_sample sample={.max_size=sizeof(buf),.stride=128};
        while(!h264_read(t,&sample,buf,&hr)&&hr==S_OK) {
            assert(sample.pts==(int64_t)frames*2000000);
            check_pixels(buf,sample.stride,32,18,formats[k]); frames++;
        }
        assert(hr==MF_E_TRANSFORM_NEED_MORE_INPUT&&frames==6);
        assert(!h264_reset(t,FALSE));
        assert(!h264_read(t,&sample,buf,&hr)&&hr==MF_E_TRANSFORM_NEED_MORE_INPUT);
        sample=(struct wg_sample){.size=large[0].n};
        assert(!h264_push(t,&sample,large[0].p,&hr)&&hr==S_OK);
        sample=(struct wg_sample){.max_size=sizeof(buf),.stride=128};
        assert(!h264_read(t,&sample,buf,&hr));
        /* A flushed decoder may retain the previous stream's reorder delay.
         * End the single-frame replacement stream before requiring output. */
        if(hr==MF_E_TRANSFORM_NEED_MORE_INPUT) {
            assert(!h264_reset(t,TRUE));
            assert(!h264_read(t,&sample,buf,&hr));
        }
        assert(hr==MF_E_TRANSFORM_STREAM_CHANGE);
        assert(!h264_read(t,&sample,buf,&hr)&&hr==S_OK);
        check_pixels(buf,sample.stride,48,32,formats[k]);
        assert(!h264_destroy(t));
    }
    puts("PASS: real Annex B H.264 decode, five YUV formats, padded stride, buffer retry, B-frame timestamps, resolution change, flush and drain");
}
'''
source = out / 'test.c'
source.write_text(stubs + '\n#include "' + str(root / 'build/ntdll-unix/wg_h264_transform_ios.c') + '"\n' + arrays + main)
subprocess.run(['clang', '-g', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
                '-I' + str(prefix / 'include'), str(source), '-L' + str(prefix / 'lib'),
                '-lavcodec', '-lavutil', '-lm', '-lpthread', '-o', str(out / 'test')], check=True)
subprocess.run([str(out / 'test')], check=True)
