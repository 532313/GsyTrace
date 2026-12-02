#ifndef GSY_CARE_STREAM_H
#define GSY_CARE_STREAM_H

#include <stddef.h>
#include <stdint.h>
#include <signal.h>

#define CARE_JPEG_LIMIT (256U * 1024U)
extern volatile sig_atomic_t care_stop;

uint64_t care_now_us(void);
int care_queue_jpeg(const unsigned char *data, size_t bytes, uint64_t pts);
int care_camera(void);

#endif
