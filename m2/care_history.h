#ifndef GSY_CARE_HISTORY_H
#define GSY_CARE_HISTORY_H

#include <stddef.h>
#include <stdint.h>

struct care_history;

enum care_history_result {
    CARE_HISTORY_COMPLETE,
    CARE_HISTORY_WAIT,
    CARE_HISTORY_INCOMPLETE,
    CARE_HISTORY_WRONG_STREAM,
    CARE_HISTORY_ERROR
};

typedef int (*care_history_frame_fn)(void *context, const unsigned char *jpeg,
                                     size_t bytes, uint64_t pts_us);

/* The byte limit includes each frame's allocation, even during a visit. */
struct care_history *care_history_create(size_t max_frames, size_t max_bytes,
                                        uint64_t retention_us, uint64_t max_gap_us);
/* Call after the capture and any visitor have stopped. */
void care_history_destroy(struct care_history *history);
/* The caller switches the stream before accepting captures from a new source. */
int care_history_reset(struct care_history *history, const char *stream_id);
/* Copies the capture before returning. ENOSPC marks an observed but lost frame. */
int care_history_push(struct care_history *history, const unsigned char *jpeg,
                      size_t bytes, uint64_t pts_us);
/* Newest observed timestamp, or zero for an empty or different stream. */
uint64_t care_history_latest(struct care_history *history, const char *stream_id);

/*
 * COMPLETE and INCOMPLETE visit retained frames in the inclusive interval.
 * Missing start/end coverage, an observed lost frame or a sample gap larger
 * than max_gap_us makes the interval INCOMPLETE. WAIT means the capture
 * timeline has not reached the end yet. A NULL callback only checks coverage.
 * One visitor can run at a time. Its callback runs outside the mutex and
 * may use each frame until the callback returns. A nonzero result stops it.
 */
enum care_history_result care_history_visit(struct care_history *history,
                                            const char *stream_id,
                                            uint64_t first_us, uint64_t last_us,
                                            care_history_frame_fn frame, void *context);

#endif
