#define _GNU_SOURCE
#include "control.h"
#include "recorder.h"

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <json-c/json.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef GSYTRACE_SESSION_ROOT
#define GSYTRACE_SESSION_ROOT "/mnt/sdcard/gsytrace-m2"
#endif

#define SESSION_DIR_PREFIX GSYTRACE_SESSION_ROOT "/"
#define RUN_LOG_TEMPLATE CONTROL_DIR "/record-XXXXXX"

enum recording_state
{
    IDLE,
    STARTING,
    RECORDING,
    STOPPING
};

struct supervisor
{
    enum recording_state state;
    pid_t child;
    int log_fd;
    char log_path[sizeof(RUN_LOG_TEMPLATE)];
    char session_id[37];
    char last_session_id[37];
    uint64_t started_ms;
    uint64_t stopped_ms;
    char line[CONTROL_LINE_SIZE];
    size_t line_size;
    bool skip_line;
    char error[160];
};

static volatile sig_atomic_t shutting_down;

static void on_signal(int signo)
{
    (void)signo;
    shutting_down = 1;
}

static const char *state_name(enum recording_state state)
{
    switch (state)
    {
    case IDLE:
        return "IDLE";
    case STARTING:
        return "STARTING";
    case RECORDING:
        return "RECORDING";
    case STOPPING:
        return "STOPPING";
    }
    return "IDLE";
}

static bool valid_session_id(const char *text)
{
    if (strlen(text) != 36)
        return false;
    for (size_t i = 0; i < 36; ++i)
    {
        if (i == 8 || i == 13 || i == 18 || i == 23)
        {
            if (text[i] != '-')
                return false;
        }
        else if (!strchr("0123456789abcdef", text[i]))
        {
            return false;
        }
    }
    return true;
}

static void read_recorder_line(struct supervisor *s)
{
    const char *session_prefix = "session_dir=" SESSION_DIR_PREFIX;
    const char *start_prefix = "START mono_ms=";
    const char *session = strstr(s->line, session_prefix);
    const char *start = strstr(s->line, start_prefix);

    if (session && valid_session_id(session + strlen(session_prefix)))
    {
        if (!s->session_id[0])
            snprintf(s->session_id, sizeof(s->session_id), "%s", session + strlen(session_prefix));
    }
    else if (start && s->state == STARTING)
    {
        const char *digits = start + strlen(start_prefix);
        char *end;
        errno = 0;
        uintmax_t value = strtoumax(digits, &end, 10);
        if (*digits >= '0' && *digits <= '9' && *end == '\0' && errno == 0 &&
            value > 0 && value <= recorder_now_ms() && s->session_id[0])
        {
            s->started_ms = (uint64_t)value;
            s->state = RECORDING;
        }
    }
    else if (strstr(s->line, "STOP reason=") && s->state != STOPPING)
    {
        s->stopped_ms = recorder_now_ms();
        s->state = STOPPING;
    }
}

static void read_recorder_log(struct supervisor *s)
{
    char buffer[4096];
    ssize_t count;
    while ((count = read(s->log_fd, buffer, sizeof(buffer))) != 0)
    {
        if (count < 0)
        {
            if (errno == EINTR)
                continue;
            if (!s->error[0])
                snprintf(s->error, sizeof(s->error), "read recorder log: %s", strerror(errno));
            return;
        }
        for (ssize_t i = 0; i < count; ++i)
        {
            if (buffer[i] == '\n')
            {
                if (!s->skip_line)
                {
                    s->line[s->line_size] = '\0';
                    read_recorder_line(s);
                }
                s->skip_line = false;
                s->line_size = 0;
            }
            else if (!s->skip_line)
            {
                if (buffer[i] == '\0' || s->line_size + 1 == sizeof(s->line))
                    s->skip_line = true;
                else
                    s->line[s->line_size++] = buffer[i];
            }
        }
    }
}

static bool equals_json_string(struct json_object *object, const char *key, const char *value)
{
    struct json_object *field;
    return json_object_object_get_ex(object, key, &field) &&
           json_object_is_type(field, json_type_string) &&
           (size_t)json_object_get_string_len(field) == strlen(value) &&
           strcmp(json_object_get_string(field), value) == 0;
}

