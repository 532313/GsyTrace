#define _GNU_SOURCE
#include "care_preview.h"
#include "care_stream.h"

#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

struct care_preview_sender care_preview_sender_open(void)
{
    int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd >= 0) {
        const int capacity = CARE_JPEG_LIMIT + 1024;
        setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &capacity, sizeof(capacity));
    }
    return (struct care_preview_sender){.fd = fd};
}

void care_preview_send(struct care_preview_sender *sender, const unsigned char *jpeg,
                       size_t bytes, uint64_t pts_us)
{
    if (sender->fd < 0 || pts_us < sender->next_us || bytes > CARE_JPEG_LIMIT)
        return;
    const uint64_t interval = 1000000 / 6;
    if (!sender->next_us)
        sender->next_us = pts_us;
    sender->next_us += ((pts_us - sender->next_us) / interval + 1) * interval;

    struct sockaddr_un address = {.sun_family = AF_UNIX, .sun_path = CARE_PREVIEW_SOCKET};
    struct iovec fields[] = {{.iov_base = &pts_us, .iov_len = sizeof(pts_us)},
                             {.iov_base = (void *)jpeg, .iov_len = bytes}};
    struct msghdr frame = {.msg_name = &address, .msg_namelen = sizeof(address),
                           .msg_iov = fields, .msg_iovlen = 2};
    /* A missing or slow screen must not stall the only camera owner. */
    sendmsg(sender->fd, &frame, MSG_DONTWAIT | MSG_NOSIGNAL);
}

void care_preview_sender_close(struct care_preview_sender *sender)
{
    if (sender->fd >= 0)
        close(sender->fd);
}
