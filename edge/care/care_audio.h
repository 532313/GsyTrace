#ifndef GSY_CARE_AUDIO_H
#define GSY_CARE_AUDIO_H
#include <stddef.h>
#include <stdint.h>

enum { CARE_AUDIO_RATE = 16000 };
struct care_audio;
struct care_audio *care_audio_start(void);
void care_audio_stop(struct care_audio *audio);
/* Zero-fill unavailable samples and return the number actually captured. */
size_t care_audio_read(void *audio, uint64_t first_us, int16_t *out, size_t count);
#endif
