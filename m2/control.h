#ifndef GSYTRACE_M2_CONTROL_H
#define GSYTRACE_M2_CONTROL_H

#include <stddef.h>

#ifndef CONTROL_DIR
#define CONTROL_DIR "/tmp/gsytrace-m2"
#endif
#define CONTROL_SOCKET CONTROL_DIR "/rec.sock"
#define CONTROL_LINE_SIZE 1024

struct json_object;

int control_serve(void);
int control_cloexec(int fd);
int control_read_line(int fd, char *line, size_t capacity);
int control_write_line(int fd, const char *line);
struct json_object *control_parse_json(const char *line);

#endif
