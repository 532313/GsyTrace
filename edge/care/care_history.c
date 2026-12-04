#include "care_history.h"

#include <errno.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

enum { STREAM_ID_SIZE = 37 };

struct history_frame {
    uint64_t pts_us;
    uint64_t sequence;
    size_t bytes;
    unsigned refs;
    unsigned char jpeg[];
};

struct care_history {
    pthread_mutex_t mutex;
    struct history_frame **ring, **visit;
    size_t max_frames, max_bytes, allocated, borrowed;
    size_t first, count;
    uint64_t retention_us, max_gap_us;
    uint64_t last_us, sequence;
    char stream_id[STREAM_ID_SIZE];
};

struct care_history *care_history_create(size_t max_frames, size_t max_bytes,
                                        uint64_t retention_us, uint64_t max_gap_us)
{
    if (!max_frames || max_bytes <= sizeof(struct history_frame) ||
        !retention_us || !max_gap_us) {
        errno = EINVAL;
        return NULL;
    }
    struct care_history *h = calloc(1, sizeof(*h));
    if (!h)
        return NULL;
    h->ring = calloc(max_frames, sizeof(*h->ring));
    h->visit = calloc(max_frames, sizeof(*h->visit));
    if (h->ring && h->visit) {
        int error = pthread_mutex_init(&h->mutex, NULL);
        if (!error) {
            h->max_frames = max_frames;
            h->max_bytes = max_bytes;
            h->retention_us = retention_us;
            h->max_gap_us = max_gap_us;
            return h;
        }
        errno = error;
    }
    free(h->visit);
    free(h->ring);
    free(h);
    return NULL;
}

static struct history_frame *at(const struct care_history *h, size_t i)
{
    return h->ring[(h->first + i) % h->max_frames];
}

static void release(struct care_history *h, struct history_frame *frame)
{
    if (--frame->refs == 0) {
        h->allocated -= sizeof(*frame) + frame->bytes;
        free(frame);
    }
}

static void evict_oldest(struct care_history *h)
{
    release(h, at(h, 0));
    h->first = (h->first + 1) % h->max_frames;
    --h->count;
}

void care_history_destroy(struct care_history *h)
{
    if (!h)
        return;
    while (h->count)
        evict_oldest(h);
    pthread_mutex_destroy(&h->mutex);
    free(h->visit);
    free(h->ring);
    free(h);
}

int care_history_reset(struct care_history *h, const char *stream_id)
{
    if (!stream_id || strlen(stream_id) != STREAM_ID_SIZE - 1) {
        errno = EINVAL;
        return -1;
    }
    pthread_mutex_lock(&h->mutex);
    while (h->count)
        evict_oldest(h);
    memcpy(h->stream_id, stream_id, sizeof(h->stream_id));
    h->last_us = h->sequence = 0;
    pthread_mutex_unlock(&h->mutex);
    return 0;
}

int care_history_push(struct care_history *h, const unsigned char *jpeg,
                      size_t bytes, uint64_t pts_us)
{
    if (!jpeg || !bytes || !pts_us || bytes > SIZE_MAX - sizeof(struct history_frame)) {
        errno = EINVAL;
        return -1;
    }
    size_t size = sizeof(struct history_frame) + bytes;
    int error = 0;
    pthread_mutex_lock(&h->mutex);
    if (!h->stream_id[0] || pts_us <= h->last_us) {
        error = EINVAL;
    } else {
        h->last_us = pts_us;
        ++h->sequence;
        while (h->count && pts_us - at(h, 0)->pts_us > h->retention_us)
            evict_oldest(h);
        if (size > h->max_bytes - h->borrowed) {
            error = ENOSPC;
        } else {
            while (h->count && (h->count == h->max_frames || size > h->max_bytes - h->allocated))
                evict_oldest(h);
            struct history_frame *stored = malloc(size);
            if (stored) {
                *stored = (struct history_frame){pts_us, h->sequence, bytes, 1};
                memcpy(stored->jpeg, jpeg, bytes);
                h->ring[(h->first + h->count) % h->max_frames] = stored;
                h->allocated += size;
                ++h->count;
            } else {
                error = ENOMEM;
            }
        }
    }
    pthread_mutex_unlock(&h->mutex);
    if (error) {
        errno = error;
        return -1;
    }
    return 0;
}

uint64_t care_history_latest(struct care_history *h, const char *stream_id)
{
    pthread_mutex_lock(&h->mutex);
    uint64_t latest = strcmp(h->stream_id, stream_id) == 0 ? h->last_us : 0;
    pthread_mutex_unlock(&h->mutex);
    return latest;
}

enum care_history_result care_history_visit(struct care_history *h,
                                            const char *stream_id,
                                            uint64_t first_us, uint64_t last_us,
                                            care_history_frame_fn fn, void *context)
{
    if (!stream_id || strlen(stream_id) != STREAM_ID_SIZE - 1 ||
        !first_us || first_us >= last_us) {
        errno = EINVAL;
        return CARE_HISTORY_ERROR;
    }
    pthread_mutex_lock(&h->mutex);
    if (strcmp(h->stream_id, stream_id) != 0) {
        pthread_mutex_unlock(&h->mutex);
        return CARE_HISTORY_WRONG_STREAM;
    }
    if (h->last_us < last_us) {
        pthread_mutex_unlock(&h->mutex);
        return CARE_HISTORY_WAIT;
    }
    if (fn && h->borrowed) {
        pthread_mutex_unlock(&h->mutex);
        errno = EBUSY;
        return CARE_HISTORY_ERROR;
    }

    bool complete = h->count && at(h, 0)->pts_us <= first_us &&
                    at(h, h->count - 1)->pts_us >= last_us;
    bool has_frame = false;
    size_t selected = 0;
    const struct history_frame *previous = NULL;
    for (size_t i = 0; i < h->count; ++i) {
        struct history_frame *current = at(h, i);
        if (previous && previous->pts_us < last_us && current->pts_us > first_us &&
            (current->sequence != previous->sequence + 1 ||
             current->pts_us - previous->pts_us > h->max_gap_us))
            complete = false;
        if (current->pts_us > last_us)
            break;
        if (current->pts_us >= first_us) {
            has_frame = true;
            if (fn) {
                ++current->refs;
                h->borrowed += sizeof(*current) + current->bytes;
                h->visit[selected++] = current;
            }
        }
        previous = current;
    }
    pthread_mutex_unlock(&h->mutex);

    enum care_history_result result = complete && has_frame
        ? CARE_HISTORY_COMPLETE : CARE_HISTORY_INCOMPLETE;
    /* Eviction may retire these frames, but their visit references remain. */
    for (size_t i = 0; i < selected; ++i) {
        struct history_frame *frame = h->visit[i];
        if (fn(context, frame->jpeg, frame->bytes, frame->pts_us) != 0) {
            result = CARE_HISTORY_ERROR;
            break;
        }
    }
    if (selected) {
        pthread_mutex_lock(&h->mutex);
        for (size_t i = 0; i < selected; ++i)
            release(h, h->visit[i]);
        h->borrowed = 0;
        pthread_mutex_unlock(&h->mutex);
    }
    return result;
}
