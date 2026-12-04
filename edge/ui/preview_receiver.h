#ifndef GSY_CARE_PREVIEW_RECEIVER_H
#define GSY_CARE_PREVIEW_RECEIVER_H

#include "care_preview.h"

struct care_preview;

enum care_preview_state {
    CARE_PREVIEW_OFFLINE,
    CARE_PREVIEW_UNCHANGED,
    CARE_PREVIEW_UPDATED,
};

struct care_preview *care_preview_open(void);
/* On UPDATED, copies native RGB565 pixels and updates the caller's cursor. */
enum care_preview_state care_preview_poll(struct care_preview *preview,
                                          uint16_t *pixels, size_t pixel_count,
                                          uint64_t *cursor_us);
void care_preview_close(struct care_preview *preview);

#endif
