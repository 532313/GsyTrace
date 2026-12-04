#ifndef GSY_CARE_PREVIEW_H
#define GSY_CARE_PREVIEW_H

#include <stddef.h>
#include <stdint.h>

#ifndef CARE_PREVIEW_DIR
#define CARE_PREVIEW_DIR "/tmp/gsytrace-release"
#endif
#define CARE_PREVIEW_SOCKET CARE_PREVIEW_DIR "/preview.sock"

enum { CARE_PREVIEW_WIDTH = 320, CARE_PREVIEW_HEIGHT = 180 };

struct care_preview_sender {
    int fd;
    uint64_t next_us;
};

struct care_preview_sender care_preview_sender_open(void);
void care_preview_send(struct care_preview_sender *sender, const unsigned char *jpeg,
                       size_t bytes, uint64_t pts_us);
void care_preview_sender_close(struct care_preview_sender *sender);

#endif
