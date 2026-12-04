#include "recorder.h"
#include "wav_segmenter.h"

#include <alsa/asoundlib.h>
#include <errno.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { BLOCK = 640, CHANNELS = 2, AUDIO_QUEUE_BLOCKS = 50 };

struct audio_block {
    uint64_t first_sample_us;
    size_t count;
    int16_t samples[BLOCK];
};

struct audio_queue {
    pthread_mutex_t mutex;
    pthread_cond_t ready;
    bool closed;
    size_t head;
    size_t count;
    size_t peak;
    struct audio_block blocks[AUDIO_QUEUE_BLOCKS];
};

struct audio_writer {
    struct recorder *r;
    struct audio_queue *queue;
    int result;
    uint64_t samples_written;
};

static int queue_init(struct audio_queue *q)
{
    int rc = pthread_mutex_init(&q->mutex, NULL);
    if (rc != 0)
        return rc;

    rc = pthread_cond_init(&q->ready, NULL);
    if (rc != 0)
        pthread_mutex_destroy(&q->mutex);
    return rc;
}

static void queue_close(struct audio_queue *q)
{
    pthread_mutex_lock(&q->mutex);
    q->closed = true;
    pthread_cond_broadcast(&q->ready);
    pthread_mutex_unlock(&q->mutex);
}

static int queue_push(struct audio_queue *q, const struct audio_block *block)
{
    pthread_mutex_lock(&q->mutex);
    int rc = 0;
    if (q->closed)
        rc = EPIPE;
    else if (q->count == AUDIO_QUEUE_BLOCKS)
        rc = ENOBUFS;
    else {
        size_t tail = (q->head + q->count) % AUDIO_QUEUE_BLOCKS;
        q->blocks[tail] = *block;
        ++q->count;
        if (q->count > q->peak)
            q->peak = q->count;
        pthread_cond_signal(&q->ready);
    }
    pthread_mutex_unlock(&q->mutex);
    return rc;
}

static bool queue_pop(struct audio_queue *q, struct audio_block *block)
{
    pthread_mutex_lock(&q->mutex);
    while (q->count == 0 && !q->closed)
        pthread_cond_wait(&q->ready, &q->mutex);

    bool present = q->count > 0;
    if (present) {
        *block = q->blocks[q->head];
        q->head = (q->head + 1) % AUDIO_QUEUE_BLOCKS;
        --q->count;
    }
    pthread_mutex_unlock(&q->mutex);
    return present;
}

static void *write_audio(void *opaque)
{
    struct audio_writer *w = opaque;
    struct wav_segmenter segmenter;
    struct audio_block block;
    wav_segmenter_init(&segmenter, w->r->store);

    while (queue_pop(w->queue, &block)) {
        if (wav_segmenter_write(&segmenter, block.samples, block.count,
                                block.first_sample_us) != 0)
            goto failed;
    }
    if (wav_segmenter_finish(&segmenter) != 0)
        goto failed;

    w->samples_written = segmenter.total_samples;
    w->result = 0;
    wav_segmenter_destroy(&segmenter);
    return NULL;

failed:
    perror("[audio] WAV storage");
    atomic_store(&w->r->stop, true);
    queue_close(w->queue);
    wav_segmenter_destroy(&segmenter);
    return NULL;
}

static int enable_monotonic_alsa_timestamp(snd_pcm_t *pcm)
{
    snd_pcm_sw_params_t *params;
    snd_pcm_sw_params_alloca(&params);
    int rc = snd_pcm_sw_params_current(pcm, params);
    if (rc >= 0)
        rc = snd_pcm_sw_params_set_tstamp_mode(pcm, params, SND_PCM_TSTAMP_ENABLE);
    if (rc >= 0)
        rc = snd_pcm_sw_params_set_tstamp_type(pcm, params, SND_PCM_TSTAMP_TYPE_MONOTONIC);
    if (rc >= 0)
        rc = snd_pcm_sw_params(pcm, params);
    return rc;
}

static int first_sample_timestamp(snd_pcm_t *pcm, snd_pcm_sframes_t got,
                                  bool use_alsa, uint64_t *timestamp)
{
    uint64_t pending = (uint64_t)got;
    uint64_t captured_us = 0;
    const char *source = "monotonic_read_estimate";

    snd_pcm_status_t *status;
    snd_pcm_status_alloca(&status);
    if (snd_pcm_status(pcm, status) == 0) {
        snd_pcm_sframes_t delay = snd_pcm_status_get_delay(status);
        if (delay > 0)
            pending += (uint64_t)delay;

        if (use_alsa) {
            snd_htimestamp_t stamp;
            snd_pcm_status_get_htstamp(status, &stamp);
            if (stamp.tv_sec >= 0 && stamp.tv_nsec >= 0 &&
                stamp.tv_nsec < 1000000000L)
                captured_us = (uint64_t)stamp.tv_sec * 1000000u +
                              (uint64_t)stamp.tv_nsec / 1000u;
        }
    }

    uint64_t now_us = recorder_now_us();
    if (!captured_us || captured_us > now_us || now_us - captured_us > 5000000u)
        captured_us = now_us;
    else
        source = "alsa_monotonic";

    uint64_t offset = pending * 1000000u / AUDIO_SAMPLE_RATE;
    if (captured_us <= offset) {
        errno = ERANGE;
        return -1;
    }
    *timestamp = captured_us - offset;
    fprintf(stderr, "[audio] first_sample_us=%llu clock=%s\n",
            (unsigned long long)*timestamp, source);
    return 0;
}

