/* iDeck H.264 Media Foundation transform, LGPL-2.1-or-later.
 * Included by winegstreamer_unixlib_ios.c. File-source decoding continues
 * to use VideoToolbox; elementary streams supplied by MFT clients use the
 * LGPL libavcodec decoder, which accepts their Annex B sequence headers.
 */
#define WG_H264_MAGIC 0x48323634

struct wg_h264_transform
{
    UINT32 magic;
    pthread_mutex_t lock;
    AVCodecContext *codec;
    AVFrame *frame;
    MFVIDEOFORMAT output;
    BOOL draining, drain_sent, have_frame;
    UINT32 width, height, align;
};

static struct wg_h264_transform *h264_get(wg_transform_t handle)
{
    struct wg_h264_transform *t = (void *)(UINT_PTR)handle;
    return t && t->magic == WG_H264_MAGIC ? t : NULL;
}

static BOOL h264_video_type(const struct wg_media_type *type)
{
    static const GUID video = {0x73646976,0,0x10,{0x80,0,0,0xaa,0,0x38,0x9b,0x71}};
    return IsEqualGUID(&type->major, &video) && type->u.video &&
           type->format_size >= sizeof(MFVIDEOFORMAT);
}

static BOOL h264_output_supported(const MFVIDEOFORMAT *v)
{
    DWORD f = v->guidFormat.Data1;
    return f == MAKEFOURCC('N','V','1','2') || f == MAKEFOURCC('I','4','2','0') ||
           f == MAKEFOURCC('I','Y','U','V') || f == MAKEFOURCC('Y','V','1','2') ||
           f == MAKEFOURCC('Y','U','Y','2');
}

static NTSTATUS h264_create(struct wg_transform_create_params *p)
{
    struct wg_h264_transform *t;
    const AVCodec *codec = avcodec_find_decoder(AV_CODEC_ID_H264);
    UINT32 extra = p->input_type.format_size - sizeof(MFVIDEOFORMAT);
    const MFVIDEOFORMAT *in = p->input_type.u.video;

    p->transform = 0;
    if (!codec || !h264_video_type(&p->output_type) || !h264_output_supported(p->output_type.u.video))
        return STATUS_NOT_SUPPORTED;
    if (!(t = calloc(1, sizeof(*t)))) return STATUS_NO_MEMORY;
    t->codec = avcodec_alloc_context3(codec);
    t->frame = av_frame_alloc();
    if (!t->codec || !t->frame) goto failed;
    /* The PE half supplies compressed access units, never borrowed buffers.
     * Frame threads add latency; one thread also bounds decoder memory. */
    t->codec->thread_count = 1;
    t->codec->pkt_timebase = (AVRational){1, 10000000};
    t->codec->width = in->videoInfo.dwWidth;
    t->codec->height = in->videoInfo.dwHeight;
    if (extra)
    {
        if (extra > 1024 * 1024) goto failed;
        t->codec->extradata = av_mallocz((size_t)extra + AV_INPUT_BUFFER_PADDING_SIZE);
        if (!t->codec->extradata) goto failed;
        memcpy(t->codec->extradata, in + 1, extra);
        t->codec->extradata_size = extra;
    }
    if (avcodec_open2(t->codec, codec, NULL) < 0) goto failed;
    t->align = p->attrs.output_plane_align;
    if (t->align > 255 || (t->align & (t->align + 1))) goto failed;
    t->width = in->videoInfo.dwWidth;
    t->height = in->videoInfo.dwHeight;
    t->output = *p->output_type.u.video;
    t->output.dwSize = sizeof(t->output);
    pthread_mutex_init(&t->lock, NULL);
    t->magic = WG_H264_MAGIC;
    p->transform = (UINT_PTR)t;
    fprintf(stderr, "[wg-h264] elementary-stream decoder created %ux%u\n",
            t->output.videoInfo.dwWidth, t->output.videoInfo.dwHeight);
    return STATUS_SUCCESS;
failed:
    av_frame_free(&t->frame);
    avcodec_free_context(&t->codec);
    free(t);
    return STATUS_NOT_SUPPORTED;
}

static NTSTATUS h264_destroy(struct wg_h264_transform *t)
{
    av_frame_free(&t->frame);
    avcodec_free_context(&t->codec);
    pthread_mutex_destroy(&t->lock);
    t->magic = 0;
    free(t);
    return STATUS_SUCCESS;
}

