#define _FILE_OFFSET_BITS 64
#define _POSIX_C_SOURCE 200809L
#include "care_avi.h"
#include "care_audio.h"

#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

enum { HEADER_SIZE = 224, AUDIO_HEADER = 100, FRAME_HEADER_SIZE = 8, INDEX_ROW_SIZE = 16 };

struct avi_index {
    uint32_t offset, size;
};

struct care_avi {
    int fd, error;
    unsigned width, height, fps;
    uint32_t position, slots, max_slots, largest;
    uint64_t last_input_us;
    care_pcm_reader read_pcm;
    void *audio;
    uint32_t entries, movi_offset;
    bool finished;
    struct care_avi_info info;
    struct avi_index *index;
};

static int fail(struct care_avi *a, int error)
{
    if (!a->error)
        a->error = error;
    errno = a->error;
    return -1;
}

static void le16(unsigned char *out, uint16_t value)
{
    out[0] = (unsigned char)value;
    out[1] = (unsigned char)(value >> 8);
}

static void le32(unsigned char *out, uint32_t value)
{
    le16(out, (uint16_t)value);
    le16(out + 2, (uint16_t)(value >> 16));
}

static int write_at(struct care_avi *a, const unsigned char *data, size_t bytes,
                    uint32_t offset)
{
    while (bytes) {
        ssize_t done = pwrite(a->fd, data, bytes, offset);
        if (done < 0 && errno == EINTR)
            continue;
        if (done <= 0)
            return fail(a, done < 0 ? errno : EIO);
        data += done;
        bytes -= (size_t)done;
        offset += (uint32_t)done;
    }
    return 0;
}

struct care_avi *care_avi_open(int fd, unsigned width, unsigned height,
                              unsigned fps, uint32_t max_slots, care_pcm_reader read_pcm, void *audio)
{
    if (!width || !height || width > INT16_MAX || height > INT16_MAX || !fps ||
        (read_pcm && fps != 8) || fps > 120 || !max_slots || max_slots > (UINT32_MAX - HEADER_SIZE - 8) / 48) {
        errno = EINVAL;
        return NULL;
    }
    struct stat status;
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fstat(fd, &status) < 0)
        return NULL;
    if ((flags & O_ACCMODE) == O_RDONLY || (flags & O_APPEND) ||
        !S_ISREG(status.st_mode) || status.st_size) {
        errno = EINVAL;
        return NULL;
    }
    struct care_avi *a = calloc(1, sizeof(*a));
    if (!a)
        return NULL;
    a->index = calloc((size_t)max_slots * (read_pcm ? 2 : 1), sizeof(*a->index));
    if (!a->index) {
        free(a);
        return NULL;
    }
    a->fd = fd;
    a->width = width;
    a->height = height;
    a->fps = fps;
    a->max_slots = max_slots;
    a->read_pcm = read_pcm;
    a->audio = audio;
    a->position = HEADER_SIZE + (read_pcm ? AUDIO_HEADER : 0);
    a->movi_offset = a->position - 4;
    return a;
}

static int write_chunk(struct care_avi *a, const char type[4], const unsigned char *data, uint32_t size)
{
    unsigned char header[FRAME_HEADER_SIZE];
    memcpy(header, type, 4);
    const unsigned char padding = 0;
    le32(header + 4, size);
    if (write_at(a, header, sizeof(header), a->position) < 0 ||
        (size && write_at(a, data, size, a->position + sizeof(header)) < 0) ||
        ((size & 1) && write_at(a, &padding, 1, a->position + sizeof(header) + size) < 0))
        return -1;
    a->index[a->entries++] = (struct avi_index){a->position - a->movi_offset, size};
    a->position += sizeof(header) + size + (size & 1);
    return 0;
}

static int write_frame(struct care_avi *a, const unsigned char *data, uint32_t size)
{
    if (write_chunk(a, "00dc", data, size) < 0)
        return -1;
    if (a->read_pcm) {
        int16_t pcm[CARE_AUDIO_RATE / 8];
        const unsigned samples = CARE_AUDIO_RATE / a->fps;
        uint64_t start = a->info.first_us + (uint64_t)a->slots * 1000000 / a->fps;
        size_t captured = a->read_pcm(a->audio, start, pcm, samples);
        a->info.missing_samples += samples - captured;
        if (write_chunk(a, "01wb", (const unsigned char *)pcm, samples * sizeof(*pcm)) < 0)
            return -1;
    }
    ++a->slots;
    return 0;
}

int care_avi_frame(void *context, const unsigned char *jpeg, size_t bytes, uint64_t pts_us)
{
    struct care_avi *a = context;
    if (a->error || a->finished || !jpeg || bytes < 4 || jpeg[0] != 0xff ||
        jpeg[1] != 0xd8 || pts_us <= a->last_input_us)
        return fail(a, EINVAL);
    if (bytes > UINT32_MAX - HEADER_SIZE)
        return fail(a, EFBIG);
    if (!a->info.frames)
        a->info.first_us = pts_us;
    a->last_input_us = pts_us;
    uint64_t elapsed = pts_us - a->info.first_us;
    if (elapsed > (uint64_t)a->max_slots * 1000000 / a->fps)
        return fail(a, EFBIG);
    uint64_t slot = (elapsed * a->fps + 500000) / 1000000;
    if (slot < a->slots) {
        ++a->info.coalesced_frames;
        return 0;
    }
    uint64_t length = (uint64_t)a->position + (slot + 1 - a->slots) * FRAME_HEADER_SIZE +
                      bytes + (bytes & 1) + 8 + (slot + 1) * INDEX_ROW_SIZE;
    if (a->read_pcm)
        length += (slot + 1 - a->slots) * (8 + 2 * CARE_AUDIO_RATE / a->fps) +
                  (slot + 1) * INDEX_ROW_SIZE;
    if (slot >= a->max_slots || length > UINT32_MAX)
        return fail(a, EFBIG);
    /* AVI drop records preserve time across gaps. No image is written for a gap. */
    while (a->slots < slot) {
        if (write_frame(a, NULL, 0) < 0)
            return -1;
        ++a->info.missing_slots;
    }
    if (write_frame(a, jpeg, (uint32_t)bytes) < 0)
        return -1;
    if (bytes > a->largest)
        a->largest = (uint32_t)bytes;
    ++a->info.frames;
    a->info.last_us = pts_us;
    return 0;
}

