#include "video_queue.h"
#undef NDEBUG
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>

static struct video_packet packet_of(size_t bytes, uint64_t pts)
{
    struct video_packet packet = {
        .data = malloc(bytes),
        .bytes = bytes,
        .pts = pts
    };
    assert(packet.data != NULL);
    return packet;
}

static void push(struct video_queue *q, size_t bytes, uint64_t pts)
{
    struct video_packet packet = packet_of(bytes, pts);
    assert(video_queue_try_push(q, &packet) == VIDEO_PUSH_OK);
    assert(packet.data == NULL);
}

static void expect_pop(struct video_queue *q, uint64_t pts)
{
    struct video_packet packet;
    assert(video_queue_pop(q, &packet));
    assert(packet.pts == pts);
    free(packet.data);
}

static void *empty_reader(void *arg)
{
    struct video_packet packet;
    assert(!video_queue_pop(arg, &packet));
    return NULL;
}

int main(void)
{
    struct video_queue q;
    struct video_packet packet;
    assert(video_queue_init(&q) == 0);

    for (unsigned i = 0; i < VIDEO_QUEUE_MAX_PACKETS; ++i)
        push(&q, 1, i);

    packet = packet_of(1, VIDEO_QUEUE_MAX_PACKETS);
    assert(video_queue_try_push(&q, &packet) == VIDEO_PUSH_FULL);
    assert(packet.data != NULL);
    expect_pop(&q, 0);
    assert(video_queue_try_push(&q, &packet) == VIDEO_PUSH_OK);

    for (unsigned i = 1; i <= VIDEO_QUEUE_MAX_PACKETS; ++i)
        expect_pop(&q, i);
    puts("PASS packet limit and FIFO wraparound");

    push(&q, VIDEO_QUEUE_MAX_BYTES / 2, 100);
    push(&q, VIDEO_QUEUE_MAX_BYTES / 2, 101);
    packet = packet_of(1, 102);
    assert(video_queue_try_push(&q, &packet) == VIDEO_PUSH_FULL);
    video_queue_close(&q);
    assert(video_queue_try_push(&q, &packet) == VIDEO_PUSH_CLOSED);
    free(packet.data);

    expect_pop(&q, 100);
    expect_pop(&q, 101);
    assert(!video_queue_pop(&q, &packet));
    video_queue_destroy(&q);
    puts("PASS byte limit and close-drain");

    assert(video_queue_init(&q) == 0);
    pthread_t thread;
    assert(pthread_create(&thread, NULL, empty_reader, &q) == 0);
    video_queue_close(&q);
    assert(pthread_join(thread, NULL) == 0);
    video_queue_destroy(&q);
    puts("PASS empty reader exits on close");

    return 0;
}
