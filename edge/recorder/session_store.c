#define _GNU_SOURCE
#define _FILE_OFFSET_BITS 64

#include "session_store.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <mntent.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>

#include <json-c/json.h>
#include <openssl/evp.h>

enum { JOB_LIMIT = 8, UUID_LENGTH = 36, RECORD_LIMIT = 1024 };

struct digest_job {
    struct recording_segment segment;
    uint64_t bytes;
};

struct session_store {
    int mount_fd;
    int root_fd;
    int lock_fd;
    int dir_fd;
    char mountpoint[PATH_MAX];
    char path[PATH_MAX];
    char id[UUID_LENGTH + 1];
    char boot_id[UUID_LENGTH + 1];
    uint64_t reserve_bytes;
    pthread_mutex_t mutex;
    pthread_cond_t available;
    pthread_t worker;
    bool mutex_ready;
    bool condition_ready;
    bool worker_started;
    bool closing;
    bool active_job;
    atomic_int error;
    struct digest_job jobs[JOB_LIMIT];
    size_t head;
    size_t count;
};

static int fail(int error)
{
    errno = error;
    return -1;
}

static bool uuid_valid(const char *id)
{
    if (!id || strlen(id) != UUID_LENGTH)
        return false;
    for (size_t i = 0; i < UUID_LENGTH; ++i) {
        char c = id[i];
        if (i == 8 || i == 13 || i == 18 || i == 23) {
            if (c != '-')
                return false;
        } else if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) {
            return false;
        }
    }
    return true;
}

static int read_uuid(const char *path, char result[UUID_LENGTH + 1])
{
    FILE *in = fopen(path, "r");
    if (!in)
        return -1;
    char line[UUID_LENGTH + 2];
    bool read_ok = fgets(line, sizeof(line), in) != NULL;
    int rc = fclose(in);
    if (!read_ok)
        return fail(EIO);
    if (rc != 0)
        return -1;
    if (strlen(line) != UUID_LENGTH + 1 || line[UUID_LENGTH] != '\n')
        return fail(EPROTO);
    line[UUID_LENGTH] = '\0';
    if (!uuid_valid(line))
        return fail(EPROTO);
    memcpy(result, line, UUID_LENGTH + 1);
    return 0;
}

static int check_mount(const struct session_store *s)
{
    struct stat held, live, root;
    if (fstat(s->mount_fd, &held) < 0 ||
        stat(s->mountpoint, &live) < 0 || stat("/", &root) < 0)
        return -1;
    if (held.st_dev == root.st_dev || held.st_dev != live.st_dev ||
        held.st_ino != live.st_ino)
        return fail(ENODEV);

    FILE *mounts = setmntent("/proc/self/mounts", "r");
    if (!mounts)
        return -1;
    bool found = false, writable = false;
    struct mntent entry;
    char buffer[4096];
    while (getmntent_r(mounts, &entry, buffer, sizeof(buffer))) {
        if (strcmp(entry.mnt_dir, s->mountpoint) == 0) {
            found = true;
            writable = hasmntopt(&entry, "rw") != NULL;
        }
    }
    endmntent(mounts);
    if (!found)
        return fail(ENODEV);
    return writable ? 0 : fail(EROFS);
}

static int check_space(const struct session_store *s)
{
    struct statvfs stats;
    if (check_mount(s) < 0 || fstatvfs(s->mount_fd, &stats) < 0)
        return -1;
    if (stats.f_flag & ST_RDONLY)
        return fail(EROFS);
    uint64_t block = stats.f_frsize ? stats.f_frsize : stats.f_bsize;
    if (!block)
        return fail(EIO);
    uint64_t minimum = s->reserve_bytes / block +
                       (s->reserve_bytes % block != 0);
    return (uint64_t)stats.f_bavail >= minimum ? 0 : fail(ENOSPC);
}

static const char *track_name(enum recording_track track)
{
    return track == RECORD_VIDEO ? "video" : "audio";
}

static bool segment_name_valid(const char *file, enum recording_track track,
                               unsigned sequence)
{
    if (track != RECORD_VIDEO && track != RECORD_AUDIO)
        return false;
    char expected[64];
    snprintf(expected, sizeof(expected), "%s-%06u.%s", track_name(track),
             sequence, track == RECORD_VIDEO ? "mp4" : "wav");
    return strcmp(expected, file) == 0;
}

