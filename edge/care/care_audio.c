#define _POSIX_C_SOURCE 200809L
#include "care_audio.h"
#include "care_stream.h"
#include <alsa/asoundlib.h>
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { CAPACITY = CARE_AUDIO_RATE * 42, BLOCK = 320 };

struct care_audio {
    pthread_t worker;
    pthread_mutex_t lock;
    atomic_bool stop;
    uint64_t end;
    int16_t pcm[CAPACITY];
    unsigned char valid[CAPACITY];
};

static uint64_t sample_tick(uint64_t us)
{
    return us / 1000000 * CARE_AUDIO_RATE + us % 1000000 * CARE_AUDIO_RATE / 1000000;
}

static void append(struct care_audio *a, uint64_t first, const int16_t *stereo, size_t count)
{
    pthread_mutex_lock(&a->lock);
    if (first > a->end && first - a->end >= CAPACITY)
        memset(a->valid, 0, sizeof(a->valid));
    else
        for (uint64_t i = a->end; i < first; ++i)
            a->valid[i % CAPACITY] = 0;
    for (size_t i = 0; i < count; ++i) {
        uint64_t pos = first + i;
        if (pos < a->end)
            continue;
        a->pcm[pos % CAPACITY] = stereo[2 * i]; /* Board MIC0 */
        a->valid[pos % CAPACITY] = 1;
    }
    if (first + count > a->end)
        a->end = first + count;
    pthread_mutex_unlock(&a->lock);
}

size_t care_audio_read(void *arg, uint64_t first_us, int16_t *out, size_t count)
{
    struct care_audio *a = arg;
    uint64_t first = sample_tick(first_us);
    size_t found = 0;
    memset(out, 0, count * sizeof(*out));
    pthread_mutex_lock(&a->lock);
    for (size_t i = 0; i < count; ++i) {
        uint64_t pos = first + i;
        if (pos < a->end && a->end - pos <= CAPACITY && a->valid[pos % CAPACITY]) {
            out[i] = a->pcm[pos % CAPACITY];
            ++found;
        }
    }
    pthread_mutex_unlock(&a->lock);
    return found;
}

static int capture(struct care_audio *a)
{
    snd_pcm_t *pcm;
    int rc = snd_pcm_open(&pcm, "hw:0,0", SND_PCM_STREAM_CAPTURE, SND_PCM_NONBLOCK);
    if (rc < 0)
        return rc;
    rc = snd_pcm_set_params(pcm, SND_PCM_FORMAT_S16_LE, SND_PCM_ACCESS_RW_INTERLEAVED,
                            2, CARE_AUDIO_RATE, 0, 100000);
    if (rc >= 0)
        rc = snd_pcm_start(pcm);
    uint64_t next = 0;
    while (rc >= 0 && !atomic_load(&a->stop)) {
        rc = snd_pcm_wait(pcm, 100);
        if (!rc || rc == -EINTR) {
            rc = 0;
            continue;
        }
        if (rc < 0)
            break;
        int16_t stereo[2 * BLOCK];
        snd_pcm_sframes_t got = snd_pcm_readi(pcm, stereo, BLOCK);
        if (got == -EAGAIN || got == -EINTR || !got)
            continue;
        if (got < 0) {
            rc = (int)got;
            break;
        }
        snd_pcm_sframes_t delay = 0;
        if (snd_pcm_delay(pcm, &delay) < 0 || delay < 0)
            delay = 0;
        uint64_t now = sample_tick(care_now_us());
        uint64_t pending = (uint64_t)delay + (unsigned long)got;
        if (now < pending)
            continue;
        uint64_t measured = now - pending;
        /* Keep adjacent blocks contiguous while tracking long-term clock drift. */
        if (!next || measured > next + BLOCK || next > measured + BLOCK)
            next = measured;
        append(a, next, stereo, (size_t)got);
        next += (size_t)got;
    }
    snd_pcm_close(pcm);
    return rc;
}

static void *worker(void *arg)
{
    struct care_audio *a = arg;
    int previous = 0;
    while (!atomic_load(&a->stop)) {
        int rc = capture(a);
        if (rc < 0 && rc != previous)
            fprintf(stderr, "CARE_CLIP microphone: %s\n", snd_strerror(rc));
        previous = rc;
        for (int i = 0; i < 10 && !atomic_load(&a->stop); ++i)
            nanosleep(&(struct timespec){.tv_nsec = 100000000}, NULL);
    }
    return NULL;
}

struct care_audio *care_audio_start(void)
{
    struct care_audio *a = calloc(1, sizeof(*a));
    if (!a)
        return NULL;
    atomic_init(&a->stop, false);
    if (pthread_mutex_init(&a->lock, NULL) == 0) {
        if (pthread_create(&a->worker, NULL, worker, a) == 0)
            return a;
        pthread_mutex_destroy(&a->lock);
    }
    free(a);
    return NULL;
}

void care_audio_stop(struct care_audio *a)
{
    if (a) {
        atomic_store(&a->stop, true);
        pthread_join(a->worker, NULL);
        pthread_mutex_destroy(&a->lock);
        free(a);
    }
}
