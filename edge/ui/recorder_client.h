#ifndef GSYTRACE_M2_RECORDER_CLIENT_H
#define GSYTRACE_M2_RECORDER_CLIENT_H

#include <stdbool.h>
#include <stdint.h>

enum ui_state { UI_IDLE, UI_STARTING, UI_RECORDING, UI_STOPPING };
enum ui_action { UI_START, UI_STOP };

struct ui_snapshot {
    bool online;
    bool pending;
    enum ui_state state;
    uint64_t elapsed_ms;
    char session_id[37];
    char last_session_id[37];
    char error[160];
};

/* The UI thread owns initialization and shutdown. init returns -1 with errno on failure. */
int ui_recorder_init(unsigned seconds, int mic);
void ui_recorder_get(struct ui_snapshot *out);
bool ui_recorder_submit(enum ui_action action);
void ui_recorder_deinit(void);

#endif
