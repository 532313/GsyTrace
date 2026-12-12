#define _POSIX_C_SOURCE 200809L
#include "care_stream.h"
#include "care_record.h"
#include <curl/curl.h>
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

volatile sig_atomic_t care_stop;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t wake = PTHREAD_COND_INITIALIZER;
static bool finished;
static unsigned long long produced, replaced, accepted, errors;
static struct {
    unsigned char *data;
    size_t size;
    uint64_t pts;
    unsigned long long seq;
} pending;
static CURL *client;
static struct curl_slist *common;
static char stream_id[37], boot_id[37], authorization[192];
static char endpoint[512];

static void stop(int sig)
{
    (void)sig;
    care_stop = 1;
}

uint64_t care_now_us(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000 + now.tv_nsec / 1000;
}

int care_queue_jpeg(const unsigned char *data, size_t bytes, uint64_t pts)
{
    if (bytes < 4 || bytes > CARE_JPEG_LIMIT || data[0] != 0xff || data[1] != 0xd8)
        return -1;
    unsigned char *copy = malloc(bytes);
    if (!copy)
        return -1;
    memcpy(copy, data, bytes);
    pthread_mutex_lock(&lock);
    if (pending.data) {
        free(pending.data);
        ++replaced;
    }
    pending.data = copy;
    pending.size = bytes;
    pending.pts = pts;
    pending.seq = ++produced;
    pthread_cond_signal(&wake);
    pthread_mutex_unlock(&lock);
    return 0;
}

static size_t discard(char *data, size_t size, size_t count, void *arg)
{
    (void)data;
    (void)arg;
    return size * count;
}

static void *upload(void *arg)
{
    const bool replaying = *(const bool *)arg;
    uint64_t last_clock = 0;
    for (;;) {
        pthread_mutex_lock(&lock);
        while (!pending.data && !finished)
            pthread_cond_wait(&wake, &lock);
        if (!pending.data || (finished && care_stop)) {
            pthread_mutex_unlock(&lock);
            break;
        }
        unsigned char *data = pending.data;
        size_t size = pending.size;
        uint64_t pts = pending.pts;
        unsigned long long seq = pending.seq;
        pending.data = NULL;
        pthread_mutex_unlock(&lock);

        char timestamp[64], sequence[64];
        snprintf(timestamp, sizeof(timestamp), "X-Gsy-Frame-Us: %" PRIu64, pts);
        snprintf(sequence, sizeof(sequence), "X-Gsy-Frame-Seq: %llu", seq);
        /* libcurl borrows this list until the synchronous transfer returns. */
        struct curl_slist seq_header = {.data = sequence, .next = common};
        struct curl_slist time_header = {.data = timestamp, .next = &seq_header};
        /* Send time is independent of capture PTS and of the panel's poll loop.
         * Older Hubs ignore the extra header. A replay cannot anchor the camera. */
        char clock_value[96];
        struct curl_slist clock_header = {.data = clock_value, .next = &time_header};
        uint64_t now = care_now_us();
        bool sync = !replaying && (!last_clock || now - last_clock >= 5000000);
        if (sync)
            snprintf(clock_value, sizeof(clock_value), "X-Gsy-Clock: %s %" PRIu64, boot_id, now);
        curl_easy_setopt(client, CURLOPT_HTTPHEADER, sync ? &clock_header : &time_header);
        curl_easy_setopt(client, CURLOPT_POSTFIELDSIZE, (long)size);
        curl_easy_setopt(client, CURLOPT_POSTFIELDS, data);
        CURLcode rc = curl_easy_perform(client);
        long status = 0;
        curl_easy_getinfo(client, CURLINFO_RESPONSE_CODE, &status);
        curl_easy_setopt(client, CURLOPT_HTTPHEADER, NULL);
        curl_easy_setopt(client, CURLOPT_POSTFIELDS, NULL);
        free(data);
        if (rc == CURLE_OK && status >= 200 && status < 300) {
            if (!accepted || errors || (accepted+1)%80 == 0)
                fprintf(stderr, "STREAM_ACK seq=%llu pts_us=%" PRIu64 " ack_us=%" PRIu64 " bytes=%zu\n",
                        seq, pts, care_now_us(), size);
            if (sync)
                last_clock = now;
            ++accepted;
            errors = 0;
        } else {
            last_clock = 0;
            if (++errors == 1 || errors % 40 == 0)
                fprintf(stderr, "STREAM_OFFLINE seq=%llu curl=%d http=%ld\n", seq, (int)rc, status);
        }
    }
    return NULL;
}

static int read_line(const char *path, char *buf, size_t cap)
{
    FILE *fp = fopen(path, "r");
    if (!fp)
        return -1;
    bool read = fgets(buf, cap, fp) != NULL;
    int next = fgetc(fp);
    fclose(fp);
    if (!read || next != EOF)
        return -1;
    buf[strcspn(buf, "\r\n")] = 0;
    return 0;
}

static int header(const char *name, const char *value)
{
    char line[320];
    if (snprintf(line, sizeof(line), "%s%s", name, value) >= (int)sizeof(line))
        return -1;
    struct curl_slist *list = curl_slist_append(common, line);
    if (!list)
        return -1;
    common = list;
    return 0;
}

