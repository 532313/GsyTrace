#ifndef GSYTRACE_M2_VIDEO_QUEUE_H
#define GSYTRACE_M2_VIDEO_QUEUE_H

#include <pthread.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define VIDEO_QUEUE_MAX_PACKETS 64u
#define VIDEO_QUEUE_MAX_BYTES (4u * 1024u * 1024u)

struct video_packet {
    unsigned char *data;
    size_t bytes;
    uint64_t pts;
};

enum video_push_result {
    VIDEO_PUSH_OK,
    VIDEO_PUSH_FULL,
    VIDEO_PUSH_CLOSED
};

struct video_queue {
    pthread_mutex_t mutex;
    pthread_cond_t ready;
    struct video_packet slots[VIDEO_QUEUE_MAX_PACKETS];
    size_t head;
    size_t count;
    size_t bytes;
    bool closed;
};

int video_queue_init(struct video_queue *q);
enum video_push_result video_queue_try_push(struct video_queue *q,
                                            struct video_packet *packet);
bool video_queue_pop(struct video_queue *q, struct video_packet *packet);
void video_queue_close(struct video_queue *q);
void video_queue_destroy(struct video_queue *q);

#endif
