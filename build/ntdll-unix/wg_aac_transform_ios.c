/* iDeck AAC Media Foundation transform, LGPL-2.1-or-later.
 * Included by winegstreamer_unixlib_ios.c. Decodes elementary-stream AAC
 * (WAVE_FORMAT_MPEG_HEAAC, WAVE_FORMAT_RAW_AAC1, WAVE_FORMAT_MPEG_ADTS_AAC)
 * through the Apple AudioToolbox backend declared in wg_parser_backend_ios.h.
 */
#define WG_AAC_MAGIC 0x41414354  /* 'AACT' */

#ifndef WAVE_FORMAT_RAW_AAC1
#define WAVE_FORMAT_RAW_AAC1      0x00ff
#endif
#ifndef WAVE_FORMAT_MPEG_ADTS_AAC
#define WAVE_FORMAT_MPEG_ADTS_AAC 0x1600
#endif
#ifndef WAVE_FORMAT_MPEG_HEAAC
#define WAVE_FORMAT_MPEG_HEAAC    0x1610
#endif
#define WG_HEAAC_HEADER_SIZE 12

struct wg_aac_transform
{
    UINT32 magic;
    pthread_mutex_t lock;

    void *dec;
    UINT32 payload_type;    /* 0 = raw access units, 1 = ADTS */
    UINT32 in_rate, in_channels;
    UINT32 dec_rate, dec_channels;
    BYTE asc[64];
    UINT32 asc_len;

    enum AVSampleFormat out_sample_fmt;
    AVChannelLayout out_layout;
    UINT32 out_rate, out_channels, out_frame_size;
    BYTE *out_format;
    UINT32 out_format_size;
    SwrContext *swr;

    float *float_buf;
    BYTE *pcm_buf;
    size_t pcm_cap, pcm_pos, pcm_len;

    INT64 pts;
    BOOL have_pts;
    BOOL discontinuity;
    BOOL draining;
};

static struct wg_aac_transform *aac_get(wg_transform_t handle)
{
    struct wg_aac_transform *t = (void *)(UINT_PTR)handle;
    return t && t->magic == WG_AAC_MAGIC ? t : NULL;
}

static BOOL aac_is_input_tag(UINT tag)
{
    return tag == WAVE_FORMAT_MPEG_HEAAC || tag == WAVE_FORMAT_RAW_AAC1 ||
           tag == WAVE_FORMAT_MPEG_ADTS_AAC;
}

static const BYTE *aac_wave_extra(const WAVEFORMATEX *wf, UINT32 total_size, UINT32 *extra_len)
{
    UINT32 hdr = sizeof(WAVEFORMATEX);
    UINT32 avail;
    *extra_len = 0;
    if (total_size < sizeof(WAVEFORMATEX)) return NULL;
    if (wf->wFormatTag == WAVE_FORMAT_EXTENSIBLE && total_size >= sizeof(WAVEFORMATEXTENSIBLE))
        hdr = sizeof(WAVEFORMATEXTENSIBLE);
    avail = total_size - hdr;
    if (wf->cbSize < avail)
    {
        UINT32 declared = (hdr > sizeof(WAVEFORMATEX))
            ? (wf->cbSize > (hdr - sizeof(WAVEFORMATEX)) ? wf->cbSize - (hdr - sizeof(WAVEFORMATEX)) : 0)
            : wf->cbSize;
        if (declared < avail) avail = declared;
    }
    *extra_len = avail;
    return avail ? ((const BYTE *)wf + hdr) : NULL;
}

static UINT32 aac_synth_asc(UINT32 rate, UINT32 channels, BYTE out[2])
{
    static const UINT32 rates[13] = {
        96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350
    };
    UINT32 sr_idx = 3;
    UINT32 ch = (channels >= 1 && channels <= 7) ? channels : 2;
    UINT32 i;
    for (i = 0; i < ARRAY_SIZE(rates); i++)
        if (rates[i] == rate) { sr_idx = i; break; }
    /* AudioObjectType = 2 (AAC-LC): 5 bits aot(2) + 4 bits sr_idx + 4 bits ch + 3 bits 0 */
    out[0] = (BYTE)((2 << 3) | (sr_idx >> 1));
    out[1] = (BYTE)(((sr_idx & 1) << 7) | (ch << 3));
    return 2;
}

