#ifndef GSYTRACE_M2_WAV_SEGMENTER_H
#define GSYTRACE_M2_WAV_SEGMENTER_H

#include "session_store.h"
#include <stdint.h>
#include <stdio.h>

enum { AUDIO_SAMPLE_RATE = 16000 };

struct wav_segmenter {
    struct session_store *store;
    FILE *out;
    struct recording_segment segment;
    uint64_t origin_us;
    uint64_t total_samples;
    uint32_t segment_samples;
};

void wav_segmenter_init(struct wav_segmenter *s, struct session_store *store);
int wav_segmenter_write(struct wav_segmenter *s, const int16_t *samples,
                       size_t count, uint64_t first_sample_us);
int wav_segmenter_finish(struct wav_segmenter *s);
void wav_segmenter_destroy(struct wav_segmenter *s);

#endif