static bool segment_valid(const struct recording_segment *segment)
{
    return memchr(segment->file, '\0', sizeof(segment->file)) &&
           segment_name_valid(segment->file, segment->track, segment->sequence) &&
           segment->start_us < segment->end_us && segment->end_us <= INT64_MAX;
}

static bool parse_name(const char *file, enum recording_track *track, unsigned *seq)
{
    if (strncmp(file, "video-", 6) == 0)
        *track = RECORD_VIDEO;
    else if (strncmp(file, "audio-", 6) == 0)
        *track = RECORD_AUDIO;
    else
        return false;
    const char *digits = file + 6;
    if (*digits < '0' || *digits > '9')
        return false;
    char *end;
    errno = 0;
    unsigned long number = strtoul(digits, &end, 10);
    if (errno == ERANGE || number > UINT_MAX || *end != '.')
        return false;
    *seq = (unsigned)number;
    return segment_name_valid(file, *track, *seq);
}

static int write_all(int fd, const void *data, size_t size)
{
    const unsigned char *cursor = data;
    while (size) {
        ssize_t count = write(fd, cursor, size);
        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0)
            return count < 0 ? -1 : fail(EIO);
        cursor += count;
        size -= (size_t)count;
    }
    return 0;
}

static int synced_json_line(int fd, struct json_object *object)
{
    const char *line = json_object_to_json_string_ext(object, JSON_C_TO_STRING_PLAIN);
    if (!line)
        return fail(ENOMEM);
    if (write_all(fd, line, strlen(line)) < 0 || write_all(fd, "\n", 1) < 0)
        return -1;
    return fsync(fd);
}

static int write_json_atomic(int dir, const char *file, struct json_object *object)
{
    char temporary[96];
    snprintf(temporary, sizeof(temporary), "%s.tmp", file);
    if (unlinkat(dir, temporary, 0) < 0 && errno != ENOENT)
        return -1;
    int fd = openat(dir, temporary, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC |
                    O_NOFOLLOW, 0600);
    if (fd < 0)
        return -1;
    int error = synced_json_line(fd, object) < 0 ? errno : 0;
    if (close(fd) < 0 && !error)
        error = errno;
    if (error)
        return fail(error);
    if (renameat(dir, temporary, dir, file) < 0)
        return -1;
    return fsync(dir);
}

static struct json_object *parse_object(const char *text, size_t size)
{
    struct json_tokener *tokener = json_tokener_new();
    if (!tokener) {
        errno = ENOMEM;
        return NULL;
    }
    json_tokener_set_flags(tokener, JSON_TOKENER_STRICT);
    struct json_object *object = json_tokener_parse_ex(tokener, text, (int)size);
    bool valid = json_tokener_get_error(tokener) == json_tokener_success &&
                 json_object_is_type(object, json_type_object);
    json_tokener_free(tokener);
    if (!valid) {
        json_object_put(object);
        errno = EPROTO;
        return NULL;
    }
    return object;
}

static struct json_object *read_json(int dir, const char *file)
{
    int fd = openat(dir, file, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0)
        return NULL;
    struct stat st;
    char data[RECORD_LIMIT + 1];
    size_t used = 0;
    int error = 0;
    if (fstat(fd, &st) < 0)
        error = errno;
    else if (!S_ISREG(st.st_mode) || st.st_size <= 0 || st.st_size > RECORD_LIMIT)
        error = EPROTO;
    while (!error && used < (size_t)st.st_size) {
        ssize_t count = read(fd, data + used, (size_t)st.st_size - used);
        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0)
            error = count < 0 ? errno : EPROTO;
        else
            used += (size_t)count;
    }
    if (close(fd) < 0 && !error)
        error = errno;
    if (error) {
        errno = error;
        return NULL;
    }
    data[used] = '\0';
    return parse_object(data, used);
}

static const char *json_string(struct json_object *object, const char *key)
{
    struct json_object *value;
    if (!json_object_object_get_ex(object, key, &value) ||
        !json_object_is_type(value, json_type_string))
        return NULL;
    const char *string = json_object_get_string(value);
    if (strlen(string) != (size_t)json_object_get_string_len(value))
        return NULL;
    return string;
}