static int setup(const char *source)
{
    const char *base = getenv("GSY_CARE_HUB_URL"), *path = getenv("GSY_CARE_BOARD_TOKEN_FILE");
    char token[148], boot[64], id[64];
    if (!base || !path || read_line(path, token, sizeof(token)) < 0 ||
        strlen(token) < 16 || strlen(token) > 128 ||
        strspn(token, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-") != strlen(token))
        return -1;
    if (read_line("/proc/sys/kernel/random/boot_id", boot, sizeof(boot)) < 0 ||
        read_line("/proc/sys/kernel/random/uuid", id, sizeof(id)) < 0 || strlen(id) != 36 || strlen(boot) != 36)
        return -1;
    strcpy(stream_id, id);
    strcpy(boot_id, boot);
    snprintf(authorization, sizeof(authorization), "Authorization: Bearer %s", token);
    if (snprintf(endpoint, sizeof(endpoint), "%s/api/care/frame", base) >= (int)sizeof(endpoint) ||
        header("", authorization) || header("Content-Type: ", "image/jpeg") ||
        header("Expect:", "") || header("X-Gsy-Boot-Id: ", boot) ||
        header("X-Gsy-Stream-Id: ", id) || header("X-Gsy-Source: ", source))
        return -1;
    client = curl_easy_init();
    if (!client)
        return -1;
    curl_easy_setopt(client, CURLOPT_URL, endpoint);
    curl_easy_setopt(client, CURLOPT_PROTOCOLS, (long)(CURLPROTO_HTTP | CURLPROTO_HTTPS));
    curl_easy_setopt(client, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(client, CURLOPT_NOPROXY, "*");
    curl_easy_setopt(client, CURLOPT_CONNECTTIMEOUT_MS, 700L);
    curl_easy_setopt(client, CURLOPT_TIMEOUT_MS, 1200L);
    curl_easy_setopt(client, CURLOPT_WRITEFUNCTION, discard);
    return 0;
}

static int load_frame(const char *name, unsigned char *data, size_t *length)
{
    FILE *f = fopen(name, "rb");
    if (!f)
        return -1;
    *length = fread(data, 1, CARE_JPEG_LIMIT, f);
    bool ok = !ferror(f) && fgetc(f) == EOF;
    fclose(f);
    return ok ? 0 : -1;
}

static int replay(const char *manifest, uint64_t origin)
{
    FILE *rows = fopen(manifest, "r");
    if (!rows) {
        perror(manifest);
        return 1;
    }
    unsigned char *buf = malloc(CARE_JPEG_LIMIT);
    int result = 1;
    int64_t previous = -1;
    char row[512], path[PATH_MAX];
    const char *slash = strrchr(manifest, '/');
    size_t prefix = slash ? (size_t)(slash + 1 - manifest) : 0;
    if (!buf || prefix >= sizeof(path))
        goto done;
    memcpy(path, manifest, prefix);
    while (!care_stop && fgets(row, sizeof(row), rows)) {
        char *tab = strchr(row, '\t');
        if (!tab || row[0] < '0' || row[0] > '9')
            goto done;
        char *end;
        errno = 0;
        int64_t pts = strtoll(row, &end, 10);
        if (errno || end != tab || (previous < 0 && pts != 0) || pts <= previous || pts > 24LL*3600*1000000)
            goto done;
        char *name = tab + 1;
        name[strcspn(name, "\r\n")] = 0;
        if (!*name || strchr(name, '/') || strcmp(name, ".") == 0 || strcmp(name, "..") == 0 ||
            strlen(name) + prefix >= sizeof(path))
            goto done;
        strcpy(path + prefix, name);
        size_t bytes;
        if (load_frame(path, buf, &bytes) < 0)
            goto done;
        uint64_t deadline = origin + (uint64_t)pts;
        uint64_t now;
        while (!care_stop && (now = care_now_us()) < deadline) {
            uint64_t wait = deadline - now;
            if (wait > 100000) wait = 100000;
            struct timespec interval = {0, (long)wait * 1000};
            nanosleep(&interval, NULL);
        }
        if (!care_stop && care_queue_jpeg(buf, bytes, deadline) < 0)
            goto done;
        previous = pts;
    }
    result = ferror(rows) || previous < 0;
done:
    if (result)
        fprintf(stderr, "invalid replay manifest or JPEG at source %s\n", manifest);
    free(buf);
    fclose(rows);
    return result;
}

int main(int argc, char **argv)
{
    bool test = argc == 3 && strcmp(argv[1], "--replay") == 0;
    if (argc != 1 && !test) {
        fprintf(stderr, "usage: care-stream [--replay frames.tsv]\n");
        return 2;
    }
    signal(SIGINT, stop);
    signal(SIGTERM, stop);
    signal(SIGPIPE, SIG_IGN);
    if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK)
        return 1;
    int result = 1;
    const char *source = test ? "replay" : "camera";
    if (setup(source) < 0) {
        fprintf(stderr, "invalid care-stream configuration or board identity\n");
        goto done;
    }
    pthread_t sender;
    if (pthread_create(&sender, NULL, upload, &test) != 0)
        goto done;
    uint64_t origin = care_now_us();
    fprintf(stderr, "STREAM_START source=%s stream=%s origin_us=%" PRIu64 "\n", source, stream_id, origin);
    struct care_record *record = NULL;
    if (!test) {
        record = care_record_start(getenv("GSY_CARE_HUB_URL"), authorization, boot_id, stream_id,
                                   "/mnt/sdcard", CARE_WIDTH, CARE_HEIGHT, CARE_FPS);
        if (!record)
            fprintf(stderr, "CARE_CLIP history could not be started\n");
    }
    result = test ? replay(argv[2], origin) : care_camera(record);
    pthread_mutex_lock(&lock);
    finished = true;
    pthread_cond_signal(&wake);
    pthread_mutex_unlock(&lock);
    pthread_join(sender, NULL);
    care_record_stop(record);
    free(pending.data);
    fprintf(stderr, "STREAM_END produced=%llu sent=%llu replaced=%llu\n", produced, accepted, replaced);
    if (test && (!accepted || errors))
        result = 1;
done:
    if (client)
        curl_easy_cleanup(client);
    curl_slist_free_all(common);
    curl_global_cleanup();
    return result;
}