static NTSTATUS h264_push(struct wg_h264_transform *t, struct wg_sample *s,
                          const void *data, HRESULT *result)
{
    AVPacket *packet;
    int ret;
    *result = E_FAIL;
    if (!data || !s->size || s->size > 64 * 1024 * 1024) return STATUS_INVALID_PARAMETER;
    if (!(packet = av_packet_alloc())) return STATUS_NO_MEMORY;
    if (av_new_packet(packet, s->size) < 0) { av_packet_free(&packet); return STATUS_NO_MEMORY; }
    memcpy(packet->data, data, s->size);
    packet->pts = (s->flags & WG_SAMPLE_FLAG_HAS_PTS) ? s->pts : AV_NOPTS_VALUE;
    packet->dts = AV_NOPTS_VALUE;
    packet->duration = (s->flags & WG_SAMPLE_FLAG_HAS_DURATION) ? s->duration : 0;
    if (s->flags & WG_SAMPLE_FLAG_SYNC_POINT) packet->flags |= AV_PKT_FLAG_KEY;
    pthread_mutex_lock(&t->lock);
    ret = t->draining ? AVERROR(EAGAIN) : avcodec_send_packet(t->codec, packet);
    pthread_mutex_unlock(&t->lock);
    av_packet_free(&packet);
    *result = ret == AVERROR(EAGAIN) ? MF_E_NOTACCEPTING : ret < 0 ? E_FAIL : S_OK;
    return STATUS_SUCCESS;
}

/* Copy full pictures. Preserve a pending picture across buffer-too-small
 * and stream-change responses so a caller can negotiate and retry it. */
static NTSTATUS h264_read(struct wg_h264_transform *t, struct wg_sample *s,
                          void *data, HRESULT *result)
{
    AVFrame *f = t->frame;
    unsigned w, h, x, y, stride, cw, ch, uv_stride, rows, chroma_rows, plane_width;
    size_t size;
    BYTE *dst = data, *u, *v;
    DWORD format;
    int ret;

    *result = MF_E_TRANSFORM_NEED_MORE_INPUT;
    pthread_mutex_lock(&t->lock);
    if (!t->have_frame)
    {
        ret = avcodec_receive_frame(t->codec, f);
        if (ret == AVERROR(EAGAIN) && t->draining && !t->drain_sent)
        {
            ret = avcodec_send_packet(t->codec, NULL);
            if (ret >= 0 || ret == AVERROR_EOF) t->drain_sent = TRUE;
            ret = avcodec_receive_frame(t->codec, f);
        }
        if (ret < 0)
        {
            if (ret != AVERROR(EAGAIN) && ret != AVERROR_EOF) *result = E_FAIL;
            goto done;
        }
        t->have_frame = TRUE;
    }
    w = f->width; h = f->height;
    if (!w || !h || w > 16384 || h > 16384 ||
        (f->format != AV_PIX_FMT_YUV420P && f->format != AV_PIX_FMT_YUVJ420P))
    {
        av_frame_unref(f); t->have_frame = FALSE; *result = MF_E_INVALIDMEDIATYPE; goto done;
    }
    if (t->width != w || t->height != h ||
        t->output.videoInfo.dwWidth != ((w + t->align) & ~t->align) ||
        t->output.videoInfo.dwHeight != ((h + t->align) & ~t->align))
    {
        t->width = w; t->height = h;
        t->output.videoInfo.dwWidth = (w + t->align) & ~t->align;
        t->output.videoInfo.dwHeight = (h + t->align) & ~t->align;
        memset(&t->output.videoInfo.MinimumDisplayAperture, 0, sizeof(t->output.videoInfo.MinimumDisplayAperture));
        t->output.videoInfo.MinimumDisplayAperture.Area.cx = w;
        t->output.videoInfo.MinimumDisplayAperture.Area.cy = h;
        t->output.videoInfo.GeometricAperture = t->output.videoInfo.MinimumDisplayAperture;
        t->output.videoInfo.PanScanAperture = t->output.videoInfo.MinimumDisplayAperture;
        *result = MF_E_TRANSFORM_STREAM_CHANGE;
        goto done;
    }
    format = t->output.guidFormat.Data1;
#ifdef MADEIRA_H264_HOST_DIAGNOSTICS
    fprintf(stderr, "[h264-frame] %ux%u fmt=%d strides=%d,%d,%d uv0=%u,%u uv1=%u,%u\n",
            w,h,f->format,f->linesize[0],f->linesize[1],f->linesize[2],
            f->data[1][0],f->data[2][0],f->data[1][f->linesize[1]],f->data[2][f->linesize[2]]);
#endif
    cw = (w + 1) / 2; ch = (h + 1) / 2;
    plane_width = t->output.videoInfo.dwWidth;
    rows = t->output.videoInfo.dwHeight;
    chroma_rows = (rows + 1) / 2;
    stride = format == MAKEFOURCC('Y','U','Y','2') ? ((plane_width + 1) / 2) * 4 : (plane_width + 1) & ~1u;
    if (s->stride) {
        if (s->stride < stride || (s->stride & 1)) { *result = MF_E_INVALIDMEDIATYPE; goto done; }
        stride = s->stride;
    }
    uv_stride = format == MAKEFOURCC('N','V','1','2') ? stride : stride / 2;
    size = (size_t)stride * rows;
    if (format != MAKEFOURCC('Y','U','Y','2')) size += (size_t)stride * chroma_rows;
    if (!data || s->max_size < size) { *result = MF_E_BUFFERTOOSMALL; goto done; }
    memset(data, 0, size);
    if (format == MAKEFOURCC('Y','U','Y','2'))
    {
        for (y = 0; y < h; ++y) for (x = 0; x < cw; ++x)
        {
            BYTE *p = dst + (size_t)y * stride + x * 4;
            p[0] = f->data[0][(size_t)y * f->linesize[0] + x * 2];
            p[1] = f->data[1][(size_t)(y / 2) * f->linesize[1] + x];
            p[2] = f->data[0][(size_t)y * f->linesize[0] + (x * 2 + 1 < w ? x * 2 + 1 : x * 2)];
            p[3] = f->data[2][(size_t)(y / 2) * f->linesize[2] + x];
        }
    }
    else
    {
        for (y = 0; y < h; ++y) memcpy(dst + (size_t)y * stride, f->data[0] + (size_t)y * f->linesize[0], w);
        u = dst + (size_t)stride * rows;
        v = u + (size_t)uv_stride * chroma_rows;
        if (format == MAKEFOURCC('Y','V','1','2')) { BYTE *swap = u; u = v; v = swap; }
        for (y = 0; y < ch; ++y) for (x = 0; x < cw; ++x)
        {
            if (format == MAKEFOURCC('N','V','1','2'))
            {
                u[(size_t)y * uv_stride + x * 2] = f->data[1][(size_t)y * f->linesize[1] + x];
                u[(size_t)y * uv_stride + x * 2 + 1] = f->data[2][(size_t)y * f->linesize[2] + x];
            }
            else
            {
                u[(size_t)y * uv_stride + x] = f->data[1][(size_t)y * f->linesize[1] + x];
                v[(size_t)y * uv_stride + x] = f->data[2][(size_t)y * f->linesize[2] + x];
            }
        }
    }
    s->size = size; s->stride = stride; s->flags = 0;
    if (f->pts != AV_NOPTS_VALUE) { s->pts = f->pts; s->flags |= WG_SAMPLE_FLAG_HAS_PTS; }
    if (f->duration > 0) { s->duration = f->duration; s->flags |= WG_SAMPLE_FLAG_HAS_DURATION; }
    if (f->flags & AV_FRAME_FLAG_KEY) s->flags |= WG_SAMPLE_FLAG_SYNC_POINT;
    av_frame_unref(f); t->have_frame = FALSE;
    *result = S_OK;
done:
    pthread_mutex_unlock(&t->lock);
    return STATUS_SUCCESS;
}