static bool session_is_complete(const struct supervisor *s)
{
    if (!valid_session_id(s->session_id))
        return false;
    char path[sizeof(SESSION_DIR_PREFIX) + sizeof(s->session_id) + sizeof("/session.json")];
    snprintf(path, sizeof(path), "%s%s/session.json", SESSION_DIR_PREFIX, s->session_id);
    struct json_object *metadata = json_object_from_file(path);
    if (!metadata)
        return false;
    struct json_object *version;
    bool complete = json_object_is_type(metadata, json_type_object) &&
                    json_object_object_get_ex(metadata, "version", &version) &&
                    json_object_is_type(version, json_type_int) &&
                    json_object_get_int64(version) == 1 &&
                    equals_json_string(metadata, "session_id", s->session_id) &&
                    equals_json_string(metadata, "state", "complete");
    json_object_put(metadata);
    return complete;
}

static int stop_recording(struct supervisor *s)
{
    if (kill(s->child, SIGINT) < 0)
        return -1;
    s->stopped_ms = recorder_now_ms();
    s->state = STOPPING;
    return 0;
}

static void update_recording(struct supervisor *s)
{
    if (!s->child)
        return;

    read_recorder_log(s);
    int status;
    pid_t done;
    do
    {
        done = waitpid(s->child, &status, WNOHANG);
    } while (done < 0 && errno == EINTR);
    if (done == 0)
    {
        if (shutting_down && s->state == RECORDING && stop_recording(s) < 0 && !s->error[0])
            snprintf(s->error, sizeof(s->error), "stop recorder: %s", strerror(errno));
        return;
    }

    if (done < 0)
    {
        snprintf(s->error, sizeof(s->error), "waitpid: %s", strerror(errno));
    }
    else
    {
        /* The child can print its last lines between the first read and waitpid. */
        read_recorder_log(s);
        if (WIFSIGNALED(status))
            snprintf(s->error, sizeof(s->error), "recorder killed by signal %d", WTERMSIG(status));
        else if (!WIFEXITED(status) || WEXITSTATUS(status) != 0)
            snprintf(s->error, sizeof(s->error), "recorder exit=%d",
                     WIFEXITED(status) ? WEXITSTATUS(status) : -1);
        else if (!session_is_complete(s))
            snprintf(s->error, sizeof(s->error), "no matching complete session.json");
        else
            s->error[0] = '\0';
    }

    if (s->session_id[0])
        snprintf(s->last_session_id, sizeof(s->last_session_id), "%s", s->session_id);
    fprintf(stderr, "[control] %s%s%s log=%s\n",
            s->error[0] ? s->error : "complete",
            s->session_id[0] ? " session=" : "", s->session_id, s->log_path);
    close(s->log_fd);
    s->log_fd = -1;
    s->child = 0;
    s->state = IDLE;
    s->session_id[0] = '\0';
    s->started_ms = 0;
    s->stopped_ms = 0;
}

static int start_recording(struct supervisor *s, int lock_fd, int seconds, int mic)
{
    char duration[8], channel[2], log_path[] = RUN_LOG_TEMPLATE;
    snprintf(duration, sizeof(duration), "%d", seconds);
    snprintf(channel, sizeof(channel), "%d", mic);
    int output = mkstemp(log_path);
    if (output < 0)
        return -1;
    int input = -1;
    if (control_cloexec(output) < 0)
        goto fail;
    input = open(log_path, O_RDONLY | O_CLOEXEC);
    if (input < 0)
        goto fail;

    pid_t pid = fork();
    if (pid < 0)
        goto fail;
    if (pid == 0)
    {
        if (dup2(output, STDOUT_FILENO) < 0 || dup2(output, STDERR_FILENO) < 0)
            _exit(126);
        /* A crash of the supervisor must not allow a second recorder to start. */
        if (setsid() < 0 || fcntl(lock_fd, F_SETFD, 0) < 0)
        {
            dprintf(STDERR_FILENO, "prepare recorder: %s\n", strerror(errno));
            _exit(126);
        }
        execl("/proc/self/exe", "gsy-recorder", "record", "--seconds", duration,
              "--mic", channel, (char *)NULL);
        dprintf(STDERR_FILENO, "exec recorder: %s\n", strerror(errno));
        _exit(127);
    }

    close(output);
    s->child = pid;
    s->log_fd = input;
    snprintf(s->log_path, sizeof(s->log_path), "%s", log_path);
    s->state = STARTING;
    s->line_size = 0;
    s->skip_line = false;
    s->error[0] = '\0';
    return 0;

fail:
    {
        int saved = errno;
        close(output);
        if (input >= 0)
            close(input);
        unlink(log_path);
        errno = saved;
        return -1;
    }
}