int audio_capture_run(struct recorder *r)
{
    snd_pcm_t *pcm = NULL;
    struct audio_queue *queue = calloc(1, sizeof(*queue));
    if (!queue) {
        perror("[audio] queue allocation");
        return 1;
    }

    int rc = queue_init(queue);
    if (rc != 0) {
        fprintf(stderr, "[audio] queue init: %s\n", strerror(rc));
        free(queue);
        return 1;
    }

    struct audio_writer writer = {.r = r, .queue = queue, .result = 1};
    pthread_t writer_tid;
    bool writer_started = false;
    uint64_t captured_samples = 0;
    int result = 1;

    rc = snd_pcm_open(&pcm, "hw:0,0", SND_PCM_STREAM_CAPTURE, SND_PCM_NONBLOCK);
    if (rc < 0)
        goto alsa_error;
    rc = snd_pcm_set_params(pcm, SND_PCM_FORMAT_S16_LE, SND_PCM_ACCESS_RW_INTERLEAVED,
                            CHANNELS, AUDIO_SAMPLE_RATE, 0, 500000);
    if (rc < 0)
        goto alsa_error;

    rc = enable_monotonic_alsa_timestamp(pcm);
    bool use_alsa_timestamp = rc >= 0;
    if (!use_alsa_timestamp)
        fprintf(stderr, "[audio] ALSA monotonic timestamp setup: %s\n", snd_strerror(rc));

    rc = pthread_create(&writer_tid, NULL, write_audio, &writer);
    if (rc != 0) {
        fprintf(stderr, "[audio] writer create: %s\n", strerror(rc));
        goto done;
    }
    writer_started = true;
    if (!recorder_wait_start(r))
        goto done;

    rc = snd_pcm_start(pcm);
    if (rc < 0)
        goto alsa_error;

    uint64_t first_sample_us = 0;
    uint64_t last_pcm_ms = recorder_now_ms();
    struct audio_block block = {0};
    int16_t stereo[BLOCK * CHANNELS];
    while (!recorder_should_stop(r)) {
        if (recorder_now_ms() - last_pcm_ms >= 2000) {
            fprintf(stderr, "[audio] no PCM for 2 seconds\n");
            goto done;
        }

        rc = snd_pcm_wait(pcm, 100);
        if (rc == 0 || rc == -EINTR)
            continue;
        if (rc < 0)
            goto alsa_error;
        if (recorder_should_stop(r))
            break;

        snd_pcm_sframes_t got = snd_pcm_readi(pcm, stereo, BLOCK);
        if (got == -EAGAIN || got == -EINTR || got == 0)
            continue;
        if (got < 0) {
            rc = (int)got;
            goto alsa_error;
        }

        last_pcm_ms = recorder_now_ms();
        if (captured_samples == 0 &&
            first_sample_timestamp(pcm, got, use_alsa_timestamp, &first_sample_us) != 0) {
            perror("[audio] timestamp first sample");
            goto done;
        }
        block.first_sample_us = first_sample_us +
                                captured_samples * 1000000u / AUDIO_SAMPLE_RATE;
        block.count = (size_t)got;
        for (snd_pcm_sframes_t i = 0; i < got; ++i)
            block.samples[i] = stereo[i * CHANNELS + r->mic];

        rc = queue_push(queue, &block);
        if (rc != 0) {
            fprintf(stderr, "[audio] queue %s\n", rc == ENOBUFS ? "full" : "closed");
            goto done;
        }
        captured_samples += (uint64_t)got;
    }

    if (captured_samples == 0) {
        fprintf(stderr, "[audio] no samples captured\n");
        goto done;
    }
    result = 0;
    goto done;

alsa_error:
    fprintf(stderr, "[audio] %s: %s (%d)\n",
            rc == -EPIPE ? "XRUN" : "ALSA", snd_strerror(rc), rc);
done:
    if (result != 0)
        atomic_store(&r->stop, true);
    if (pcm)
        snd_pcm_close(pcm);
    queue_close(queue);
    if (writer_started) {
        rc = pthread_join(writer_tid, NULL);
        if (rc != 0) {
            fprintf(stderr, "[audio] writer join: %s\n", strerror(rc));
            abort();
        }
        fprintf(stderr, "[audio] captured=%llu written=%llu queue_peak=%zu\n",
                (unsigned long long)captured_samples,
                (unsigned long long)writer.samples_written, queue->peak);
        if (writer.result != 0 || writer.samples_written != captured_samples)
            result = 1;
    }
    pthread_cond_destroy(&queue->ready);
    pthread_mutex_destroy(&queue->mutex);
    free(queue);
    return result;
}
