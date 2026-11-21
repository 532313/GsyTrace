#define _FILE_OFFSET_BITS 64

#include "mp4_segmenter.h"
#include "session_store.h"

#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define MINIMP4_IMPLEMENTATION
#include "minimp4.h"

enum {
    H264_IDR = 5,
    H264_SEI = 6,
    H264_SPS = 7,
    H264_PPS = 8,
    MP4_TIMESCALE = 90000
};

struct byte_buffer {
    uint8_t *data;
    size_t bytes;
};

struct h264_nal {
    const uint8_t *data;
    size_t bytes;
    unsigned type;
};

struct mp4_segmenter {
    struct session_store *store;
    unsigned width;
    unsigned height;
    uint64_t interval_us;
    uint64_t nominal_us;
    struct recording_segment segment;
    MP4E_mux_t *mux;
    int fd;
    int track;
    int io_error;
    int error;
    bool finished;
    bool headers_changed;
    struct byte_buffer sps;
    struct byte_buffer pps;
    struct byte_buffer sample;
    size_t sample_capacity;
    uint64_t sample_pts;
    bool sample_idr;
};

static int fail_with(int error)
{
    errno = error;
    return -1;
}

static bool find_start(const uint8_t *data, size_t size, size_t from,
                       size_t *start, size_t *prefix)
{
    for (size_t i = from; i < size && size - i >= 3; ++i) {
        if (data[i] != 0 || data[i + 1] != 0)
            continue;
        if (size - i >= 4 && data[i + 2] == 0 && data[i + 3] == 1) {
            *start = i;
            *prefix = 4;
            return true;
        }
        if (data[i + 2] == 1) {
            *start = i;
            *prefix = 3;
            return true;
        }
    }
    return false;
}

static bool next_nal(const uint8_t *data, size_t size, size_t *cursor,
                     struct h264_nal *nal)
{
    size_t start, prefix;
    while (find_start(data, size, *cursor, &start, &prefix)) {
        size_t header = start + prefix;
        size_t end = size, ignored;
        find_start(data, size, header, &end, &ignored);
        *cursor = end;

        /* Annex B allows trailing zero padding between NAL units. */
        while (end > header && data[end - 1] == 0)
            --end;
        if (header >= end || (data[header] & 0x80u))
            continue;

        *nal = (struct h264_nal){
            .data = data + header,
            .bytes = end - header,
            .type = data[header] & 0x1fu
        };
        return true;
    }
    return false;
}

static bool is_vcl(unsigned type)
{
    return type >= 1 && type <= H264_IDR;
}

static int cache_header(struct mp4_segmenter *s, const struct h264_nal *nal)
{
    bool is_sps = nal->type == H264_SPS;
    struct byte_buffer *cache = is_sps ? &s->sps : &s->pps;
    if (nal->bytes < (is_sps ? 4u : 2u) || nal->bytes > UINT16_MAX)
        return fail_with(EPROTO);

    if (cache->bytes == nal->bytes && memcmp(cache->data, nal->data, nal->bytes) == 0)
        return 0;

    uint8_t *copy = realloc(cache->data, nal->bytes);
    if (!copy)
        return -1;
    memcpy(copy, nal->data, nal->bytes);
    cache->data = copy;
    cache->bytes = nal->bytes;
    if (s->mux)
        s->headers_changed = true;
    return 0;
}

static int write_at(int64_t offset, const void *data, size_t bytes, void *arg)
{
    struct mp4_segmenter *s = arg;
    const unsigned char *p = data;
    if (s->io_error)
        return 1;
    if (offset < 0 || (uint64_t)bytes > (uint64_t)(INT64_MAX - offset)) {
        s->io_error = EOVERFLOW;
        return 1;
    }

    while (bytes) {
        ssize_t written = pwrite(s->fd, p, bytes, (off_t)offset);
        if (written < 0 && errno == EINTR)
            continue;
        if (written <= 0) {
            s->io_error = written < 0 ? errno : EIO;
            return 1;
        }
        p += written;
        offset += written;
        bytes -= (size_t)written;
    }
    return 0;
}

static int mux_status(struct mp4_segmenter *s, int status)
{
    if (s->io_error)
        return fail_with(s->io_error);
    if (status == MP4E_STATUS_OK)
        return 0;
    return fail_with(status == MP4E_STATUS_NO_MEMORY ? ENOMEM : EIO);
}