static void send_status(int fd, const struct supervisor *s, const char *request_error)
{
    struct json_object *reply = json_object_new_object();
    if (!reply)
        return;
    uint64_t now = s->stopped_ms ? s->stopped_ms : recorder_now_ms();
    uint64_t elapsed = s->started_ms && now >= s->started_ms ? now - s->started_ms : 0;
    const char *error = request_error ? request_error : s->error;
    json_object_object_add(reply, "ok", json_object_new_boolean(!request_error));
    json_object_object_add(reply, "state", json_object_new_string(state_name(s->state)));
    json_object_object_add(reply, "session_id", s->session_id[0] ? json_object_new_string(s->session_id) : NULL);
    json_object_object_add(reply, "elapsed_ms", json_object_new_int64((int64_t)elapsed));
    json_object_object_add(reply, "last_session_id",
                           s->last_session_id[0] ? json_object_new_string(s->last_session_id) : NULL);
    json_object_object_add(reply, "error", error[0] ? json_object_new_string(error) : NULL);
    json_object_object_add(reply, "log", s->log_path[0] ? json_object_new_string(s->log_path) : NULL);
    control_write_line(fd, json_object_to_json_string_ext(reply, JSON_C_TO_STRING_PLAIN));
    json_object_put(reply);
}

static const char *handle_request(struct supervisor *s, int lock_fd, struct json_object *request)
{
    if (equals_json_string(request, "cmd", "status"))
        return NULL;
    if (equals_json_string(request, "cmd", "start"))
    {
        struct json_object *seconds, *mic;
        if (!json_object_object_get_ex(request, "seconds", &seconds) ||
            !json_object_object_get_ex(request, "mic", &mic) ||
            !json_object_is_type(seconds, json_type_int) || !json_object_is_type(mic, json_type_int))
            return "start requires integer seconds (1..300) and mic (0 or 1)";
        int64_t duration = json_object_get_int64(seconds);
        int64_t channel = json_object_get_int64(mic);
        if (duration < 1 || duration > 300 || channel < 0 || channel > 1)
            return "start requires integer seconds (1..300) and mic (0 or 1)";
        if (shutting_down)
            return "shutting down";
        if (s->state != IDLE)
            return "busy";
        if (start_recording(s, lock_fd, (int)duration, (int)channel) < 0)
        {
            snprintf(s->error, sizeof(s->error), "start recorder: %s", strerror(errno));
            return s->error;
        }
        return NULL;
    }
    if (equals_json_string(request, "cmd", "stop"))
    {
        if (s->state == STARTING)
            return "starting";
        if (s->state == RECORDING && stop_recording(s) < 0)
        {
            snprintf(s->error, sizeof(s->error), "stop recorder: %s", strerror(errno));
            return s->error;
        }
        return NULL;
    }
    return "unknown cmd";
}

static void handle_client(int fd, int lock_fd, struct supervisor *s)
{
    if (control_cloexec(fd) < 0)
        return;
    char line[CONTROL_LINE_SIZE];
    if (control_read_line(fd, line, sizeof(line)) < 0)
    {
        send_status(fd, s, "expected one newline-terminated JSON request");
        return;
    }
    struct json_object *request = control_parse_json(line);
    if (!request)
    {
        send_status(fd, s, "invalid JSON object");
        return;
    }
    update_recording(s);
    const char *error = handle_request(s, lock_fd, request);
    send_status(fd, s, error);
    json_object_put(request);
}

