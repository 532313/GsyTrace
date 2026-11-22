#define _POSIX_C_SOURCE 200809L
#include "recorder_client.h"
#include "control.h"

#include <errno.h>
#include <json-c/json.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define STATUS_MS 250

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t wake;
static pthread_t worker;
static bool initialized, quitting, queued;
static enum ui_action next_action;
static char stop_session[37];
static unsigned capture_seconds;
static int capture_mic;
static struct ui_snapshot latest;

static bool can_send(const struct ui_snapshot *snapshot, enum ui_action action)
{
    return snapshot->online &&
           ((action == UI_START && snapshot->state == UI_IDLE) ||
            (action == UI_STOP && snapshot->state == UI_RECORDING));
}

/* An exchange has three bounded operations, each on the worker thread. */
static struct json_object *exchange(const char *command)
{
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0)
        return NULL;

    const struct timeval timeout = {.tv_usec = 250000};
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    _Static_assert(sizeof(CONTROL_SOCKET) <= sizeof(address.sun_path), "Unix socket path too long");
    memcpy(address.sun_path, CONTROL_SOCKET, sizeof(CONTROL_SOCKET));

    char line[CONTROL_LINE_SIZE];
    int rc = control_cloexec(fd);
    if (rc == 0)
        rc = setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
    if (rc == 0)
        rc = connect(fd, (struct sockaddr *)&address, sizeof(address));
    if (rc == 0)
        rc = control_write_line(fd, command);
    if (rc == 0)
        rc = control_read_line(fd, line, sizeof(line));
    int saved = errno;
    close(fd);

    if (rc < 0) {
        errno = saved;
        return NULL;
    }
    struct json_object *reply = control_parse_json(line);
    if (!reply)
        errno = EPROTO;
    return reply;
}

static bool read_text(struct json_object *reply, const char *key, char *out, size_t capacity)
{
    struct json_object *value;
    if (!json_object_object_get_ex(reply, key, &value))
        return false;

    if (json_object_is_type(value, json_type_null)) {
        out[0] = '\0';
        return true;
    }
    if (!json_object_is_type(value, json_type_string))
        return false;

    const char *text = json_object_get_string(value);
    size_t length = (size_t)json_object_get_string_len(value);
    if (length >= capacity || strlen(text) != length)
        return false;
    memcpy(out, text, length + 1);
    return true;
}

static bool load_reply(struct json_object *reply, struct ui_snapshot *result)
{
    struct json_object *ok, *elapsed;
    char state[16];
    if (!json_object_object_get_ex(reply, "ok", &ok) ||
        !json_object_is_type(ok, json_type_boolean) ||
        !json_object_object_get_ex(reply, "elapsed_ms", &elapsed) ||
        !json_object_is_type(elapsed, json_type_int) ||
        !read_text(reply, "state", state, sizeof(state)) ||
        !read_text(reply, "session_id", result->session_id, sizeof(result->session_id)) ||
        !read_text(reply, "last_session_id", result->last_session_id, sizeof(result->last_session_id)) ||
        !read_text(reply, "error", result->error, sizeof(result->error)))
        return false;

    if (strcmp(state, "IDLE") == 0)
        result->state = UI_IDLE;
    else if (strcmp(state, "STARTING") == 0)
        result->state = UI_STARTING;
    else if (strcmp(state, "RECORDING") == 0)
        result->state = UI_RECORDING;
    else if (strcmp(state, "STOPPING") == 0)
        result->state = UI_STOPPING;
    else
        return false;

    int64_t duration = json_object_get_int64(elapsed);
    if (duration < 0 || (result->state == UI_RECORDING && !result->session_id[0]))
        return false;
    result->elapsed_ms = (uint64_t)duration;
    result->online = true;
    if (!json_object_get_boolean(ok) && !result->error[0])
        snprintf(result->error, sizeof(result->error), "Recorder rejected the request");
    return true;
}

static struct ui_snapshot request_snapshot(const char *command, bool action)
{
    struct ui_snapshot result = {0};
    struct json_object *reply = exchange(command);
    if (!reply) {
        int error = errno;
        snprintf(result.error, sizeof(result.error), "%s: %s",
                 action ? "Command reply lost" : "Recorder unavailable", strerror(error));
    } else {
        if (!load_reply(reply, &result)) {
            result = (struct ui_snapshot){0};
            snprintf(result.error, sizeof(result.error), "Invalid recorder reply");
        }
        json_object_put(reply);
    }
    return result;
}

