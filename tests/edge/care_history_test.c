#include "care_history.h"

#undef NDEBUG
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdio.h>

static const char stream[] = "2babdbe4-ec5d-43a9-98ca-f43449a03651";
static const char next_stream[] = "ff222773-cd54-44b7-9c38-536cc65d9ccd";

static struct care_history *history(size_t frames, size_t bytes, uint64_t retention)
{
    struct care_history *h = care_history_create(frames, bytes, retention, 150);
    assert(h && care_history_reset(h, stream) == 0);
    return h;
}

static int capture(struct care_history *h, uint64_t pts)
{
    unsigned char jpeg[64] = {(unsigned char)(pts / 100)};
    return care_history_push(h, jpeg, sizeof(jpeg), pts);
}

struct observed {
    uint64_t pts[8];
    size_t count;
};

static int collect(void *ctx, const unsigned char *data, size_t bytes, uint64_t pts)
{
    struct observed *o = ctx;
    assert(bytes == 64 && data[0] == pts / 100);
    assert(o->count < sizeof(o->pts) / sizeof(o->pts[0]));
    o->pts[o->count++] = pts;
    return 0;
}

static void coverage_and_stream(void)
{
    struct care_history *h = history(8, 4096, 800);
    assert(care_history_visit(h, stream, 100, 400, NULL, NULL) == CARE_HISTORY_WAIT);
    assert(capture(h, 100) == 0 && capture(h, 200) == 0 && capture(h, 300) == 0);
    assert(capture(h, 200) == -1 && errno == EINVAL);
    struct observed o = {0};
    assert(care_history_visit(h, stream, 150, 350, collect, &o) == CARE_HISTORY_WAIT);
    assert(!o.count && capture(h, 400) == 0);
    assert(care_history_visit(h, stream, 150, 350, collect, &o) == CARE_HISTORY_COMPLETE);
    assert(o.count == 2 && o.pts[0] == 200 && o.pts[1] == 300);
    assert(care_history_visit(h, stream, 1, 350, NULL, NULL) == CARE_HISTORY_INCOMPLETE);
    assert(care_history_visit(h, stream, 130, 170, NULL, NULL) == CARE_HISTORY_INCOMPLETE);
    assert(care_history_reset(h, next_stream) == 0);
    assert(care_history_visit(h, stream, 100, 200, NULL, NULL) == CARE_HISTORY_WRONG_STREAM);
    assert(capture(h, 100) == 0);
    assert(care_history_visit(h, next_stream, 100, 200, NULL, NULL) == CARE_HISTORY_WAIT);
    care_history_destroy(h);
}

static void gaps_and_limits(void)
{
    struct care_history *h = history(8, 4096, 360);
    assert(capture(h, 100) == 0 && capture(h, 280) == 0);
    assert(care_history_visit(h, stream, 100, 280, NULL, NULL) == CARE_HISTORY_INCOMPLETE);
    assert(capture(h, 400) == 0);
    assert(care_history_visit(h, stream, 280, 400, NULL, NULL) == CARE_HISTORY_COMPLETE);
    assert(capture(h, 500) == 0);
    assert(care_history_visit(h, stream, 100, 400, NULL, NULL) == CARE_HISTORY_INCOMPLETE);
    care_history_destroy(h);

    h = history(2, 4096, 800);
    assert(capture(h, 100) == 0 && capture(h, 200) == 0 && capture(h, 300) == 0);
    assert(care_history_visit(h, stream, 100, 300, NULL, NULL) == CARE_HISTORY_INCOMPLETE);
    assert(care_history_visit(h, stream, 200, 300, NULL, NULL) == CARE_HISTORY_COMPLETE);
    care_history_destroy(h);

    unsigned char oversize[1024] = {0};
    h = history(8, 1024, 800);
    assert(capture(h, 100) == 0);
    assert(care_history_push(h, oversize, sizeof(oversize), 120) == -1 && errno == ENOSPC);
    assert(capture(h, 140) == 0);
    assert(care_history_visit(h, stream, 100, 140, NULL, NULL) == CARE_HISTORY_INCOMPLETE);
    care_history_destroy(h);
}

struct reentrant_visit {
    struct care_history *history;
    struct observed frames;
};

static int capture_while_reading(void *ctx, const unsigned char *data,
                                 size_t bytes, uint64_t pts)
{
    struct reentrant_visit *active = ctx;
    if (pts == 100) {
        /* The reader holds both frames, so the producer cannot exceed the cap. */
        assert(capture(active->history, 300) == -1 && errno == ENOSPC);
        assert(care_history_visit(active->history, stream, 100, 200, collect,
                                  &active->frames) == CARE_HISTORY_ERROR && errno == EBUSY);
    }
    return collect(&active->frames, data, bytes, pts);
}

static void shared_memory_budget(void)
{
    struct care_history *h = history(8, 200, 800);
    assert(capture(h, 100) == 0 && capture(h, 200) == 0);
    struct reentrant_visit active = {.history = h};
    assert(care_history_visit(h, stream, 100, 200, capture_while_reading,
                              &active) == CARE_HISTORY_COMPLETE);
    assert(active.frames.count == 2 && active.frames.pts[1] == 200);
    assert(care_history_visit(h, stream, 100, 300, NULL, NULL) == CARE_HISTORY_INCOMPLETE);
    assert(capture(h, 400) == 0 && capture(h, 500) == 0);
    assert(care_history_visit(h, stream, 400, 500, NULL, NULL) == CARE_HISTORY_COMPLETE);
    care_history_destroy(h);
}

static int evict_while_reading(void *ctx, const unsigned char *data,
                               size_t bytes, uint64_t pts)
{
    struct reentrant_visit *active = ctx;
    if (pts == 100)
        assert(capture(active->history, 500) == 0);
    return collect(&active->frames, data, bytes, pts);
}

static void eviction_during_visit(void)
{
    struct care_history *h = history(3, 300, 350);
    assert(capture(h, 100) == 0 && capture(h, 200) == 0 && capture(h, 300) == 0);
    struct reentrant_visit active = {.history = h};
    assert(care_history_visit(h, stream, 100, 200, evict_while_reading,
                              &active) == CARE_HISTORY_COMPLETE);
    assert(active.frames.count == 2 && active.frames.pts[1] == 200);
    assert(care_history_visit(h, stream, 100, 200, NULL, NULL) == CARE_HISTORY_INCOMPLETE);
    care_history_destroy(h);
}

int main(void)
{
    coverage_and_stream();
    gaps_and_limits();
    shared_memory_budget();
    eviction_during_visit();
    puts("care_history tests passed");
    return 0;
}