static BOOL aac_open_backend(struct wg_aac_transform *t)
{
    char why[256] = {0};
    UINT32 rate = t->in_rate, ch = t->in_channels;
    const BYTE *asc = t->asc;
    UINT32 asc_len = t->asc_len;
    BYTE synth[2];

    if (t->dec) return TRUE;
    if (asc_len < 2)
    {
        asc_len = aac_synth_asc(rate, ch, synth);
        asc = synth;
    }
    t->dec = mav_apple_audio_backend.open(MAV_BACKEND_AAC, asc, asc_len, &rate, &ch, why, sizeof(why));
    if (!t->dec)
    {
        fprintf(stderr, "[wg-aac] AudioToolbox open failed (%uHz %uch asc=%u): %s\n",
                t->in_rate, t->in_channels, asc_len, why);
        return FALSE;
    }
    t->dec_rate = rate;
    t->dec_channels = ch;
    fprintf(stderr, "[wg-aac] elementary-stream decoder opened %uHz %uch -> %uHz %uch\n",
            t->in_rate, t->in_channels, t->dec_rate, t->dec_channels);
    return TRUE;
}

static BOOL aac_ensure_swr(struct wg_aac_transform *t)
{
    AVChannelLayout in_layout = {0};
    if (t->dec_rate == t->out_rate && t->dec_channels == t->out_channels &&
        t->out_sample_fmt == AV_SAMPLE_FMT_FLT)
    {
        swr_free(&t->swr);
        return TRUE;
    }
    if (t->swr) return TRUE;
    av_channel_layout_default(&in_layout, (int)t->dec_channels);
    if (swr_alloc_set_opts2(&t->swr, &t->out_layout, t->out_sample_fmt, (int)t->out_rate,
                            &in_layout, AV_SAMPLE_FMT_FLT, (int)t->dec_rate, 0, NULL) < 0 ||
        swr_init(t->swr) < 0)
    {
        swr_free(&t->swr);
        av_channel_layout_uninit(&in_layout);
        return FALSE;
    }
    av_channel_layout_uninit(&in_layout);
    return TRUE;
}

static BOOL aac_append_pcm(struct wg_aac_transform *t, const float *samples, int frames)
{
    size_t need;
    if (frames <= 0) return TRUE;
    if (!aac_ensure_swr(t)) return FALSE;
    if (!t->swr)
    {
        need = (size_t)frames * t->out_frame_size;
        if (!buffer_reserve(&t->pcm_buf, &t->pcm_cap, t->pcm_len + need)) return FALSE;
        memcpy(t->pcm_buf + t->pcm_len, samples, need);
        t->pcm_len += need;
        return TRUE;
    }
    else
    {
        int out_frames = swr_get_out_samples(t->swr, frames);
        const BYTE *in_ptr = (const BYTE *)samples;
        BYTE *out_ptr;
        int got;
        if (out_frames <= 0) return TRUE;
        need = (size_t)out_frames * t->out_frame_size;
        if (!buffer_reserve(&t->pcm_buf, &t->pcm_cap, t->pcm_len + need)) return FALSE;
        out_ptr = t->pcm_buf + t->pcm_len;
        got = swr_convert(t->swr, &out_ptr, out_frames, &in_ptr, frames);
        if (got < 0) return FALSE;
        t->pcm_len += (size_t)got * t->out_frame_size;
        return TRUE;
    }
}