static bool json_integer(struct json_object *object, const char *key, uint64_t *out)
{
    struct json_object *value;
    if (!json_object_object_get_ex(object, key, &value) ||
        !json_object_is_type(value, json_type_int))
        return false;
    int64_t number = json_object_get_int64(value);
    if (number < 0)
        return false;
    *out = (uint64_t)number;
    return true;
}

static struct json_object *job_json(const struct digest_job *job, const char *hash)
{
    const struct recording_segment *segment = &job->segment;
    struct json_object *object = json_object_new_object();
    if (!object)
        return NULL;
    json_object_object_add(object, "track", json_object_new_string(track_name(segment->track)));
    json_object_object_add(object, "seq", json_object_new_int64(segment->sequence));
    json_object_object_add(object, "file", json_object_new_string(segment->file));
    json_object_object_add(object, "start_us", json_object_new_int64((int64_t)segment->start_us));
    json_object_object_add(object, "end_us", json_object_new_int64((int64_t)segment->end_us));
    json_object_object_add(object, "bytes", json_object_new_int64((int64_t)job->bytes));
    if (hash)
        json_object_object_add(object, "sha256", json_object_new_string(hash));
    return object;
}

static bool decode_job(struct json_object *object, struct digest_job *job)
{
    const char *track = json_string(object, "track");
    const char *file = json_string(object, "file");
    uint64_t sequence;
    struct recording_segment *segment = &job->segment;
    if (!track || !file || strlen(file) >= sizeof(segment->file) ||
        !json_integer(object, "seq", &sequence) || sequence > UINT_MAX ||
        !json_integer(object, "start_us", &segment->start_us) ||
        !json_integer(object, "end_us", &segment->end_us) ||
        !json_integer(object, "bytes", &job->bytes) || !job->bytes)
        return false;
    if (strcmp(track, "video") == 0)
        segment->track = RECORD_VIDEO;
    else if (strcmp(track, "audio") == 0)
        segment->track = RECORD_AUDIO;
    else
        return false;
    segment->sequence = (unsigned)sequence;
    memcpy(segment->file, file, strlen(file) + 1);
    return segment_valid(segment);
}

static bool is_hash(const char *hash)
{
    return hash && strlen(hash) == 64 && strspn(hash, "0123456789abcdef") == 64;
}

/* Recovery truncates only the incomplete final line. All earlier rows survive. */
static int scan_manifest(int dir, const struct digest_job *needle, const char *hash)
{
    int fd = openat(dir, "segments.jsonl", O_RDWR | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0)
        return errno == ENOENT ? 0 : -1;
    struct stat st;
    if (fstat(fd, &st) < 0) {
        int error = errno;
        close(fd);
        return fail(error);
    }
    if (!S_ISREG(st.st_mode)) {
        close(fd);
        return fail(EPROTO);
    }
    FILE *in = fdopen(fd, "r+");
    if (!in) {
        int error = errno;
        close(fd);
        return fail(error);
    }
    char line[RECORD_LIMIT];
    off_t good = 0;
    int found = 0, error = 0;
    while (fgets(line, sizeof(line), in)) {
        size_t length = strlen(line);
        off_t next = ftello(in);
        if (next < 0) {
            error = errno;
            break;
        }
        if (next - good != (off_t)length) {
            error = EPROTO;
            break;
        }
        if (!length || line[length - 1] != '\n') {
            if (next != st.st_size)
                error = EPROTO;
            else if (ftruncate(fd, good) < 0 || fsync(fd) < 0)
                error = errno;
            break;
        }
        struct json_object *entry = parse_object(line, length);
        struct digest_job existing;
        const char *previous = entry ? json_string(entry, "sha256") : NULL;
        if (!entry || !decode_job(entry, &existing) || !is_hash(previous)) {
            error = EPROTO;
        } else if (needle && existing.segment.track == needle->segment.track &&
                   existing.segment.sequence == needle->segment.sequence) {
            if (found || strcmp(existing.segment.file, needle->segment.file) != 0 ||
                existing.segment.start_us != needle->segment.start_us ||
                existing.segment.end_us != needle->segment.end_us ||
                existing.bytes != needle->bytes || strcmp(previous, hash) != 0)
                error = EPROTO;
            found = 1;
        }
        json_object_put(entry);
        if (error)
            break;
        good = next;
    }
    if (ferror(in) && !error)
        error = errno ? errno : EIO;
    if (fclose(in) < 0 && !error)
        error = errno;
    return error ? fail(error) : found;
}

