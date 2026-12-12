#define _POSIX_C_SOURCE 200809L
#include "care_client.h"

#include <ctype.h>
#include <curl/curl.h>
#include <json-c/json.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t wake = PTHREAD_COND_INITIALIZER;
static pthread_t worker;
static bool started, stopping, queued, help;
static char action_id[37];
static struct care_status latest;
static CURL *client;
static struct curl_slist *headers;
static char boot_id[37];
static time_t last_anchor_s;

struct response {
    char body[2048];
    size_t size;
};

static size_t collect(char *data, size_t size, size_t count, void *context)
{
    struct response *reply = context;
    size_t n = size * count;
    if (n >= sizeof(reply->body) - reply->size)
        return 0;
    memcpy(reply->body + reply->size, data, n);
    reply->size += n;
    reply->body[reply->size] = 0;
    return n;
}

static bool valid_id(const char *id)
{
    if (strlen(id) != 36)
        return false;
    for (size_t i = 0; i < 36; ++i) {
        if (i == 8 || i == 13 || i == 18 || i == 23) {
            if (id[i] != '-')
                return false;
        } else if (!isxdigit((unsigned char)id[i])) {
            return false;
        }
    }
    return true;
}

static const char *text_field(struct json_object *object, const char *name)
{
    struct json_object *field;
    if (!json_object_object_get_ex(object, name, &field) || !json_object_is_type(field, json_type_string))
        return "";
    return json_object_get_string(field);
}

static enum care_monitor_status parse_monitor_status(struct json_object *root)
{
    static const struct {
        const char *value;
        enum care_monitor_status status;
    } states[] = {
        {"present", CARE_MONITOR_PRESENT},
        {"empty", CARE_MONITOR_EMPTY},
        {"unknown", CARE_MONITOR_UNKNOWN},
        {"standing", CARE_MONITOR_STANDING},
        {"low", CARE_MONITOR_LOW},
        {"verifying", CARE_MONITOR_VERIFYING},
    };
    const char *value = text_field(root, "monitor_status");
    for (size_t i = 0; i < sizeof(states) / sizeof(states[0]); ++i)
        if (strcmp(value, states[i].value) == 0)
            return states[i].status;
    return CARE_MONITOR_NONE;
}

static bool parse_event(struct json_object *root, struct care_status *status)
{
    struct json_object *event;
    if (!root || !json_object_object_get_ex(root, "event", &event))
        return false;
    struct json_object *monitor;
    if (json_object_object_get_ex(root, "monitor_online", &monitor) &&
        json_object_is_type(monitor, json_type_boolean))
        status->monitor_online = json_object_get_boolean(monitor);
    if (status->monitor_online)
        status->monitor_status = parse_monitor_status(root);
    if (!event)
        return true;

    const char *id = text_field(event, "id");
    if (!valid_id(id))
        return false;
    strcpy(status->id, id);
    const char *state = text_field(event, "state");
    if (strcmp(state, "pending") == 0)
        status->state = CARE_PENDING;
    else if (strcmp(state, "notified") == 0)
        status->state = CARE_NOTIFIED;
    else if (strcmp(state, "acknowledged") == 0)
        status->state = CARE_ACKNOWLEDGED;
    else if (strcmp(state, "cancelled") == 0)
        status->state = CARE_CANCELLED;
    else
        return false;
    struct json_object *remaining;
    if (!json_object_object_get_ex(event, "remaining_s", &remaining) ||
        !json_object_is_type(remaining, json_type_int))
        return false;
    status->remaining_s = json_object_get_int(remaining);
    const char *source = text_field(event, "source");
    status->test = strcmp(source, "test") == 0;
    status->fall = strcmp(source, "fall") == 0;
    return true;
}

static bool exchange(const char *action, struct care_status *next)
{
    struct response reply = {0};
    curl_easy_setopt(client, CURLOPT_WRITEDATA, &reply);
    if (action)
        curl_easy_setopt(client, CURLOPT_POSTFIELDS, action);
    else
        curl_easy_setopt(client, CURLOPT_HTTPGET, 1L);
    /* The camera timestamps frames with CLOCK_MONOTONIC on this boot. */
    struct timespec stamp = {0};
    char value[96];
    struct curl_slist anchor = {.data = value, .next = headers};
    bool send_clock = !action && boot_id[0] && clock_gettime(CLOCK_MONOTONIC, &stamp) == 0 &&
                      (!last_anchor_s || stamp.tv_sec - last_anchor_s >= 5);
    if (send_clock) {
        long long us = (long long)stamp.tv_sec * 1000000 + stamp.tv_nsec / 1000;
        snprintf(value, sizeof(value), "X-Gsy-Clock: %s %lld", boot_id, us);
        curl_easy_setopt(client, CURLOPT_HTTPHEADER, &anchor);
    }
    long code = 0;
    CURLcode result = curl_easy_perform(client);
    if (send_clock)
        curl_easy_setopt(client, CURLOPT_HTTPHEADER, headers);
    if (result != CURLE_OK ||
        curl_easy_getinfo(client, CURLINFO_RESPONSE_CODE, &code) != CURLE_OK || code != 200)
        return false;
    if (send_clock)
        last_anchor_s = stamp.tv_sec;

    struct json_object *root = json_tokener_parse(reply.body);
    bool ok = parse_event(root, next);
    json_object_put(root);
    return ok;
}