static NTSTATUS aac_create(struct wg_transform_create_params *params, const WAVEFORMATEX *in,
                           const WAVEFORMATEX *out, UINT in_tag, UINT out_tag)
{
    struct wg_aac_transform *t;
    const BYTE *extra;
    UINT32 extra_len = 0, asc_off = 0;

    if (!mav_apple_audio_backend.supports(MAV_BACKEND_AAC)) return STATUS_NOT_SUPPORTED;
    if (out_tag != WAVE_FORMAT_PCM && out_tag != WAVE_FORMAT_IEEE_FLOAT) return STATUS_NOT_SUPPORTED;
    if (!in->nChannels || !in->nSamplesPerSec || !out->nChannels || !out->nSamplesPerSec)
        return STATUS_INVALID_PARAMETER;
    if ((out_tag == WAVE_FORMAT_PCM && out->wBitsPerSample != 16) ||
        (out_tag == WAVE_FORMAT_IEEE_FLOAT && out->wBitsPerSample != 32))
        return STATUS_NOT_SUPPORTED;

    if (!(t = calloc(1, sizeof(*t)))) return STATUS_NO_MEMORY;
    pthread_mutex_init(&t->lock, NULL);
    t->magic = WG_AAC_MAGIC;
    t->in_rate = in->nSamplesPerSec;
    t->in_channels = in->nChannels;
    t->out_rate = out->nSamplesPerSec;
    t->out_channels = out->nChannels;
    t->out_sample_fmt = (out_tag == WAVE_FORMAT_IEEE_FLOAT) ? AV_SAMPLE_FMT_FLT : AV_SAMPLE_FMT_S16;
    t->out_frame_size = out->nChannels * (out->wBitsPerSample / 8);
    layout_from_mask(&t->out_layout, channel_mask(out, params->output_type.format_size), out->nChannels);

    t->out_format_size = params->output_type.format_size;
    if (!(t->out_format = malloc(t->out_format_size))) goto nomem;
    memcpy(t->out_format, out, t->out_format_size);
    if (!(t->float_buf = malloc((size_t)MAV_AUDIO_BACKEND_MAX_FRAMES * 8 * sizeof(float)))) goto nomem;

    extra = aac_wave_extra(in, params->input_type.format_size, &extra_len);
    if (in_tag == WAVE_FORMAT_MPEG_HEAAC)
    {
        if (extra && extra_len >= 2)
            t->payload_type = (UINT32)(extra[0] | (extra[1] << 8));
        asc_off = WG_HEAAC_HEADER_SIZE;
    }
    else if (in_tag == WAVE_FORMAT_MPEG_ADTS_AAC)
    {
        t->payload_type = 1;
    }
    if (extra && extra_len > asc_off)
    {
        UINT32 copy = extra_len - asc_off;
        if (copy > sizeof(t->asc)) copy = sizeof(t->asc);
        memcpy(t->asc, extra + asc_off, copy);
        t->asc_len = copy;
        if (!aac_open_backend(t)) goto unsupported;
    }
    /* When asc_len < 2 (capability probe or ADTS without ASC), defer opening
     * AudioToolbox until the first packet arrives. */
    params->transform = (wg_transform_t)(UINT_PTR)t;
    return STATUS_SUCCESS;

nomem:
    av_channel_layout_uninit(&t->out_layout);
    free(t->float_buf);
    free(t->out_format);
    pthread_mutex_destroy(&t->lock);
    t->magic = 0;
    free(t);
    return STATUS_NO_MEMORY;
unsupported:
    av_channel_layout_uninit(&t->out_layout);
    free(t->float_buf);
    free(t->out_format);
    pthread_mutex_destroy(&t->lock);
    t->magic = 0;
    free(t);
    return STATUS_NOT_SUPPORTED;
}

static NTSTATUS aac_destroy(struct wg_aac_transform *t)
{
    pthread_mutex_lock(&t->lock);
    t->magic = 0;
    if (t->dec) mav_apple_audio_backend.close(t->dec);
    swr_free(&t->swr);
    av_channel_layout_uninit(&t->out_layout);
    free(t->float_buf);
    free(t->pcm_buf);
    free(t->out_format);
    pthread_mutex_unlock(&t->lock);
    pthread_mutex_destroy(&t->lock);
    free(t);
    return STATUS_SUCCESS;
}

