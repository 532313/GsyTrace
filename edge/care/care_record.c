#define _FILE_OFFSET_BITS 64
#define _POSIX_C_SOURCE 200809L
#include "care_record.h"
#include "care_avi.h"
#include "care_audio.h"
#include "care_history.h"
#include "care_stream.h"

#include <curl/curl.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <json-c/json.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#ifndef CARE_HISTORY_BYTES
#define CARE_HISTORY_BYTES (8U * 1024U * 1024U)
#endif

enum { WINDOW_US = 10000000, RETENTION_US = 40000000, MAX_GAP_US = 290000,
       CAPTURE_GRACE_US = 3000000, UPLOAD_LIMIT = 256 * 1024 };

struct care_record {
    struct care_history *history;
    struct care_audio *audio;
    pthread_t control, upload;
    atomic_bool stopping;
    const char *base, *authorization, *mountpoint;
    const char *boot, *stream;
    unsigned width, height, fps;
};

struct clip {
    char boot[37], stream[37];
    uint64_t first, last;
    unsigned complete;
};

struct response {
    size_t size;
    char body[16384];
};

static bool uuid(const char *value)
{
    if (!value || strlen(value) != 36)
        return false;
    for (size_t i = 0; i < 36; ++i) {
        if (i == 8 || i == 13 || i == 18 || i == 23) {
            if (value[i] != '-')
                return false;
        } else if (!strchr("0123456789abcdef", value[i])) {
            return false;
        }
    }
    return true;
}

static void wait_poll(struct care_record *r)
{
    const struct timespec step = {.tv_nsec = 250000000};
    for (int i = 0; i < 4 && !atomic_load(&r->stopping); ++i)
        nanosleep(&step, NULL);
}

static size_t response_bytes(char *data, size_t size, size_t count, void *arg)
{
    struct response *out = arg;
    size_t length = size * count;
    if (!out)
        return length;
    if (length >= sizeof(out->body) - out->size)
        return 0;
    memcpy(out->body + out->size, data, length);
    out->size += length;
    out->body[out->size] = '\0';
    return length;
}

static int should_stop(void *arg, curl_off_t a, curl_off_t b, curl_off_t c, curl_off_t d)
{
    (void)a;
    (void)b;
    (void)c;
    (void)d;
    return atomic_load(&((struct care_record *)arg)->stopping);
}

static long request(struct care_record *r, CURL *curl, const char *path,
                    struct response *response, const char *json,
                    FILE *file, curl_off_t file_bytes, const struct clip *clip)
{
    char url[640], boot[64], stream[64], first[64], last[64];
    if (snprintf(url, sizeof(url), "%s%s", r->base, path) >= (int)sizeof(url))
        return 0;
    snprintf(boot, sizeof(boot), "X-Gsy-Boot-Id: %s", clip ? clip->boot : r->boot);
    snprintf(stream, sizeof(stream), "X-Gsy-Stream-Id: %s", clip ? clip->stream : r->stream);
    struct curl_slist stream_header = {.data = stream};
    struct curl_slist boot_header = {.data = boot, .next = &stream_header};
    struct curl_slist auth_header = {.data = (char *)r->authorization, .next = &boot_header};
    struct curl_slist content = {.data = "Content-Type: application/json", .next = &auth_header};
    struct curl_slist silence_expect = {.data = "Expect:", .next = &content};
    struct curl_slist complete_header = {.next = &silence_expect};
    struct curl_slist first_header = {.data = first, .next = &complete_header};
    struct curl_slist last_header = {.data = last, .next = &first_header};
    curl_easy_reset(curl);
    curl_easy_setopt(curl, CURLOPT_URL, url);
    curl_easy_setopt(curl, CURLOPT_PROTOCOLS, (long)(CURLPROTO_HTTP | CURLPROTO_HTTPS));
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_NOPROXY, "*");
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 1000L);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, file ? 65000L : 2000L);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, response_bytes);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, response);
    curl_easy_setopt(curl, CURLOPT_NOPROGRESS, 0L);
    curl_easy_setopt(curl, CURLOPT_XFERINFOFUNCTION, should_stop);
    curl_easy_setopt(curl, CURLOPT_XFERINFODATA, r);
    if (file) {
        content.data = "Content-Type: video/x-msvideo";
        complete_header.data = clip->complete ? "X-Gsy-Clip-Complete: 1" : "X-Gsy-Clip-Complete: 0";
        snprintf(first, sizeof(first), "X-Gsy-Clip-Start-Us: %" PRIu64, clip->first);
        snprintf(last, sizeof(last), "X-Gsy-Clip-End-Us: %" PRIu64, clip->last);
        curl_easy_setopt(curl, CURLOPT_HTTPHEADER, &last_header);
        curl_easy_setopt(curl, CURLOPT_POST, 1L);
        curl_easy_setopt(curl, CURLOPT_READDATA, file);
        curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE_LARGE, file_bytes);
        curl_easy_setopt(curl, CURLOPT_MAX_SEND_SPEED_LARGE, (curl_off_t)UPLOAD_LIMIT);
    } else {
        curl_easy_setopt(curl, CURLOPT_HTTPHEADER, json ? &content : &auth_header);
        if (json)
            curl_easy_setopt(curl, CURLOPT_POSTFIELDS, json);
    }
    CURLcode result = curl_easy_perform(curl);
    long status = 0;
    if (result == CURLE_OK)
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, NULL);
    return status;
}

