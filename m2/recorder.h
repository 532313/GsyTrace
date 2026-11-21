#ifndef GSYTRACE_M2_RECORDER_H
#define GSYTRACE_M2_RECORDER_H

#include <stdint.h>
#include <stdbool.h>
#include <stdatomic.h>

struct session_store;

struct recorder
{
    int mic;
    struct session_store *store;
    atomic_bool stop;
    atomic_bool start;
    atomic_uint ready_count;
    int video_exit;
    int audio_exit;
};

static inline bool recorder_should_stop(const struct recorder *r)
{
    return atomic_load(&r->stop);
}

uint64_t recorder_now_ms(void);
uint64_t recorder_now_us(void);
bool recorder_wait_start(struct recorder *r);

int video_capture_run(struct recorder *r);
int audio_capture_run(struct recorder *r);

#endif
