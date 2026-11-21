#ifndef GSYTRACE_M2_MP4_SEGMENTER_H
#define GSYTRACE_M2_MP4_SEGMENTER_H

#include <stddef.h>
#include <stdint.h>

struct session_store;
struct mp4_segmenter;

int mp4_segmenter_create(struct mp4_segmenter **out, struct session_store *store,
                         unsigned width, unsigned height, unsigned fps,
                         uint64_t interval_us);
/* The caller owns the packet. VCL packets are complete, ordered access units. */
int mp4_segmenter_packet(struct mp4_segmenter *s, const uint8_t *data,
                         size_t bytes, uint64_t source_us);
int mp4_segmenter_finish(struct mp4_segmenter *s);
void mp4_segmenter_destroy(struct mp4_segmenter *s);

#endif