static int open_directory(int dir, const char *name)
{
    return openat(dir, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
}

static int disk_root(const char *mountpoint, bool create)
{
    int mount = open_directory(AT_FDCWD, mountpoint);
    if (mount < 0)
        return -1;
    struct stat a, b;
    int root = -1;
    /* Avoid falling through to the system filesystem if the removable card is absent. */
    if (fstat(mount, &a) == 0 && fstatat(mount, "..", &b, 0) == 0 && a.st_dev != b.st_dev) {
        if (!create || mkdirat(mount, "care-events", 0700) == 0 || errno == EEXIST) {
            root = open_directory(mount, "care-events");
            if (root >= 0 && create && fsync(mount) < 0) {
                close(root);
                root = -1;
            }
        }
    }
    close(mount);
    return root;
}

static void clear_stage(int root, const char *name)
{
    int dir = open_directory(root, name);
    if (dir >= 0) {
        unlinkat(dir, "clip.avi", 0);
        unlinkat(dir, "range", 0);
        close(dir);
        unlinkat(root, name, AT_REMOVEDIR);
    }
}

static bool save_metadata(int dir, const struct clip *clip)
{
    int fd = openat(dir, "range", O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    if (fd < 0)
        return false;
    bool ok = dprintf(fd, "%s %s %u %" PRIu64 " %" PRIu64 "\n",
                      clip->boot, clip->stream, clip->complete, clip->first, clip->last) >= 0 &&
              fsync(fd) == 0;
    return close(fd) == 0 && ok;
}

static bool load_metadata(int dir, struct clip *clip)
{
    int fd = openat(dir, "range", O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0)
        return false;
    FILE *f = fdopen(fd, "r");
    if (!f) {
        close(fd);
        return false;
    }
    int fields = fscanf(f, "%36s %36s %u %" SCNu64 " %" SCNu64,
                        clip->boot, clip->stream, &clip->complete, &clip->first, &clip->last);
    fclose(f);
    return fields == 5 && uuid(clip->boot) && uuid(clip->stream) && clip->complete < 2 &&
           clip->first > 0 && clip->first < clip->last;
}

struct clip_audio {
    struct care_audio *audio;
    uint64_t end_us;
};

/* The final AVI frame spans a full slot; do not include microphone samples
 * beyond the authorized event window in that slot. */
static size_t read_clip_audio(void *context, uint64_t first, int16_t *out, size_t count)
{
    struct clip_audio *clip = context;
    size_t allowed = 0;
    if (first < clip->end_us) {
        uint64_t available = (clip->end_us - first) * CARE_AUDIO_RATE / 1000000;
        allowed = available < count ? (size_t)available : count;
    }
    memset(out + allowed, 0, (count - allowed) * sizeof(*out));
    return count - allowed + care_audio_read(clip->audio, first, out, allowed);
}

/* This runs on the control worker so card latency never blocks VENC or live upload. */
static bool store_clip(struct care_record *r, int root, const char *id,
                       uint64_t first, uint64_t last, bool whole)
{
    char stage[48];
    snprintf(stage, sizeof(stage), ".part-%s", id);
    clear_stage(root, stage);
    if (mkdirat(root, stage, 0700) < 0)
        return false;
    int dir = open_directory(root, stage);
    int fd = dir < 0 ? -1 : openat(dir, "clip.avi", O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    struct clip_audio audio = {.audio = r->audio, .end_us = last};
    struct care_avi *avi = fd < 0 ? NULL : care_avi_open(fd, r->width, r->height, r->fps,
                                                      2 * WINDOW_US / 1000000 * r->fps + 4,
                                                      r->audio ? read_clip_audio : NULL, &audio);
    bool ok = false;
    if (avi) {
        enum care_history_result covered = care_history_visit(r->history, r->stream, first, last,
                                                               care_avi_frame, avi);
        struct care_avi_info info;
        if ((covered == CARE_HISTORY_COMPLETE || covered == CARE_HISTORY_INCOMPLETE) &&
            care_avi_finish(avi, &info) == 0 && info.frames >= 2 && fsync(fd) == 0) {
            struct clip clip = {.first = info.first_us, .last = info.last_us,
                                .complete = whole && covered == CARE_HISTORY_COMPLETE && !info.missing_slots &&
                                            r->audio && !info.missing_samples};
            memcpy(clip.boot, r->boot, sizeof(clip.boot));
            memcpy(clip.stream, r->stream, sizeof(clip.stream));
            ok = save_metadata(dir, &clip) && fsync(dir) == 0;
        }
        care_avi_destroy(avi);
    }
    if (fd >= 0 && close(fd) < 0)
        ok = false;
    if (dir >= 0)
        close(dir);
    if (ok && renameat(root, stage, root, id) == 0) {
        if (fsync(root) < 0)
            perror("CARE_CLIP sync directory");
        fprintf(stderr, "CARE_CLIP_SAVED event=%s\n", id);
        return true;
    }
    clear_stage(root, stage);
    return false;
}

static void handle_job(struct care_record *r, CURL *curl, struct json_object *job)
{
    struct json_object *item;
    if (!json_object_object_get_ex(job, "id", &item) || !json_object_is_type(item, json_type_string))
        return;
    const char *id = json_object_get_string(item);
    if (!uuid(id) ||
        !json_object_object_get_ex(job, "boot_id", &item) || !json_object_is_type(item, json_type_string) ||
        strcmp(json_object_get_string(item), r->boot) ||
        !json_object_object_get_ex(job, "stream_id", &item) || !json_object_is_type(item, json_type_string) ||
        strcmp(json_object_get_string(item), r->stream) ||
        !json_object_object_get_ex(job, "frame_us", &item) || !json_object_is_type(item, json_type_int))
        return;
    int64_t timestamp = json_object_get_int64(item);
    if (timestamp <= 0 || timestamp > INT64_MAX - WINDOW_US - CAPTURE_GRACE_US)
        return;
    uint64_t trigger = (uint64_t)timestamp;
    uint64_t first = trigger > WINDOW_US ? trigger - WINDOW_US : 1;
    uint64_t last = trigger + WINDOW_US;
    bool whole = trigger > WINDOW_US;
    if (care_history_visit(r->history, r->stream, first, last, NULL, NULL) == CARE_HISTORY_WAIT) {
        if (care_now_us() < last + CAPTURE_GRACE_US)
            return;
        last = care_history_latest(r->history, r->stream);
        whole = false;
    }
    int root = first < last ? disk_root(r->mountpoint, true) : -1;
    if (root >= 0) {
        int prior = open_directory(root, id);
        bool found = prior >= 0;
        if (found)
            close(prior);
        bool ok = found || store_clip(r, root, id, first, last, whole);
        close(root);
        if (ok)
            return;
    }
    char path[80];
    snprintf(path, sizeof(path), "/api/care/clip-status/%s", id);
    long status = request(r, curl, path, NULL, "{\"status\":\"unavailable\"}", NULL, 0, NULL);
    if (status == 200 || status == 201)
        fprintf(stderr, "CARE_CLIP_UNAVAILABLE event=%s\n", id);
}

static void *control_worker(void *arg)
{
    struct care_record *r = arg;
    CURL *curl = curl_easy_init();
    if (!curl)
        return NULL;
    while (!atomic_load(&r->stopping)) {
        struct response response = {0};
        if (request(r, curl, "/api/care/clips", &response, NULL, NULL, 0, NULL) == 200) {
            struct json_object *root = json_tokener_parse(response.body), *jobs;
            if (root && json_object_object_get_ex(root, "jobs", &jobs) && json_object_is_type(jobs, json_type_array)) {
                for (size_t i = 0; i < json_object_array_length(jobs) && !atomic_load(&r->stopping); ++i)
                    handle_job(r, curl, json_object_array_get_idx(jobs, i));
            }
            json_object_put(root);
        }
        wait_poll(r);
    }
    curl_easy_cleanup(curl);
    return NULL;
}

static void upload_clip(struct care_record *r, CURL *curl, int dir, const char *id)
{
    struct clip clip;
    int fd = -1;
    if (faccessat(dir, "uploaded", F_OK, 0) == 0 || !load_metadata(dir, &clip) ||
        (fd = openat(dir, "clip.avi", O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)) < 0)
        return;
    struct stat st;
    FILE *file = NULL;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_size > 0)
        file = fdopen(fd, "rb");
    if (!file) {
        close(fd);
        return;
    }
    char path[80];
    snprintf(path, sizeof(path), "/api/care/clip/%s", id);
    long status = request(r, curl, path, NULL, NULL, file, st.st_size, &clip);
    fclose(file);
    if (status == 200 || status == 201) {
        int marker = openat(dir, "uploaded", O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        if (marker >= 0) {
            if (fsync(marker) < 0 || fsync(dir) < 0)
                perror("CARE_CLIP sync upload marker");
            close(marker);
        }
        fprintf(stderr, "CARE_CLIP_UPLOADED event=%s\n", id);
    }
}

static void *upload_worker(void *arg)
{
    struct care_record *r = arg;
    CURL *curl = curl_easy_init();
    if (!curl)
        return NULL;
    while (!atomic_load(&r->stopping)) {
        int root = disk_root(r->mountpoint, false);
        if (root >= 0) {
            DIR *entries = fdopendir(root);
            if (!entries) {
                close(root);
            } else {
                struct dirent *entry;
                while (!atomic_load(&r->stopping) && (entry = readdir(entries))) {
                    if (!uuid(entry->d_name))
                        continue;
                    int dir = open_directory(root, entry->d_name);
                    if (dir >= 0) {
                        upload_clip(r, curl, dir, entry->d_name);
                        close(dir);
                    }
                }
                closedir(entries);
            }
        }
        wait_poll(r);
    }
    curl_easy_cleanup(curl);
    return NULL;
}

struct care_record *care_record_start(const char *base, const char *authorization,
                                      const char *boot, const char *stream, const char *mountpoint,
                                      unsigned width, unsigned height, unsigned fps)
{
    struct care_record *r = calloc(1, sizeof(*r));
    if (!r)
        return NULL;
    r->base = base;
    r->authorization = authorization;
    r->mountpoint = mountpoint;
    r->boot = boot;
    r->stream = stream;
    r->width = width;
    r->height = height;
    r->fps = fps;
    atomic_init(&r->stopping, false);
    r->history = care_history_create(42 * fps, CARE_HISTORY_BYTES, RETENTION_US, MAX_GAP_US);
    if (!r->history || care_history_reset(r->history, stream) < 0)
        goto error;
    r->audio = care_audio_start();
    if (!r->audio)
        fprintf(stderr, "CARE_CLIP microphone worker unavailable\n");
    if (pthread_create(&r->control, NULL, control_worker, r) != 0)
        goto error;
    if (pthread_create(&r->upload, NULL, upload_worker, r) != 0) {
        atomic_store(&r->stopping, true);
        pthread_join(r->control, NULL);
        goto error;
    }
    return r;
error:
    care_audio_stop(r->audio);
    care_history_destroy(r->history);
    free(r);
    return NULL;
}

void care_record_frame(struct care_record *r, const unsigned char *jpeg,
                       size_t bytes, uint64_t pts_us)
{
    if (r)
        care_history_push(r->history, jpeg, bytes, pts_us);
}

void care_record_stop(struct care_record *r)
{
    if (!r)
        return;
    atomic_store(&r->stopping, true);
    pthread_join(r->control, NULL);
    pthread_join(r->upload, NULL);
    care_audio_stop(r->audio);
    care_history_destroy(r->history);
    free(r);
}