static int start_segment(struct mp4_segmenter *s, uint64_t source_us)
{
    s->segment.start_us = source_us;
    s->segment.end_us = source_us;
    int count = snprintf(s->segment.file, sizeof(s->segment.file),
                         "video-%06u.mp4", s->segment.sequence);
    if (count < 0 || (size_t)count >= sizeof(s->segment.file))
        return fail_with(EOVERFLOW);

    s->fd = session_store_open_part(s->store, s->segment.file);
    if (s->fd < 0)
        return -1;

    s->io_error = 0;
    s->mux = MP4E_open(0, 0, s, write_at);
    if (!s->mux)
        return fail_with(s->io_error ? s->io_error : ENOMEM);

    MP4E_track_t track = {0};
    track.track_media_kind = e_video;
    memcpy(track.language, "und", 4);
    track.object_type_indication = MP4_OBJECT_TYPE_AVC;
    track.time_scale = MP4_TIMESCALE;
    track.u.v.width = s->width;
    track.u.v.height = s->height;

    s->track = MP4E_add_track(s->mux, &track);
    if (s->track < 0)
        return mux_status(s, s->track);
    if (mux_status(s, MP4E_set_sps(s->mux, s->track, s->sps.data,
                                   (int)s->sps.bytes)) < 0)
        return -1;
    if (mux_status(s, MP4E_set_pps(s->mux, s->track, s->pps.data,
                                   (int)s->pps.bytes)) < 0)
        return -1;

    s->headers_changed = false;
    return 0;
}

static int seal_segment(struct mp4_segmenter *s)
{
    int status = MP4E_close(s->mux);
    s->mux = NULL;
    int saved = mux_status(s, status) < 0 ? errno : 0;

    if (!saved && fsync(s->fd) < 0)
        saved = errno;
    if (close(s->fd) < 0 && !saved)
        saved = errno;
    s->fd = -1;

    if (saved)
        return fail_with(saved);

    if (session_store_submit(s->store, &s->segment) < 0)
        return -1;
    ++s->segment.sequence;
    return 0;
}

static uint64_t time90k(uint64_t us)
{
    /* 90 kHz is nine ticks per 100 microseconds. Round each sample boundary. */
    return (us / 100) * 9 + (us % 100 * 9 + 50) / 100;
}

static int write_sample(struct mp4_segmenter *s, uint64_t end_us)
{
    if (end_us <= s->sample_pts)
        return fail_with(EPROTO);

    uint64_t begin_ticks = time90k(s->sample_pts - s->segment.start_us);
    uint64_t end_ticks = time90k(end_us - s->segment.start_us);
    uint64_t duration = end_ticks - begin_ticks;
    if (!duration || duration > INT_MAX)
        return fail_with(ERANGE);

    int kind = s->sample_idr ? MP4E_SAMPLE_RANDOM_ACCESS : MP4E_SAMPLE_DEFAULT;
    int rc = MP4E_put_sample(s->mux, s->track, s->sample.data,
                            (int)s->sample.bytes, (int)duration, kind);
    if (mux_status(s, rc) < 0)
        return -1;

    s->segment.end_us = end_us;
    s->sample.bytes = 0;
    return 0;
}

static int prepare_sample(struct mp4_segmenter *s, const uint8_t *data,
                          size_t bytes, size_t sample_bytes,
                          uint64_t source_us, bool idr)
{
    if (s->sample_capacity < sample_bytes) {
        uint8_t *buffer = realloc(s->sample.data, sample_bytes);
        if (!buffer)
            return -1;
        s->sample.data = buffer;
        s->sample_capacity = sample_bytes;
    }

    /* MP4 sample data uses 32-bit big-endian NAL lengths in place of start codes.
       SPS/PPS live in avcC; all slices of this picture stay in the same sample. */
    size_t cursor = 0;
    uint8_t *out = s->sample.data;
    struct h264_nal nal;
    while (next_nal(data, bytes, &cursor, &nal)) {
        if (!is_vcl(nal.type) && nal.type != H264_SEI)
            continue;
        uint32_t size = (uint32_t)nal.bytes;
        *out++ = (uint8_t)(size >> 24);
        *out++ = (uint8_t)(size >> 16);
        *out++ = (uint8_t)(size >> 8);
        *out++ = (uint8_t)size;
        memcpy(out, nal.data, size);
        out += size;
    }
    s->sample.bytes = sample_bytes;
    s->sample_pts = source_us;
    s->sample_idr = idr;
    return 0;
}