static NTSTATUS h264_get_output(struct wg_h264_transform *t, struct wg_media_type *type)
{
    NTSTATUS status = STATUS_SUCCESS;
    pthread_mutex_lock(&t->lock);
    if (!type->u.format || type->format_size < sizeof(t->output)) status = STATUS_BUFFER_TOO_SMALL;
    else memcpy(type->u.format, &t->output, sizeof(t->output));
    type->format_size = sizeof(t->output);
    type->major = (GUID){0x73646976,0,0x10,{0x80,0,0,0xaa,0,0x38,0x9b,0x71}};
    pthread_mutex_unlock(&t->lock);
    return status;
}

static NTSTATUS h264_set_output(struct wg_h264_transform *t, const struct wg_media_type *type)
{
    if (!h264_video_type(type) || !h264_output_supported(type->u.video)) return STATUS_NOT_SUPPORTED;
    pthread_mutex_lock(&t->lock);
    t->output = *type->u.video;
    t->output.dwSize = sizeof(t->output);
    pthread_mutex_unlock(&t->lock);
    return STATUS_SUCCESS;
}

static NTSTATUS h264_reset(struct wg_h264_transform *t, BOOL drain)
{
    pthread_mutex_lock(&t->lock);
    if (drain) t->draining = TRUE;
    else
    {
        avcodec_flush_buffers(t->codec);
        av_frame_unref(t->frame);
        t->have_frame = t->draining = t->drain_sent = FALSE;
    }
    pthread_mutex_unlock(&t->lock);
    return STATUS_SUCCESS;
}