static NTSTATUS aac_decode_au(struct wg_aac_transform *t, const BYTE *data, UINT32 size, HRESULT *result)
{
    int frames;
    if (!aac_open_backend(t)) { *result = E_FAIL; return STATUS_SUCCESS; }
    frames = mav_apple_audio_backend.decode(t->dec, data, size, t->float_buf, MAV_AUDIO_BACKEND_MAX_FRAMES);
    if (frames < 0)
    {
        *result = E_FAIL;
        return STATUS_SUCCESS;
    }
    if (frames > 0 && !aac_append_pcm(t, t->float_buf, frames))
        return STATUS_NO_MEMORY;
    *result = S_OK;
    return STATUS_SUCCESS;
}

static NTSTATUS aac_push(struct wg_aac_transform *t, const struct wg_sample *s,
                         const void *data, HRESULT *result)
{
    const BYTE *p = data;
    UINT32 rem = s->size;
    NTSTATUS status = STATUS_SUCCESS;

    *result = E_FAIL;
    if (!data || !s->size || s->size > 16 * 1024 * 1024) return STATUS_INVALID_PARAMETER;

    pthread_mutex_lock(&t->lock);
    if (!t->have_pts && (s->flags & WG_SAMPLE_FLAG_HAS_PTS))
    {
        t->pts = s->pts;
        t->have_pts = TRUE;
    }
    if (s->flags & WG_SAMPLE_FLAG_DISCONTINUITY) t->discontinuity = TRUE;
    t->draining = FALSE;

    if (t->pcm_pos == t->pcm_len) t->pcm_pos = t->pcm_len = 0;
    else if (t->pcm_pos)
    {
        memmove(t->pcm_buf, t->pcm_buf + t->pcm_pos, t->pcm_len - t->pcm_pos);
        t->pcm_len -= t->pcm_pos;
        t->pcm_pos = 0;
    }

    if (t->payload_type == 1 && rem >= 7 && p[0] == 0xff && (p[1] & 0xf0) == 0xf0)
    {
        while (rem >= 7 && p[0] == 0xff && (p[1] & 0xf0) == 0xf0)
        {
            UINT32 hdr_len = (p[1] & 1) ? 7 : 9;
            UINT32 frame_len = ((UINT32)(p[3] & 3) << 11) | ((UINT32)p[4] << 3) | ((UINT32)p[5] >> 5);
            if (frame_len < hdr_len || frame_len > rem) break;
            if (t->asc_len < 2)
            {
                UINT32 obj = ((p[2] >> 6) & 3) + 1;
                UINT32 sr = (p[2] >> 2) & 15;
                UINT32 ch = ((p[2] & 1) << 2) | ((p[3] >> 6) & 3);
                t->asc[0] = (BYTE)((obj << 3) | (sr >> 1));
                t->asc[1] = (BYTE)(((sr & 1) << 7) | (ch << 3));
                t->asc_len = 2;
            }
            status = aac_decode_au(t, p + hdr_len, frame_len - hdr_len, result);
            if (status || FAILED(*result)) goto done;
            p += frame_len;
            rem -= frame_len;
        }
        *result = S_OK;
    }
    else
    {
        status = aac_decode_au(t, p, rem, result);
    }
done:
    pthread_mutex_unlock(&t->lock);
    return status;
}