static int handle_packet(struct mp4_segmenter *s, const uint8_t *data,
                         size_t bytes, uint64_t source_us)
{
    bool found_nal = false, picture = false, idr = false;
    size_t cursor = 0, sample_bytes = 0;
    struct h264_nal nal;
    while (next_nal(data, bytes, &cursor, &nal)) {
        found_nal = true;
        if (nal.type == H264_SPS || nal.type == H264_PPS) {
            if (cache_header(s, &nal) < 0)
                return -1;
        } else if (is_vcl(nal.type) || nal.type == H264_SEI) {
            if (sample_bytes > INT_MAX - 4u ||
                nal.bytes > INT_MAX - 4u - sample_bytes)
                return fail_with(EOVERFLOW);
            sample_bytes += 4 + nal.bytes;
            if (is_vcl(nal.type))
                picture = true;
            if (nal.type == H264_IDR)
                idr = true;
        }
    }
    if (!found_nal)
        return fail_with(EPROTO);
    if (!picture)
        return 0;
    if (!s->mux && (!idr || !s->sps.bytes || !s->pps.bytes))
        return 0;
    if (s->headers_changed && !idr)
        return fail_with(EPROTO);

    /* The next picture supplies the previous sample's actual source duration.
       At rollover the preceding file ends at the new IDR boundary. */
    if (s->sample.bytes && write_sample(s, source_us) < 0)
        return -1;
    if (s->mux && idr &&
        (s->headers_changed || source_us - s->segment.start_us >= s->interval_us) &&
        seal_segment(s) < 0)
        return -1;
    if (!s->mux && start_segment(s, source_us) < 0)
        return -1;
    return prepare_sample(s, data, bytes, sample_bytes, source_us, idr);
}

int mp4_segmenter_create(struct mp4_segmenter **out, struct session_store *store,
                         unsigned width, unsigned height, unsigned fps,
                         uint64_t interval_us)
{
    if (!out || !store || !width || !height || width > UINT16_MAX ||
        height > UINT16_MAX || !fps || fps > MP4_TIMESCALE || !interval_us)
        return fail_with(EINVAL);

    struct mp4_segmenter *s = calloc(1, sizeof(*s));
    if (!s)
        return -1;
    s->store = store;
    s->width = width;
    s->height = height;
    s->interval_us = interval_us;
    s->nominal_us = (1000000u + fps / 2) / fps;
    s->segment.track = RECORD_VIDEO;
    s->fd = -1;
    *out = s;
    return 0;
}

int mp4_segmenter_packet(struct mp4_segmenter *s, const uint8_t *data,
                         size_t bytes, uint64_t source_us)
{
    if (s->error)
        return fail_with(s->error);
    if (!data || !bytes || s->finished)
        return fail_with(EINVAL);
    if (handle_packet(s, data, bytes, source_us) < 0) {
        s->error = errno;
        return -1;
    }
    return 0;
}

int mp4_segmenter_finish(struct mp4_segmenter *s)
{
    if (s->error)
        return fail_with(s->error);
    if (s->finished)
        return 0;
    if (!s->mux || !s->sample.bytes)
        return fail_with(ENODATA);
    if (s->sample_pts > UINT64_MAX - s->nominal_us)
        return fail_with(EOVERFLOW);

    if (write_sample(s, s->sample_pts + s->nominal_us) < 0 ||
        seal_segment(s) < 0) {
        s->error = errno;
        return -1;
    }
    s->finished = true;
    return 0;
}

void mp4_segmenter_destroy(struct mp4_segmenter *s)
{
    if (!s)
        return;
    int saved = errno;
    if (s->mux) {
        /* Release minimp4's index without publishing an interrupted part. */
        s->io_error = ECANCELED;
        MP4E_close(s->mux);
    }
    if (s->fd >= 0)
        close(s->fd);
    free(s->sps.data);
    free(s->pps.data);
    free(s->sample.data);
    free(s);
    errno = saved;
}
