#include "wav_segmenter.h"

#include <errno.h>
#include <string.h>
#include <unistd.h>

enum {
    WAV_SEGMENT_SAMPLES = AUDIO_SAMPLE_RATE * 10,
    WAV_HEADER_BYTES = 44
};

static void le32(unsigned char *out, uint32_t value)
{
    for (unsigned i = 0; i < 4; ++i)
        out[i] = (unsigned char)(value >> (8 * i));
}

static int write_header(FILE *out, uint32_t samples)
{
    unsigned char header[WAV_HEADER_BYTES] = {0};
    const uint32_t bytes = samples * sizeof(int16_t);

    memcpy(header, "RIFF", 4);
    le32(header + 4, 36 + bytes);
    memcpy(header + 8, "WAVEfmt ", 8);
    le32(header + 16, 16);
    header[20] = 1;                   /* PCM */
    header[22] = 1;                   /* mono */
    le32(header + 24, AUDIO_SAMPLE_RATE);
    le32(header + 28, AUDIO_SAMPLE_RATE * sizeof(int16_t));
    header[32] = sizeof(int16_t);
    header[34] = 16;
    memcpy(header + 36, "data", 4);
    le32(header + 40, bytes);

    if (fwrite(header, 1, sizeof(header), out) != sizeof(header))
        return -1;
    return 0;
}

static uint64_t sample_time(const struct wav_segmenter *s)
{
    return s->origin_us + s->total_samples * 1000000u / AUDIO_SAMPLE_RATE;
}

void wav_segmenter_init(struct wav_segmenter *s, struct session_store *store)
{
    *s = (struct wav_segmenter){.store = store, .segment = {.track = RECORD_AUDIO}};
}

static int open_segment(struct wav_segmenter *s)
{
    s->segment.start_us = sample_time(s);
    int n = snprintf(s->segment.file, sizeof(s->segment.file),
                     "audio-%06u.wav", s->segment.sequence);
    if (n < 0 || (size_t)n >= sizeof(s->segment.file)) {
        errno = ENAMETOOLONG;
        return -1;
    }

    int fd = session_store_open_part(s->store, s->segment.file);
    if (fd < 0)
        return -1;
    s->out = fdopen(fd, "wb");
    if (!s->out) {
        int error = errno;
        close(fd);
        errno = error;
        return -1;
    }
    return write_header(s->out, 0);
}

static int seal_segment(struct wav_segmenter *s)
{
    int error = 0;
    if (fseeko(s->out, 0, SEEK_SET) != 0 ||
        write_header(s->out, s->segment_samples) < 0 ||
        fflush(s->out) != 0 || fsync(fileno(s->out)) != 0)
        error = errno ? errno : EIO;
    if (fclose(s->out) != 0 && !error)
        error = errno ? errno : EIO;
    s->out = NULL;

    if (error) {
        errno = error;
        return -1;
    }

    s->segment.end_us = sample_time(s);
    if (session_store_submit(s->store, &s->segment) != 0)
        return -1;
    ++s->segment.sequence;
    s->segment_samples = 0;
    return 0;
}

int wav_segmenter_write(struct wav_segmenter *s, const int16_t *samples,
                       size_t count, uint64_t first_sample_us)
{
    if (s->total_samples == 0)
        s->origin_us = first_sample_us;

    while (count > 0) {
        if (!s->out && open_segment(s) != 0)
            return -1;

        size_t take = WAV_SEGMENT_SAMPLES - s->segment_samples;
        if (take > count)
            take = count;

        /* Capture and deployment use little-endian S16_LE. */
        if (fwrite(samples, sizeof(*samples), take, s->out) != take)
            return -1;

        s->segment_samples += (uint32_t)take;
        s->total_samples += take;
        samples += take;
        count -= take;
        if (s->segment_samples == WAV_SEGMENT_SAMPLES && seal_segment(s) != 0)
            return -1;
    }
    return 0;
}

int wav_segmenter_finish(struct wav_segmenter *s)
{
    return s->out ? seal_segment(s) : 0;
}

void wav_segmenter_destroy(struct wav_segmenter *s)
{
    if (s->out) {
        fclose(s->out);
        s->out = NULL;
    }
}
