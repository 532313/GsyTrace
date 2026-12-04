#ifndef GSY_CARE_RECORD_H
#define GSY_CARE_RECORD_H

#include <stddef.h>
#include <stdint.h>

struct care_record;

struct care_record *care_record_start(const char *base, const char *authorization,
                                      const char *boot, const char *stream, const char *mountpoint,
                                      unsigned width, unsigned height, unsigned fps);
void care_record_frame(struct care_record *record, const unsigned char *jpeg,
                       size_t bytes, uint64_t pts_us);
void care_record_stop(struct care_record *record);

#endif
