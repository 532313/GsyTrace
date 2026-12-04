#include "control.h"

#include <errno.h>
#include <fcntl.h>
#include <json-c/json.h>
#include <poll.h>
#include <stdint.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>

#define IO_TIMEOUT_MS 1500

static int64_t monotonic_ms(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0)
        return -1;
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static int wait_io(int fd, short events, int64_t deadline)
{
    struct pollfd peer = {.fd = fd, .events = events};
    for (;;)
    {
        int64_t now = monotonic_ms();
        if (now < 0)
            return -1;
        if (now >= deadline)
        {
            errno = ETIMEDOUT;
            return -1;
        }
        int result = poll(&peer, 1, (int)(deadline - now));
        if (result > 0)
            return 0;
        if (result < 0 && errno != EINTR)
            return -1;
    }
}

int control_cloexec(int fd)
{
    int flags = fcntl(fd, F_GETFD);
    if (flags < 0)
        return -1;
    return fcntl(fd, F_SETFD, flags | FD_CLOEXEC);
}

int control_read_line(int fd, char *line, size_t capacity)
{
    if (capacity < 2)
    {
        errno = EINVAL;
        return -1;
    }
    int64_t now = monotonic_ms();
    if (now < 0)
        return -1;
    int64_t deadline = now + IO_TIMEOUT_MS;
    size_t used = 0;
    for (;;)
    {
        if (wait_io(fd, POLLIN, deadline) < 0)
            return -1;
        char chunk[128];
        ssize_t count = recv(fd, chunk, sizeof(chunk), MSG_DONTWAIT);
        if (count < 0)
        {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)
                continue;
            return -1;
        }
        if (count == 0)
        {
            errno = EPROTO;
            return -1;
        }
        for (ssize_t i = 0; i < count; ++i)
        {
            if (chunk[i] == '\n')
            {
                line[used] = '\0';
                return 0;
            }
            if (chunk[i] == '\0' || used == capacity - 1)
            {
                errno = chunk[i] == '\0' ? EPROTO : EMSGSIZE;
                return -1;
            }
            line[used++] = chunk[i];
        }
    }
}

int control_write_line(int fd, const char *line)
{
    char message[CONTROL_LINE_SIZE];
    size_t length = strlen(line);
    if (length >= sizeof(message) || memchr(line, '\n', length))
    {
        errno = EINVAL;
        return -1;
    }
    memcpy(message, line, length);
    message[length++] = '\n';

    int64_t now = monotonic_ms();
    if (now < 0)
        return -1;
    int64_t deadline = now + IO_TIMEOUT_MS;
    size_t sent = 0;
    while (sent < length)
    {
        if (wait_io(fd, POLLOUT, deadline) < 0)
            return -1;
        ssize_t count = send(fd, message + sent, length - sent,
                             MSG_DONTWAIT | MSG_NOSIGNAL);
        if (count > 0)
        {
            sent += (size_t)count;
            continue;
        }
        if (count < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK))
            continue;
        if (count == 0)
            errno = EPIPE;
        return -1;
    }
    return 0;
}

struct json_object *control_parse_json(const char *line)
{
    size_t length = strlen(line);
    if (length >= CONTROL_LINE_SIZE)
        return NULL;

    struct json_tokener *parser = json_tokener_new_ex(16);
    if (!parser)
        return NULL;
    json_tokener_set_flags(parser, JSON_TOKENER_STRICT);
    struct json_object *object = json_tokener_parse_ex(parser, line, (int)length + 1);
    if (json_tokener_get_error(parser) != json_tokener_success ||
        json_tokener_get_parse_end(parser) != length ||
        !json_object_is_type(object, json_type_object))
    {
        json_object_put(object);
        object = NULL;
    }
    json_tokener_free(parser);
    return object;
}
