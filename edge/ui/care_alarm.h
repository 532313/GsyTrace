#ifndef GSYTRACE_CARE_ALARM_H
#define GSYTRACE_CARE_ALARM_H

struct care_status;

void care_alarm_update(const struct care_status *status);
void care_alarm_shutdown(void);

#endif
