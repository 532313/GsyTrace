#define _FILE_OFFSET_BITS 64
#define MINIMP4_IMPLEMENTATION
#include "minimp4.h"

#include <stdio.h>
#include <stdlib.h>

static int write_at(int64_t offset, const void *data, size_t bytes, void *arg)
{
    FILE *out = arg;
    if (fseeko(out, offset, SEEK_SET) != 0)
        return 1;
    return fwrite(data, 1, bytes, out) != bytes;
}

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr, "usage: %s camera.h264 packets.txt output.mp4\n", argv[0]);
        return 2;
    }

    FILE *in = fopen(argv[1], "rb");
    FILE *index = fopen(argv[2], "r");
    FILE *out = fopen(argv[3], "wb+");
    if (!in || !index || !out) {
        perror("open");
        return 2;
    }

    MP4E_mux_t *mux = MP4E_open(0, 0, out, write_at);
    mp4_h26x_writer_t writer = {0};
    if (!mux || mp4_h26x_write_init(&writer, mux, 1920, 1080, 0) != 0)
        return 3;

    const unsigned limit = 4 * 1024 * 1024;
    unsigned char *frame = malloc(limit);
    if (!frame)
        return 4;

    long long offset;
    unsigned bytes;
    unsigned count = 0;
    while (fscanf(index, "%lld %u", &offset, &bytes) == 2) {
        if (offset < 0 || bytes == 0 || bytes > limit ||
            fseeko(in, offset, SEEK_SET) != 0 ||
            fread(frame, 1, bytes, in) != bytes)
            return 5;

        if (mp4_h26x_write_nal(&writer, frame, bytes, 3600) != 0)
            return 6;
        ++count;
    }

    free(frame);
    mp4_h26x_write_close(&writer);
    int rc = MP4E_close(mux);
    if (fclose(out) != 0)
        rc = 1;
    fclose(index);
    fclose(in);

    printf("packets=%u close=%d\n", count, rc);
    return rc != 0 || count != 125;
}
