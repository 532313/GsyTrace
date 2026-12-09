#ifndef GSY_CARE_AVI_H
#define GSY_CARE_AVI_H

#include <stddef.h>
#include <stdint.h>

struct care_avi;
typedef size_t (*care_pcm_reader)(void *, uint64_t, int16_t *, size_t);

struct care_avi_info {
    uint64_t first_us, last_us;
    uint32_t frames, missing_slots, coalesced_frames, missing_samples;
};

/* Use a new, empty file opened for writing without O_APPEND. The fd is borrowed. */
struct care_avi *care_avi_open(int fd, unsigned width, unsigned height,
                              unsigned fps, uint32_t max_slots, care_pcm_reader read_pcm, void *audio);
/* Compatible with care_history_frame_fn. The first frame sets the time origin. */
int care_avi_frame(void *avi, const unsigned char *jpeg, size_t bytes, uint64_t pts_us);
/* Complete the header and index. The caller syncs and publishes the file. */
int care_avi_finish(struct care_avi *avi, struct care_avi_info *info);
void care_avi_destroy(struct care_avi *avi);

#endif