static int write_header(struct care_avi *a, uint32_t media_end, uint32_t file_end)
{
    unsigned char h[HEADER_SIZE + AUDIO_HEADER] = {0};
    memcpy(h, "RIFF", 4);
    le32(h + 4, file_end - 8);
    memcpy(h + 8, "AVI LIST", 8);
    le32(h + 16, 192 + (a->read_pcm ? AUDIO_HEADER : 0));
    memcpy(h + 20, "hdrlavih", 8);
    le32(h + 28, 56);
    le32(h + 32, 1000000 / a->fps);
    uint64_t max_bytes_per_second = (uint64_t)a->largest * a->fps + (a->read_pcm ? 2 * CARE_AUDIO_RATE : 0);
    le32(h + 36, max_bytes_per_second < UINT32_MAX ? (uint32_t)max_bytes_per_second : UINT32_MAX);
    le32(h + 44, 0x10); /* AVIF_HASINDEX */
    le32(h + 48, a->slots);
    le32(h + 56, a->read_pcm ? 2 : 1);
    le32(h + 60, a->largest);
    le32(h + 64, a->width);
    le32(h + 68, a->height);

    memcpy(h + 88, "LIST", 4);
    le32(h + 92, 116);
    memcpy(h + 96, "strlstrh", 8);
    le32(h + 104, 56);
    memcpy(h + 108, "vidsMJPG", 8);
    le32(h + 128, 1);
    le32(h + 132, a->fps);
    le32(h + 140, a->slots);
    le32(h + 144, a->largest);
    le32(h + 148, UINT32_MAX);
    le16(h + 160, (uint16_t)a->width);
    le16(h + 162, (uint16_t)a->height);

    memcpy(h + 164, "strf", 4);
    le32(h + 168, 40);
    le32(h + 172, 40);
    le32(h + 176, a->width);
    le32(h + 180, a->height);
    le16(h + 184, 1);
    le16(h + 186, 24);
    memcpy(h + 188, "MJPG", 4);
    le32(h + 192, a->width * a->height * 3);

    if (a->read_pcm) {
        unsigned char *audio = h + 212;
        memcpy(audio, "LIST", 4);
        le32(audio + 4, AUDIO_HEADER - 8);
        memcpy(audio + 8, "strlstrh", 8);
        le32(audio + 16, 56);
        memcpy(audio + 20, "auds", 4);
        le32(audio + 40, 1);
        le32(audio + 44, CARE_AUDIO_RATE);
        le32(audio + 52, a->slots * (CARE_AUDIO_RATE / a->fps));
        le32(audio + 56, 2 * CARE_AUDIO_RATE / a->fps);
        le32(audio + 60, UINT32_MAX);
        le32(audio + 64, 2);
        memcpy(audio + 76, "strf", 4);
        le32(audio + 80, 16);
        le16(audio + 84, 1); /* PCM */
        le16(audio + 86, 1);
        le32(audio + 88, CARE_AUDIO_RATE);
        le32(audio + 92, 2 * CARE_AUDIO_RATE);
        le16(audio + 96, 2);
        le16(audio + 98, 16);
    }
    memcpy(h + a->movi_offset - 8, "LIST", 4);
    le32(h + a->movi_offset - 4, media_end - a->movi_offset);
    memcpy(h + a->movi_offset, "movi", 4);
    return write_at(a, h, a->movi_offset + 4, 0);
}

int care_avi_finish(struct care_avi *a, struct care_avi_info *info)
{
    if (a->finished) {
        if (info)
            *info = a->info;
        return 0;
    }
    if (a->error || !a->info.frames)
        return fail(a, ENODATA);
    unsigned char idx[8] = "idx1";
    le32(idx + 4, a->entries * INDEX_ROW_SIZE);
    uint32_t media_end = a->position;
    if (write_at(a, idx, sizeof(idx), a->position) < 0)
        return -1;
    a->position += sizeof(idx);
    for (size_t i = 0; i < a->entries; ++i) {
        const struct avi_index *entry = &a->index[i];
        unsigned char row[INDEX_ROW_SIZE] = "00dc";
        if (a->read_pcm && (i % 2))
            memcpy(row, "01wb", 4);
        le32(row + 4, entry->size ? 0x10 : 0);
        le32(row + 8, entry->offset);
        le32(row + 12, entry->size);
        if (write_at(a, row, sizeof(row), a->position) < 0)
            return -1;
        a->position += sizeof(row);
    }
    if (write_header(a, media_end, a->position) < 0)
        return -1;
    a->finished = true;
    if (info)
        *info = a->info;
    return 0;
}

void care_avi_destroy(struct care_avi *a)
{
    if (a) {
        free(a->index);
        free(a);
    }
}
