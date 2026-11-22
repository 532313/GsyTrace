#include "control.h"

#include <errno.h>
#include <json-c/json.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

static const char *make_request(int argc, char **argv, char *buffer, size_t capacity)
{
    if (argc == 2 && strcmp(argv[1], "status") == 0)
        return "{\"cmd\":\"status\"}";
    if (argc == 2 && strcmp(argv[1], "stop") == 0)
        return "{\"cmd\":\"stop\"}";
    if (argc != 6 || strcmp(argv[1], "start") != 0 ||
        strcmp(argv[2], "--seconds") != 0 || strcmp(argv[4], "--mic") != 0 ||
        (strcmp(argv[5], "0") != 0 && strcmp(argv[5], "1") != 0))
        return NULL;

    char *end;
    errno = 0;
    long seconds = strtol(argv[3], &end, 10);
    if (errno || argv[3][0] < '0' || argv[3][0] > '9' ||
        *end || seconds < 1 || seconds > 300)
        return NULL;

    int length = snprintf(buffer, capacity,
                          "{\"cmd\":\"start\",\"seconds\":%ld,\"mic\":%c}",
                          seconds, argv[5][0]);
    return length >= 0 && (size_t)length < capacity ? buffer : NULL;
}

int main(int argc, char **argv)
{
#ifdef GSY_RELEASE_ID
    if (argc == 2 && strcmp(argv[1], "--version") == 0) {
        puts(GSY_RELEASE_ID);
        return 0;
    }
#endif
    char request[128];
    const char *command = make_request(argc, argv, request, sizeof(request));
    if (!command)
    {
        fprintf(stderr, "Usage: %s status | stop | start --seconds N --mic 0|1\n", argv[0]);
        return 2;
    }

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0)
    {
        perror("socket");
        return 1;
    }
    const struct timeval timeout = {.tv_sec = 2};
    if (setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) < 0)
    {
        perror("setsockopt");
        close(fd);
        return 1;
    }

    struct sockaddr_un address = {.sun_family = AF_UNIX};
    _Static_assert(sizeof(CONTROL_SOCKET) <= sizeof(address.sun_path),
                   "Unix socket path is too long");
    memcpy(address.sun_path, CONTROL_SOCKET, sizeof(CONTROL_SOCKET));
    char reply[CONTROL_LINE_SIZE];
    if (connect(fd, (struct sockaddr *)&address, sizeof(address)) < 0)
    {
        perror(CONTROL_SOCKET);
        close(fd);
        return 1;
    }
    if (control_write_line(fd, command) < 0 ||
        control_read_line(fd, reply, sizeof(reply)) < 0)
    {
        perror("control request");
        close(fd);
        return 1;
    }
    close(fd);

    struct json_object *response = control_parse_json(reply);
    struct json_object *ok;
    if (!response || !json_object_object_get_ex(response, "ok", &ok) ||
        !json_object_is_type(ok, json_type_boolean))
    {
        fprintf(stderr, "Invalid reply: %s\n", reply);
        json_object_put(response);
        return 1;
    }
    int result = json_object_get_boolean(ok) ? 0 : 1;
    json_object_put(response);
    puts(reply);
    return result;
}
