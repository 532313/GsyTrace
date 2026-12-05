#ifndef GSY_CARE_STREAM_H
#define GSY_CARE_STREAM_H

#include <stddef.h>
#include <stdint.h>
#include <signal.h>

#define CARE_JPEG_LIMIT (256U * 1024U)
enum { CARE_WIDTH = 640, CARE_HEIGHT = 360, CARE_STREAM_FPS = 15, CARE_RECORD_FPS = 8 };
struct care_record;
extern volatile sig_atomic_t care_stop;

uint64_t care_now_us(void);
int care_queue_jpeg(const unsigned char *data, size_t bytes, uint64_t pts);
int care_camera(struct care_record *record);

#endif