static int digest(int dir, const struct digest_job *job, char hash[65])
{
    int fd = openat(dir, job->segment.file, O_RDONLY | O_CLOEXEC | O_NOFOLLOW |
                    O_NONBLOCK);
    if (fd < 0)
        return -1;
    struct stat st;
    int error = 0;
    if (fstat(fd, &st) < 0)
        error = errno;
    else if (!S_ISREG(st.st_mode) || (uint64_t)st.st_size != job->bytes)
        error = EPROTO;
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    if (!ctx && !error)
        error = ENOMEM;
    if (!error && EVP_DigestInit_ex(ctx, EVP_sha256(), NULL) != 1)
        error = EIO;
    unsigned char buffer[32768], output[EVP_MAX_MD_SIZE];
    unsigned length = 0;
    uint64_t total = 0;
    while (!error) {
        ssize_t count = read(fd, buffer, sizeof(buffer));
        if (count < 0 && errno == EINTR)
            continue;
        if (count < 0) {
            error = errno;
            break;
        }
        if (count == 0)
            break;
        total += (uint64_t)count;
        if (total > job->bytes || EVP_DigestUpdate(ctx, buffer, (size_t)count) != 1)
            error = EIO;
    }
    if (!error && (total != job->bytes ||
                   EVP_DigestFinal_ex(ctx, output, &length) != 1 || length != 32))
        error = EIO;
    EVP_MD_CTX_free(ctx);
    if (close(fd) < 0 && !error)
        error = errno;
    if (error)
        return fail(error);
    static const char hex[] = "0123456789abcdef";
    for (unsigned i = 0; i < length; ++i) {
        hash[2 * i] = hex[output[i] >> 4];
        hash[2 * i + 1] = hex[output[i] & 15];
    }
    hash[64] = '\0';
    return 0;
}

static int append_manifest(int dir, const struct digest_job *job, const char *hash)
{
    int fd = openat(dir, "segments.jsonl", O_WRONLY | O_APPEND | O_CREAT |
                    O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600);
    if (fd < 0)
        return -1;
    struct stat st;
    int error = 0;
    if (fstat(fd, &st) < 0)
        error = errno;
    else if (!S_ISREG(st.st_mode))
        error = EPROTO;
    struct json_object *entry = job_json(job, hash);
    if (!entry && !error)
        error = ENOMEM;
    if (!error && synced_json_line(fd, entry) < 0)
        error = errno;
    json_object_put(entry);
    if (close(fd) < 0 && !error)
        error = errno;
    return error ? fail(error) : fsync(dir);
}

static int finish_job(int dir, const struct digest_job *job, bool recovery)
{
    char hash[65], pending[80];
    if (digest(dir, job, hash) < 0)
        return -1;
    int existing = recovery ? scan_manifest(dir, job, hash) : 0;
    if (existing < 0 || (!existing && append_manifest(dir, job, hash) < 0))
        return -1;
    snprintf(pending, sizeof(pending), "%s.pending", job->segment.file);
    if (unlinkat(dir, pending, 0) < 0)
        return -1;
    return fsync(dir);
}

static int part_size(int dir, const char *file, uint64_t *size)
{
    struct stat st;
    if (fstatat(dir, file, &st, AT_SYMLINK_NOFOLLOW) < 0)
        return -1;
    if (!S_ISREG(st.st_mode) || st.st_size <= 0)
        return fail(EPROTO);
    *size = (uint64_t)st.st_size;
    return 0;
}

static int recover_job(int dir, const char *pending)
{
    struct json_object *metadata = read_json(dir, pending);
    if (!metadata)
        return -1;
    struct digest_job job;
    bool valid = decode_job(metadata, &job);
    json_object_put(metadata);
    if (!valid)
        return fail(EPROTO);
    char expected[80], part[80];
    snprintf(expected, sizeof(expected), "%s.pending", job.segment.file);
    if (strcmp(pending, expected) != 0)
        return fail(EPROTO);
    snprintf(part, sizeof(part), "%s.part", job.segment.file);
    uint64_t actual;
    if (part_size(dir, job.segment.file, &actual) < 0) {
        if (errno != ENOENT || part_size(dir, part, &actual) < 0)
            return -1;
        if (actual != job.bytes)
            return fail(EPROTO);
        if (renameat(dir, part, dir, job.segment.file) < 0 || fsync(dir) < 0)
            return -1;
    }
    return actual == job.bytes ? finish_job(dir, &job, true) : fail(EPROTO);
}