static int set_next_status(struct timespec *next)
{
    if (clock_gettime(CLOCK_MONOTONIC, next) < 0)
        return errno;
    next->tv_nsec += STATUS_MS * 1000000L;
    if (next->tv_nsec >= 1000000000L) {
        next->tv_nsec -= 1000000000L;
        ++next->tv_sec;
    }
    return 0;
}

static void *worker_main(void *unused)
{
    (void)unused;
    const char *status_command = "{\"cmd\":\"status\"}";
    const char *stop_command = "{\"cmd\":\"stop\"}";
    char start_command[96];
    snprintf(start_command, sizeof(start_command),
             "{\"cmd\":\"start\",\"seconds\":%u,\"mic\":%d}", capture_seconds, capture_mic);

    /* A deadline in the past makes the first status query immediate. */
    struct timespec next_status = {0};
    pthread_mutex_lock(&lock);
    while (!quitting) {
        int rc = 0;
        while (!quitting && !queued && rc == 0)
            rc = pthread_cond_timedwait(&wake, &lock, &next_status);
        if (quitting)
            break;
        if (rc != 0 && rc != ETIMEDOUT) {
            latest = (struct ui_snapshot){0};
            snprintf(latest.error, sizeof(latest.error), "Status timer: %s", strerror(rc));
            break;
        }

        bool action = queued;
        const char *command = status_command;
        if (action) {
            queued = false;
            command = next_action == UI_START ? start_command : stop_command;
        }
        pthread_mutex_unlock(&lock);

        struct ui_snapshot result = request_snapshot(command, action);

        pthread_mutex_lock(&lock);
        /* If a status query failed, discard any click queued against that old status. */
        if (queued && (!can_send(&result, next_action) ||
                       (next_action == UI_STOP && strcmp(stop_session, result.session_id) != 0))) {
            queued = false;
            if (result.online && !result.error[0])
                snprintf(result.error, sizeof(result.error), "Recorder state changed; try again");
        }
        result.pending = queued;
        latest = result;
        rc = set_next_status(&next_status);
        if (rc != 0) {
            latest = (struct ui_snapshot){0};
            snprintf(latest.error, sizeof(latest.error), "Status clock: %s", strerror(rc));
            break;
        }
    }
    pthread_mutex_unlock(&lock);
    return NULL;
}

int ui_recorder_init(unsigned seconds, int mic)
{
    if (seconds < 1 || seconds > 300 || (mic != 0 && mic != 1)) {
        errno = EINVAL;
        return -1;
    }

    pthread_mutex_lock(&lock);
    if (initialized) {
        pthread_mutex_unlock(&lock);
        errno = EALREADY;
        return -1;
    }

    pthread_condattr_t attributes;
    int rc = pthread_condattr_init(&attributes);
    if (rc == 0) {
        rc = pthread_condattr_setclock(&attributes, CLOCK_MONOTONIC);
        if (rc == 0)
            rc = pthread_cond_init(&wake, &attributes);
        pthread_condattr_destroy(&attributes);
    }
    if (rc == 0) {
        latest = (struct ui_snapshot){0};
        capture_seconds = seconds;
        capture_mic = mic;
        quitting = false;
        queued = false;
        rc = pthread_create(&worker, NULL, worker_main, NULL);
        if (rc == 0)
            initialized = true;
        else
            pthread_cond_destroy(&wake);
    }

    pthread_mutex_unlock(&lock);
    if (rc != 0) {
        errno = rc;
        return -1;
    }
    return 0;
}

void ui_recorder_get(struct ui_snapshot *out)
{
    pthread_mutex_lock(&lock);
    *out = latest;
    pthread_mutex_unlock(&lock);
}

bool ui_recorder_submit(enum ui_action action)
{
    pthread_mutex_lock(&lock);
    bool accepted = initialized && !quitting && !latest.pending && can_send(&latest, action);
    if (accepted) {
        next_action = action;
        if (action == UI_STOP)
            memcpy(stop_session, latest.session_id, sizeof(stop_session));
        queued = true;
        latest.pending = true;
        pthread_cond_signal(&wake);
    }
    pthread_mutex_unlock(&lock);
    return accepted;
}

void ui_recorder_deinit(void)
{
    pthread_mutex_lock(&lock);
    if (!initialized) {
        pthread_mutex_unlock(&lock);
        return;
    }
    quitting = true;
    queued = false;
    pthread_cond_signal(&wake);
    pthread_mutex_unlock(&lock);

    pthread_join(worker, NULL);
    pthread_cond_destroy(&wake);

    pthread_mutex_lock(&lock);
    initialized = false;
    latest = (struct ui_snapshot){0};
    pthread_mutex_unlock(&lock);
}
