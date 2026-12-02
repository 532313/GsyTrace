/* RV1106 test probe: timestamp LCD title changes and a monotonic clock exchange.
 * Uses the production 320x240 RGB565 framebuffer. It reads no camera frames.
 * Compile with the RV1106 C compiler and run as "measure-panel panel" or "clock".
 */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static int64_t now_us(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0)
        return -1;
    return (int64_t)now.tv_sec * 1000000 + now.tv_nsec / 1000;
}

static int panel(void)
{
    enum { stride = 640, y_begin = 22, y_end = 70 };
    uint8_t rows[(y_end - y_begin) * stride];
    int fd = open("/dev/fb0", O_RDONLY);
    if (fd < 0) {
        perror("open framebuffer");
        return 1;
    }
    uint32_t previous = 0;
    struct timespec interval = {.tv_nsec = 20000000};
    for (;;) {
        int64_t start = now_us();
        if (pread(fd, rows, sizeof(rows), y_begin * stride) != sizeof(rows)) {
            perror("read title rows");
            close(fd);
            return 1;
        }
        uint32_t digest = UINT32_C(2166136261);
        for (size_t i = 0; i < sizeof(rows); ++i)
            digest = (digest ^ rows[i]) * UINT32_C(16777619);
        if (digest != previous) {
            printf("%lld %08x\n", (long long)start, (unsigned)digest);
            previous = digest;
        }
        while (nanosleep(&interval, &interval) < 0 && errno == EINTR)
            ;
        interval.tv_sec = 0;
        interval.tv_nsec = 20000000;
    }
}

int main(int argc, char **argv)
{
    setvbuf(stdout, NULL, _IOLBF, 0);
    if (argc == 2 && !strcmp(argv[1], "panel"))
        return panel();
    if (argc == 2 && !strcmp(argv[1], "clock")) {
        char line[16];
        while (fgets(line, sizeof(line), stdin))
            printf("%lld\n", (long long)now_us());
        return 0;
    }
    fprintf(stderr, "usage: measure-panel panel|clock\n");
    return 2;
}