static int recover_session(int root, const char *id)
{
    int dir = openat(root, id, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dir < 0)
        return -1;
    struct stat root_stat, session_stat;
    if (fstat(root, &root_stat) < 0 || fstat(dir, &session_stat) < 0) {
        int error = errno;
        close(dir);
        return fail(error);
    }
    if (root_stat.st_dev != session_stat.st_dev) {
        close(dir);
        return fail(EPROTO);
    }
    struct json_object *metadata = read_json(dir, "session.json");
    if (!metadata) {
        int error = errno;
        close(dir);
        return fail(error);
    }
    uint64_t version;
    const char *saved_id = json_string(metadata, "session_id");
    const char *state = json_string(metadata, "state");
    const char *boot = json_string(metadata, "boot_id");
    int error = 0;
    if (!saved_id || strcmp(saved_id, id) != 0 || !state || !uuid_valid(boot) ||
        !json_integer(metadata, "version", &version) || version != 1) {
        error = EPROTO;
    } else if (scan_manifest(dir, NULL, NULL) < 0) {
        error = errno;
    } else {
        int scan_fd = dup(dir);
        DIR *entries = scan_fd < 0 ? NULL : fdopendir(scan_fd);
        if (!entries) {
            error = errno;
            if (scan_fd >= 0)
                close(scan_fd);
        } else {
            struct dirent *entry;
            for (;;) {
                errno = 0;
                entry = readdir(entries);
                if (!entry) {
                    error = errno;
                    break;
                }
                size_t length = strlen(entry->d_name);
                if (length > 8 && strcmp(entry->d_name + length - 8, ".pending") == 0) {
                    if (recover_job(dir, entry->d_name) < 0) {
                        int cause = errno;
                        if (cause != ENOENT && cause != EPROTO) {
                            error = cause;
                            break;
                        }
                        fprintf(stderr, "[storage] retained %s/%s: %s\n", id,
                                entry->d_name, strerror(cause));
                    } else
                        rewinddir(entries);
                }
            }
            closedir(entries);
        }
        if (!error && strcmp(state, "recording") == 0) {
            json_object_object_add(metadata, "state", json_object_new_string("interrupted"));
            if (write_json_atomic(dir, "session.json", metadata) < 0)
                error = errno;
        }
    }
    json_object_put(metadata);
    close(dir);
    return error ? fail(error) : 0;
}

static int recover_sessions(int root)
{
    int scan_fd = dup(root);
    DIR *entries = scan_fd < 0 ? NULL : fdopendir(scan_fd);
    if (!entries) {
        int error = errno;
        if (scan_fd >= 0)
            close(scan_fd);
        return fail(error);
    }
    int error = 0;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(entries);
        if (!entry) {
            error = errno;
            break;
        }
        if (!uuid_valid(entry->d_name))
            continue;
        if (recover_session(root, entry->d_name) < 0) {
            int cause = errno;
            if (cause != ENOENT && cause != ENOTDIR && cause != ELOOP && cause != EPROTO) {
                error = cause;
                break;
            }
            fprintf(stderr, "[storage] retained session %s: %s\n",
                    entry->d_name, strerror(cause));
        }
    }
    closedir(entries);
    return error ? fail(error) : 0;
}

static int write_session(struct session_store *s, const char *state,
                         uint64_t start_us, uint64_t end_us)
{
    struct json_object *metadata = json_object_new_object();
    if (!metadata)
        return fail(ENOMEM);
    json_object_object_add(metadata, "version", json_object_new_int(1));
    json_object_object_add(metadata, "session_id", json_object_new_string(s->id));
    json_object_object_add(metadata, "boot_id", json_object_new_string(s->boot_id));
    json_object_object_add(metadata, "state", json_object_new_string(state));
    json_object_object_add(metadata, "started_us", json_object_new_int64((int64_t)start_us));
    json_object_object_add(metadata, "ended_us", json_object_new_int64((int64_t)end_us));
    int rc = write_json_atomic(s->dir_fd, "session.json", metadata);
    int error = errno;
    json_object_put(metadata);
    return rc < 0 ? fail(error) : 0;
}

