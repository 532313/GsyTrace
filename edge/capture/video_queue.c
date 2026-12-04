#include "video_queue.h"
#include <stdlib.h>

int video_queue_init(struct video_queue *q)
{
    *q = (struct video_queue){0};
    int rc = pthread_mutex_init(&q->mutex, NULL);
    if (rc != 0)
        return rc;

    rc = pthread_cond_init(&q->ready, NULL);
    if (rc != 0)
        pthread_mutex_destroy(&q->mutex);
    return rc;
}

enum video_push_result video_queue_try_push(struct video_queue *q,
                                            struct video_packet *packet)
{
    pthread_mutex_lock(&q->mutex);
    enum video_push_result result;

    if (q->closed) {
        result = VIDEO_PUSH_CLOSED;
    } else if (q->count == VIDEO_QUEUE_MAX_PACKETS ||
               packet->bytes > VIDEO_QUEUE_MAX_BYTES - q->bytes) {
        result = VIDEO_PUSH_FULL;
    } else {
        size_t tail = (q->head + q->count) % VIDEO_QUEUE_MAX_PACKETS;
        q->slots[tail] = *packet;
        ++q->count;
        q->bytes += packet->bytes;
        *packet = (struct video_packet){0};
        pthread_cond_signal(&q->ready);
        result = VIDEO_PUSH_OK;
    }

    pthread_mutex_unlock(&q->mutex);
    return result;
}

bool video_queue_pop(struct video_queue *q, struct video_packet *packet)
{
    pthread_mutex_lock(&q->mutex);
    while (q->count == 0 && !q->closed)
        pthread_cond_wait(&q->ready, &q->mutex);

    if (q->count == 0) {
        pthread_mutex_unlock(&q->mutex);
        return false;
    }

    *packet = q->slots[q->head];
    q->slots[q->head] = (struct video_packet){0};
    q->head = (q->head + 1) % VIDEO_QUEUE_MAX_PACKETS;
    --q->count;
    q->bytes -= packet->bytes;

    pthread_mutex_unlock(&q->mutex);
    return true;
}

void video_queue_close(struct video_queue *q)
{
    pthread_mutex_lock(&q->mutex);
    q->closed = true;
    pthread_cond_broadcast(&q->ready);
    pthread_mutex_unlock(&q->mutex);
}

void video_queue_destroy(struct video_queue *q)
{
    video_queue_close(q);
    struct video_packet packet;
    while (video_queue_pop(q, &packet))
        free(packet.data);
    pthread_cond_destroy(&q->ready);
    pthread_mutex_destroy(&q->mutex);
}
