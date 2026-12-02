#ifndef GSYTRACE_CARE_CLIENT_H
#define GSYTRACE_CARE_CLIENT_H

#include <stdbool.h>

enum care_state { CARE_NONE, CARE_PENDING, CARE_NOTIFIED, CARE_ACKNOWLEDGED, CARE_CANCELLED };
struct care_status {
    enum care_state state;
    char id[37];
    int remaining_s;
    bool online;
    bool monitor_online;
    bool sending;
    bool test;
};

/* Returns 0 when unconfigured, 1 when enabled and -1 for a configuration error. */
int care_client_start(void);
void care_client_stop(void);
void care_client_get(struct care_status *out);
bool care_client_submit(const char *id, bool request_help);
#endif
