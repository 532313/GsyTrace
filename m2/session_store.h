#ifndef GSYTRACE_M2_SESSION_STORE_H
#define GSYTRACE_M2_SESSION_STORE_H

#include <stdbool.h>
#include <stdint.h>

enum recording_track { RECORD_VIDEO, RECORD_AUDIO };

struct recording_segment {
    enum recording_track track;
    unsigned sequence;
    char file[64];
    uint64_t start_us;
    uint64_t end_us;
};

struct session_store;

int session_store_begin(struct session_store **out, const char *mountpoint,
                        uint64_t reserve_bytes);
const char *session_store_path(const struct session_store *s);
int session_store_check(struct session_store *s);
int session_store_mark_started(struct session_store *s, uint64_t started_us);
/* Create and return a new .part descriptor for a canonical final name. */
int session_store_open_part(struct session_store *s, const char *file);
/* The writer must have flushed, synced and closed the .part first. */
int session_store_submit(struct session_store *s,
                         const struct recording_segment *segment);
/* Called by the coordinator after both track writers have stopped. */
int session_store_finish(struct session_store *s, bool completed,
                         uint64_t started_us, uint64_t ended_us);
void session_store_destroy(struct session_store *s);

#endif