static void *run(void *unused)
{
    (void)unused;
    pthread_mutex_lock(&lock);
    while (!stopping) {
        char body[100];
        bool sending = queued;
        if (sending) {
            snprintf(body, sizeof(body), "{\"id\":\"%s\",\"action\":\"%s\"}",
                     action_id, help ? "help" : "cancel");
            queued = false;
        }
        pthread_mutex_unlock(&lock);
        struct care_status next = {0};
        bool ok = exchange(sending ? body : NULL, &next);
        pthread_mutex_lock(&lock);
        if (ok) {
            if (queued && (next.state != CARE_PENDING || strcmp(action_id, next.id) != 0))
                queued = false;
            next.online = true;
            latest = next;
        } else {
            latest.online = false;
            latest.monitor_online = false;
            latest.monitor_status = CARE_MONITOR_NONE;
        }
        /* A click accepted during a failed GET still awaits its first POST.
         * An attempted POST already consumed its own queue entry above. */
        latest.sending = queued;

        /* A lost POST reply may still have committed. Re-read before displaying a result. */
        if (sending && !ok)
            continue;
        struct timespec timeout;
        clock_gettime(CLOCK_REALTIME, &timeout);
        timeout.tv_sec++;
        if (!stopping && !queued)
            pthread_cond_timedwait(&wake, &lock, &timeout);
    }
    pthread_mutex_unlock(&lock);
    return NULL;
}

static int configure(const char *base, const char *path)
{
    char endpoint[512];
    char auth[320] = "Authorization: Bearer ";
    char *token = auth + strlen(auth);
    FILE *f = fopen(path, "r");
    if (!f)
        return -1;
    bool read = fgets(token, 256, f) != NULL;
    int extra = fgetc(f);
    fclose(f);
    if (!read || extra != EOF)
        return -1;
    token[strcspn(token, "\r\n")] = '\0';
    if (!*token)
        return -1;
    for (const unsigned char *c = (const unsigned char *)token; *c; ++c)
        if (*c <= ' ' || *c >= 127)
            return -1;
    if (snprintf(endpoint, sizeof(endpoint), "%s/api/care/board", base) >= (int)sizeof(endpoint))
        return -1;
    FILE *boot = fopen("/proc/sys/kernel/random/boot_id", "r");
    if (boot) {
        if (!fgets(boot_id, sizeof(boot_id), boot) || !valid_id(boot_id))
            boot_id[0] = '\0';
        fclose(boot);
    }
    if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK)
        return -1;
    client = curl_easy_init();
    headers = curl_slist_append(NULL, auth);
    struct curl_slist *both = headers ? curl_slist_append(headers, "Content-Type: application/json") : NULL;
    if (!client || !both)
        return -1;
    headers = both;
    curl_easy_setopt(client, CURLOPT_URL, endpoint);
    curl_easy_setopt(client, CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(client, CURLOPT_PROTOCOLS, (long)(CURLPROTO_HTTP | CURLPROTO_HTTPS));
    curl_easy_setopt(client, CURLOPT_CONNECTTIMEOUT_MS, 1200L);
    curl_easy_setopt(client, CURLOPT_TIMEOUT_MS, 2000L);
    curl_easy_setopt(client, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(client, CURLOPT_NOPROXY, "*");
    curl_easy_setopt(client, CURLOPT_WRITEFUNCTION, collect);
    return 0;
}

int care_client_start(void)
{
    const char *base = getenv("GSY_CARE_HUB_URL");
    const char *file = getenv("GSY_CARE_BOARD_TOKEN_FILE");
    if (!base || !*base || !file || !*file)
        return -1;
    if (configure(base, file) < 0 || pthread_create(&worker, NULL, run, NULL) != 0) {
        if (client)
            curl_easy_cleanup(client);
        curl_slist_free_all(headers);
        curl_global_cleanup();
        return -1;
    }
    started = true;
    return 0;
}

void care_client_get(struct care_status *out)
{
    pthread_mutex_lock(&lock);
    *out = latest;
    pthread_mutex_unlock(&lock);
}

bool care_client_submit(const char *id, bool request_help)
{
    pthread_mutex_lock(&lock);
    bool accepted = latest.online && !latest.sending && latest.state == CARE_PENDING &&
                    strcmp(latest.id, id) == 0;
    if (accepted) {
        strcpy(action_id, latest.id);
        help = request_help;
        latest.sending = queued = true;
        pthread_cond_signal(&wake);
    }
    pthread_mutex_unlock(&lock);
    return accepted;
}

void care_client_stop(void)
{
    if (!started)
        return;
    pthread_mutex_lock(&lock);
    stopping = true;
    pthread_cond_signal(&wake);
    pthread_mutex_unlock(&lock);
    pthread_join(worker, NULL);
    curl_easy_cleanup(client);
    curl_slist_free_all(headers);
    curl_global_cleanup();
}
