#define _GNU_SOURCE
#include "preview_receiver.h"
#include "care_stream.h"
#include "src/libs/tjpgd/tjpgd.h"

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

enum { PIXELS = CARE_PREVIEW_WIDTH * CARE_PREVIEW_HEIGHT, PREVIEW_STALE_US = 1500000 };

struct preview_packet {
    uint64_t pts_us;
    uint8_t jpeg[CARE_JPEG_LIMIT];
};

struct care_preview {
    int fd, directory;
    pthread_t worker;
    pthread_mutex_t lock;
    atomic_bool stopping;
    unsigned front;
    uint64_t last_us;
    struct preview_packet packet;
    uint16_t images[2][PIXELS];
};

struct decoder_io {
    const uint8_t *input;
    size_t left;
    uint16_t *pixels;
};

static uint64_t now_us(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000 + now.tv_nsec / 1000;
}

static size_t read_jpeg(JDEC *jpeg, uint8_t *buffer, size_t bytes)
{
    struct decoder_io *io = jpeg->device;
    if (bytes > io->left)
        bytes = io->left;
    if (buffer)
        memcpy(buffer, io->input, bytes);
    io->input += bytes;
    io->left -= bytes;
    return bytes;
}

static int write_rgb565(JDEC *jpeg, void *bitmap, JRECT *block)
{
    struct decoder_io *io = jpeg->device;
    const uint8_t *bgr = bitmap;
    unsigned width = block->right - block->left + 1;
    if (block->right >= CARE_WIDTH || block->bottom >= CARE_HEIGHT)
        return 0;
    /* The pinned LVGL decoder emits BGR888 one MCU at a time. Sample its rows and
       columns directly into the 320x180 display buffer without a full RGB image. */
    for (unsigned y = (block->top + 1U) & ~1U; y <= block->bottom; y += 2) {
        const uint8_t *line = bgr + (y - block->top) * width * 3;
        uint16_t *pixels = io->pixels + (y / 2) * CARE_PREVIEW_WIDTH;
        for (unsigned x = (block->left + 1U) & ~1U; x <= block->right; x += 2) {
            const uint8_t *color = line + (x - block->left) * 3;
            pixels[x / 2] = (uint16_t)((color[2] >> 3) << 11 | (color[1] >> 2) << 5 | color[0] >> 3);
        }
    }
    return 1;
}

static bool decode(const uint8_t *jpeg, size_t bytes, uint16_t *pixels)
{
    if (bytes < 4 || jpeg[0] != 0xff || jpeg[1] != 0xd8)
        return false;
    uint32_t scratch[4096 / sizeof(uint32_t)];
    struct decoder_io io = {.input = jpeg, .left = bytes, .pixels = pixels};
    JDEC decoder;
    return jd_prepare(&decoder, read_jpeg, scratch, sizeof(scratch), &io) == JDR_OK &&
           decoder.width == CARE_WIDTH && decoder.height == CARE_HEIGHT &&
           jd_decomp(&decoder, write_rgb565, 0) == JDR_OK;
}

static ssize_t latest_packet(struct care_preview *p)
{
    ssize_t latest = 0;
    for (unsigned i = 0; i < 16; ++i) {
        ssize_t got = recv(p->fd, &p->packet, sizeof(p->packet), MSG_DONTWAIT | MSG_TRUNC);
        if (got < 0)
            break;
        latest = got;
    }
    return latest;
}

static void *receive_frames(void *argument)
{
    struct care_preview *p = argument;
    struct pollfd wait = {.fd = p->fd, .events = POLLIN};
    while (!atomic_load(&p->stopping)) {
        if (poll(&wait, 1, 200) <= 0 || !(wait.revents & POLLIN))
            continue;
        ssize_t bytes = latest_packet(p);
        uint64_t pts = p->packet.pts_us, now = now_us();
        if (bytes <= (ssize_t)sizeof(pts) || bytes > (ssize_t)sizeof(p->packet) ||
            !pts || pts > now + PREVIEW_STALE_US || now > pts + PREVIEW_STALE_US)
            continue;
        unsigned back = p->front ^ 1U;
        if (!decode(p->packet.jpeg, (size_t)bytes - sizeof(pts), p->images[back]))
            continue;
        pthread_mutex_lock(&p->lock);
        p->front = back;
        p->last_us = pts;
        pthread_mutex_unlock(&p->lock);
    }
    return NULL;
}

static int open_endpoint(int *directory)
{
    int folder = open(CARE_PREVIEW_DIR, O_DIRECTORY | O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    struct stat info;
    if (folder < 0)
        return -1;
    if (fstat(folder, &info) < 0 || info.st_uid != geteuid() || (info.st_mode & 0022) ||
        flock(folder, LOCK_EX | LOCK_NB) < 0) {
        close(folder);
        return -1;
    }
    int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd >= 0) {
        struct sockaddr_un name = {.sun_family = AF_UNIX, .sun_path = CARE_PREVIEW_SOCKET};
        int existing = lstat(CARE_PREVIEW_SOCKET, &info);
        bool clear = existing < 0 ? errno == ENOENT
                       : S_ISSOCK(info.st_mode) && info.st_uid == geteuid() &&
                         unlink(CARE_PREVIEW_SOCKET) == 0;
        if (clear && bind(fd, (struct sockaddr *)&name, sizeof(name)) == 0) {
            if (chmod(CARE_PREVIEW_SOCKET, 0600) == 0) {
                *directory = folder;
                return fd;
            }
            unlink(CARE_PREVIEW_SOCKET);
        }
        close(fd);
    }
    close(folder);
    return -1;
}

struct care_preview *care_preview_open(void)
{
    struct care_preview *p = calloc(1, sizeof(*p));
    if (!p)
        return NULL;
    p->fd = open_endpoint(&p->directory);
    if (p->fd >= 0) {
        atomic_init(&p->stopping, false);
        if (pthread_mutex_init(&p->lock, NULL) == 0) {
            if (pthread_create(&p->worker, NULL, receive_frames, p) == 0)
                return p;
            pthread_mutex_destroy(&p->lock);
        }
        close(p->fd);
        unlink(CARE_PREVIEW_SOCKET);
        close(p->directory);
    }
    free(p);
    return NULL;
}

enum care_preview_state care_preview_poll(struct care_preview *p, uint16_t *pixels,
                                          size_t pixel_count, uint64_t *cursor_us)
{
    if (!p || !pixels || pixel_count < PIXELS || !cursor_us)
        return CARE_PREVIEW_OFFLINE;
    if (pthread_mutex_trylock(&p->lock) != 0)
        return CARE_PREVIEW_UNCHANGED;
    enum care_preview_state state = CARE_PREVIEW_OFFLINE;
    if (p->last_us && now_us() <= p->last_us + PREVIEW_STALE_US) {
        state = CARE_PREVIEW_UNCHANGED;
        if (*cursor_us != p->last_us) {
            memcpy(pixels, p->images[p->front], sizeof(p->images[p->front]));
            *cursor_us = p->last_us;
            state = CARE_PREVIEW_UPDATED;
        }
    }
    pthread_mutex_unlock(&p->lock);
    return state;
}

void care_preview_close(struct care_preview *p)
{
    if (!p)
        return;
    atomic_store(&p->stopping, true);
    pthread_join(p->worker, NULL);
    pthread_mutex_destroy(&p->lock);
    close(p->fd);
    unlink(CARE_PREVIEW_SOCKET);
    close(p->directory);
    free(p);
}