static int acquire_lock(void)
{
    if (mkdir(CONTROL_DIR, 0700) < 0 && errno != EEXIST)
        return -1;
    struct stat dir;
    if (lstat(CONTROL_DIR, &dir) < 0)
        return -1;
    if (!S_ISDIR(dir.st_mode) || dir.st_uid != geteuid() || (dir.st_mode & 077))
    {
        errno = EPERM;
        return -1;
    }

    int fd = open(CONTROL_DIR "/rec.lock", O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0)
        return -1;
    struct stat file;
    if (fstat(fd, &file) == 0)
    {
        if (!S_ISREG(file.st_mode) || file.st_uid != geteuid())
            errno = EPERM;
        else if (flock(fd, LOCK_EX | LOCK_NB) == 0)
            return fd;
    }
    int saved = errno;
    close(fd);
    errno = saved;
    return -1;
}

static int remove_stale_socket(const struct sockaddr_un *address)
{
    struct stat old;
    if (lstat(CONTROL_SOCKET, &old) < 0)
        return errno == ENOENT ? 0 : -1;
    if (!S_ISSOCK(old.st_mode) || old.st_uid != geteuid())
    {
        errno = EPERM;
        return -1;
    }
    int probe = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (probe < 0)
        return -1;
    int rc = connect(probe, (const struct sockaddr *)address, sizeof(*address));
    int saved = rc == 0 ? EADDRINUSE : errno;
    close(probe);
    if (saved == ECONNREFUSED)
        return unlink(CONTROL_SOCKET);
    errno = saved;
    return -1;
}

int control_serve(void)
{
    struct sigaction handler = {.sa_handler = on_signal};
    sigemptyset(&handler.sa_mask);
    if (sigaction(SIGINT, &handler, NULL) < 0 || sigaction(SIGTERM, &handler, NULL) < 0)
    {
        perror("[control] sigaction");
        return 1;
    }

    int lock_fd = acquire_lock();
    if (lock_fd < 0)
    {
        perror("[control] unable to lock " CONTROL_DIR);
        return 1;
    }

    struct sockaddr_un address = {.sun_family = AF_UNIX};
    _Static_assert(sizeof(CONTROL_SOCKET) <= sizeof(address.sun_path), "Unix socket path too long");
    memcpy(address.sun_path, CONTROL_SOCKET, sizeof(CONTROL_SOCKET));
    int listener = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (listener < 0 || remove_stale_socket(&address) < 0 ||
        bind(listener, (const struct sockaddr *)&address, sizeof(address)) < 0)
    {
        perror("[control] bind " CONTROL_SOCKET);
        if (listener >= 0)
            close(listener);
        close(lock_fd);
        return 1;
    }

    int result = 0;
    struct supervisor s = {.state = IDLE, .log_fd = -1};
    if (listen(listener, 8) < 0)
    {
        perror("[control] listen " CONTROL_SOCKET);
        result = 1;
        shutting_down = 1;
    }
    else
    {
        fprintf(stderr, "[control] listening on %s\n", CONTROL_SOCKET);
    }

    while (!shutting_down || s.child)
    {
        update_recording(&s);
        if (shutting_down)
        {
            if (s.child)
                poll(NULL, 0, 100);
            continue;
        }

        struct pollfd waiting = {.fd = listener, .events = POLLIN};
        int rc = poll(&waiting, 1, 100);
        if (rc == 0 || (rc < 0 && errno == EINTR))
            continue;
        if (rc < 0 || !(waiting.revents & POLLIN))
        {
            if (rc < 0)
                perror("[control] poll");
            else
                fprintf(stderr, "[control] listener closed unexpectedly\n");
            result = 1;
            shutting_down = 1;
            continue;
        }

        int client = accept(listener, NULL, NULL);
        if (client < 0)
        {
            if (errno == EINTR)
                continue;
            perror("[control] accept");
            result = 1;
            shutting_down = 1;
            continue;
        }
        handle_client(client, lock_fd, &s);
        close(client);
    }
    close(listener);
    if (unlink(CONTROL_SOCKET) < 0 && errno != ENOENT)
    {
        perror("[control] unlink " CONTROL_SOCKET);
        result = 1;
    }
    close(lock_fd);
    return result;
}
