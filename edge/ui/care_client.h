#ifndef GSYTRACE_CARE_CLIENT_H
#define GSYTRACE_CARE_CLIENT_H

#include <stdbool.h>

enum care_state { CARE_NONE, CARE_PENDING, CARE_NOTIFIED, CARE_ACKNOWLEDGED, CARE_CANCELLED };
enum care_monitor_status {
    CARE_MONITOR_NONE,
    CARE_MONITOR_PRESENT,
    CARE_MONITOR_EMPTY,
    CARE_MONITOR_UNKNOWN,
    CARE_MONITOR_STANDING,
    CARE_MONITOR_LOW,
    CARE_MONITOR_VERIFYING,
};
struct care_status {
    enum care_state state;
    char id[37];
    int remaining_s;
    bool online;
    bool monitor_online;
    enum care_monitor_status monitor_status;
    bool sending;
    bool test;
    bool fall;
};

/* Returns 0 when unconfigured, 1 when enabled and -1 for a configuration error. */
int care_client_start(void);
void care_client_stop(void);
void care_client_get(struct care_status *out);
bool care_client_submit(const char *id, bool request_help);
#endif