static NTSTATUS aac_read(struct wg_aac_transform *t, struct wg_sample *s, void *data, HRESULT *result)
{
    size_t avail, copy, frames;
    if (!s) return STATUS_INVALID_PARAMETER;
    if (s->max_size && !data) return STATUS_INVALID_PARAMETER;

    pthread_mutex_lock(&t->lock);
    avail = t->pcm_len - t->pcm_pos;
    copy = avail < s->max_size ? avail : s->max_size;
    copy -= copy % t->out_frame_size;
    if (!copy)
    {
        s->size = 0;
        pthread_mutex_unlock(&t->lock);
        *result = MF_E_TRANSFORM_NEED_MORE_INPUT;
        return STATUS_SUCCESS;
    }
    memcpy(data, t->pcm_buf + t->pcm_pos, copy);
    s->size = copy;
    frames = copy / t->out_frame_size;

    s->flags &= ~(WG_SAMPLE_FLAG_INCOMPLETE | WG_SAMPLE_FLAG_HAS_PTS |
                  WG_SAMPLE_FLAG_HAS_DURATION | WG_SAMPLE_FLAG_DISCONTINUITY);
    s->flags |= WG_SAMPLE_FLAG_SYNC_POINT | WG_SAMPLE_FLAG_HAS_DURATION;
    if (t->have_pts) { s->flags |= WG_SAMPLE_FLAG_HAS_PTS; s->pts = t->pts; }
    s->duration = (UINT64)frames * 10000000 / t->out_rate;
    t->pts += (INT64)s->duration;
    if (t->discontinuity) { s->flags |= WG_SAMPLE_FLAG_DISCONTINUITY; t->discontinuity = FALSE; }
    t->pcm_pos += copy;
    if (t->pcm_pos < t->pcm_len) s->flags |= WG_SAMPLE_FLAG_INCOMPLETE;
    else t->pcm_pos = t->pcm_len = 0;
    pthread_mutex_unlock(&t->lock);
    *result = S_OK;
    return STATUS_SUCCESS;
}

static NTSTATUS aac_get_output_type(struct wg_aac_transform *t, struct wg_media_type *type)
{
    NTSTATUS status = STATUS_SUCCESS;
    pthread_mutex_lock(&t->lock);
    type->major = madeira_MFMediaType_Audio;
    if (!type->u.format || type->format_size < t->out_format_size) status = STATUS_BUFFER_TOO_SMALL;
    else memcpy(type->u.format, t->out_format, t->out_format_size);
    type->format_size = t->out_format_size;
    pthread_mutex_unlock(&t->lock);
    return status;
}

static NTSTATUS aac_set_output_type(struct wg_aac_transform *t, const struct wg_media_type *type)
{
    const WAVEFORMATEX *out = audio_format(type);
    enum AVSampleFormat sample_fmt;
    AVChannelLayout layout = {0};
    BYTE *copy;
    UINT tag;

    if (!out) return STATUS_NOT_SUPPORTED;
    tag = format_tag(out, type->format_size);
    if (tag == WAVE_FORMAT_IEEE_FLOAT && out->wBitsPerSample == 32) sample_fmt = AV_SAMPLE_FMT_FLT;
    else if (tag == WAVE_FORMAT_PCM && out->wBitsPerSample == 16) sample_fmt = AV_SAMPLE_FMT_S16;
    else return STATUS_NOT_SUPPORTED;
    if (!out->nSamplesPerSec || !out->nChannels) return STATUS_NOT_SUPPORTED;
    if (!(copy = malloc(type->format_size))) return STATUS_NO_MEMORY;
    memcpy(copy, out, type->format_size);
    layout_from_mask(&layout, channel_mask(out, type->format_size), out->nChannels);

    pthread_mutex_lock(&t->lock);
    swr_free(&t->swr);
    t->pcm_pos = t->pcm_len = 0;
    av_channel_layout_uninit(&t->out_layout);
    t->out_layout = layout;
    t->out_sample_fmt = sample_fmt;
    t->out_rate = out->nSamplesPerSec;
    t->out_channels = out->nChannels;
    t->out_frame_size = out->nChannels * (out->wBitsPerSample / 8);
    free(t->out_format);
    t->out_format = copy;
    t->out_format_size = type->format_size;
    pthread_mutex_unlock(&t->lock);
    return STATUS_SUCCESS;
}

static NTSTATUS aac_reset(struct wg_aac_transform *t, BOOL drain)
{
    pthread_mutex_lock(&t->lock);
    if (drain) t->draining = TRUE;
    else
    {
        t->pcm_pos = t->pcm_len = 0;
        t->have_pts = FALSE;
        t->pts = 0;
        t->draining = FALSE;
        t->discontinuity = TRUE;
        if (t->dec) mav_apple_audio_backend.flush(t->dec);
        swr_free(&t->swr);
    }
    pthread_mutex_unlock(&t->lock);
    return STATUS_SUCCESS;
}