static void *digest_worker(void *arg)
{
    struct session_store *s = arg;
    pthread_mutex_lock(&s->mutex);
    for (;;) {
        while (!s->count && !s->closing)
            pthread_cond_wait(&s->available, &s->mutex);
        if (!s->count)
            break;
        struct digest_job job = s->jobs[s->head];
        s->head = (s->head + 1) % JOB_LIMIT;
        --s->count;
        s->active_job = true;
        pthread_mutex_unlock(&s->mutex);

        int error = finish_job(s->dir_fd, &job, false) < 0 ? errno : 0;

        pthread_mutex_lock(&s->mutex);
        s->active_job = false;
        if (error) {
            fprintf(stderr, "[storage] digest/manifest %s: %s\n",
                    job.segment.file, strerror(error));
            atomic_store(&s->error, error);
            break;
        }
    }
    pthread_mutex_unlock(&s->mutex);
    return NULL;
}

int session_store_begin(struct session_store **out, const char *mountpoint,
                        uint64_t reserve_bytes)
{
    *out = NULL;
    struct session_store *s = calloc(1, sizeof(*s));
    if (!s)
        return fail(ENOMEM);
    s->mount_fd = s->root_fd = s->lock_fd = s->dir_fd = -1;
    s->reserve_bytes = reserve_bytes;
    atomic_init(&s->error, 0);
    if (!realpath(mountpoint, s->mountpoint))
        goto error;
    s->mount_fd = open(s->mountpoint, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (s->mount_fd < 0 || check_space(s) < 0)
        goto error;
    if (mkdirat(s->mount_fd, "gsytrace-m2", 0700) < 0 && errno != EEXIST)
        goto error;
    s->root_fd = openat(s->mount_fd, "gsytrace-m2",
                        O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (s->root_fd < 0)
        goto error;
    struct stat mount, root, lock;
    if (fstat(s->mount_fd, &mount) < 0 || fstat(s->root_fd, &root) < 0)
        goto error;
    if (mount.st_dev != root.st_dev) {
        errno = ENODEV;
        goto error;
    }
    s->lock_fd = openat(s->root_fd, ".lock", O_RDWR | O_CREAT | O_NOFOLLOW |
                        O_CLOEXEC | O_NONBLOCK, 0600);
    if (s->lock_fd < 0 || fstat(s->lock_fd, &lock) < 0)
        goto error;
    if (!S_ISREG(lock.st_mode)) {
        errno = EPROTO;
        goto error;
    }
    if (flock(s->lock_fd, LOCK_EX | LOCK_NB) < 0 ||
        recover_sessions(s->root_fd) < 0 ||
        read_uuid("/proc/sys/kernel/random/boot_id", s->boot_id) < 0 ||
        read_uuid("/proc/sys/kernel/random/uuid", s->id) < 0)
        goto error;
    int length = snprintf(s->path, sizeof(s->path), "%s/gsytrace-m2/%s",
                          s->mountpoint, s->id);
    if (length < 0 || (size_t)length >= sizeof(s->path)) {
        errno = ENAMETOOLONG;
        goto error;
    }
    if (mkdirat(s->root_fd, s->id, 0700) < 0)
        goto error;
    s->dir_fd = openat(s->root_fd, s->id, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (s->dir_fd < 0 || fsync(s->mount_fd) < 0 || fsync(s->root_fd) < 0 ||
        write_session(s, "recording", 0, 0) < 0)
        goto error;

    int rc = pthread_mutex_init(&s->mutex, NULL);
    if (rc != 0) {
        errno = rc;
        goto error;
    }
    s->mutex_ready = true;
    rc = pthread_cond_init(&s->available, NULL);
    if (rc != 0) {
        errno = rc;
        goto error;
    }
    s->condition_ready = true;
    rc = pthread_create(&s->worker, NULL, digest_worker, s);
    if (rc != 0) {
        errno = rc;
        goto error;
    }
    s->worker_started = true;
    *out = s;
    return 0;

error: {
        int error = errno;
        session_store_destroy(s);
        return fail(error);
    }
}

const char *session_store_path(const struct session_store *s)
{
    return s->path;
}

int session_store_check(struct session_store *s)
{
    int error = atomic_load(&s->error);
    return error ? fail(error) : 0;
}

int session_store_mark_started(struct session_store *s, uint64_t started_us)
{
    if (check_mount(s) < 0)
        return -1;
    return write_session(s, "recording", started_us, 0);
}

int session_store_open_part(struct session_store *s, const char *file)
{
    enum recording_track track;
    unsigned sequence;
    if (!parse_name(file, &track, &sequence))
        return fail(EINVAL);
    if (session_store_check(s) < 0 || check_space(s) < 0)
        return -1;
    char part[80];
    snprintf(part, sizeof(part), "%s.part", file);
    return openat(s->dir_fd, part, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW |
                  O_CLOEXEC, 0600);
}

static int absent(int dir, const char *name)
{
    struct stat st;
    if (fstatat(dir, name, &st, AT_SYMLINK_NOFOLLOW) == 0)
        return fail(EEXIST);
    return errno == ENOENT ? 0 : -1;
}

int session_store_submit(struct session_store *s,
                         const struct recording_segment *segment)
{
    if (!segment_valid(segment))
        return fail(EINVAL);
    struct digest_job job = {.segment = *segment};
    char part[80], pending[80];
    snprintf(part, sizeof(part), "%s.part", segment->file);
    snprintf(pending, sizeof(pending), "%s.pending", segment->file);
    if (check_mount(s) < 0 || part_size(s->dir_fd, part, &job.bytes) < 0)
        return -1;

    pthread_mutex_lock(&s->mutex);
    int error = atomic_load(&s->error);
    if (!error && s->closing)
        error = EPIPE;
    if (!error && s->count + (size_t)s->active_job >= JOB_LIMIT)
        error = ENOBUFS;
    if (!error && (absent(s->dir_fd, segment->file) < 0 || absent(s->dir_fd, pending) < 0))
        error = errno;
    if (!error) {
        struct json_object *metadata = job_json(&job, NULL);
        if (!metadata)
            error = ENOMEM;
        else if (write_json_atomic(s->dir_fd, pending, metadata) < 0 ||
                 renameat(s->dir_fd, part, s->dir_fd, segment->file) < 0 ||
                 fsync(s->dir_fd) < 0)
            error = errno;
        json_object_put(metadata);
    }
    if (!error) {
        size_t tail = (s->head + s->count) % JOB_LIMIT;
        s->jobs[tail] = job;
        ++s->count;
        pthread_cond_signal(&s->available);
    }
    pthread_mutex_unlock(&s->mutex);
    return error ? fail(error) : 0;
}

static void join_worker(struct session_store *s)
{
    if (!s->worker_started)
        return;
    pthread_mutex_lock(&s->mutex);
    s->closing = true;
    pthread_cond_broadcast(&s->available);
    pthread_mutex_unlock(&s->mutex);
    int rc = pthread_join(s->worker, NULL);
    if (rc != 0) {
        fprintf(stderr, "[storage] digest join: %s\n", strerror(rc));
        abort();
    }
    s->worker_started = false;
}

int session_store_finish(struct session_store *s, bool completed,
                         uint64_t started_us, uint64_t ended_us)
{
    join_worker(s);
    int error = atomic_load(&s->error);
    const char *state = completed && !error ? "complete" : "interrupted";
    if (write_session(s, state, started_us, ended_us) < 0 && !error)
        error = errno;
    return error ? fail(error) : 0;
}

void session_store_destroy(struct session_store *s)
{
    if (!s)
        return;
    join_worker(s);
    if (s->condition_ready)
        pthread_cond_destroy(&s->available);
    if (s->mutex_ready)
        pthread_mutex_destroy(&s->mutex);
    if (s->dir_fd >= 0)
        close(s->dir_fd);
    if (s->lock_fd >= 0)
        close(s->lock_fd);
    if (s->root_fd >= 0)
        close(s->root_fd);
    if (s->mount_fd >= 0)
        close(s->mount_fd);
    free(s);
}
