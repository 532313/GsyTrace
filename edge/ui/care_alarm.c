#define _POSIX_C_SOURCE 200809L
#include "care_alarm.h"
#include "care_client.h"

#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>

extern char **environ;

static char last_alert_id[sizeof(((struct care_status *)0)->id)];
static pid_t player;
static bool interrupted;

static void reap_player(int options)
{
    if (player <= 0)
        return;
    int status;
    pid_t result;
    do {
        result = waitpid(player, &status, options);
    } while (result < 0 && errno == EINTR);
    if (result == 0)
        return;
    if (result < 0)
        perror("care alarm wait");
    else if (!interrupted && (!WIFEXITED(status) || WEXITSTATUS(status) != 0))
        fprintf(stderr, "Care alarm audio playback failed\n");
    player = 0;
    interrupted = false;
}

static void stop_player(void)
{
    if (player > 0 && !interrupted) {
        // Close the playback device immediately when the resident responds.
        if (kill(player, SIGKILL) < 0 && errno != ESRCH)
            perror("care alarm stop");
        interrupted = true;
    }
}

void care_alarm_update(const struct care_status *status)
{
    reap_player(WNOHANG);
    bool pending = status->online && status->fall && status->state == CARE_PENDING &&
                   status->remaining_s > 0 && !status->sending;
    if (!pending) {
        stop_player();
        return;
    }
    if (!status->id[0] || strcmp(status->id, last_alert_id) == 0)
        return;
    if (player > 0) {
        stop_player();
        return;
    }

    // Polling and reconnects can return the same event repeatedly.
    strcpy(last_alert_id, status->id);
    char *path = getenv("GSY_CARE_ALERT_WAV");
    if (!path || !*path) {
        fprintf(stderr, "Care alarm audio path is missing\n");
        return;
    }
    char *args[] = {"aplay", "-q", "-D", "plughw:0,0", path, NULL};
    pid_t child;
    int rc = posix_spawnp(&child, args[0], NULL, NULL, args, environ);
    if (rc != 0) {
        fprintf(stderr, "Care alarm could not start aplay: %s\n", strerror(rc));
        return;
    }
    player = child;
}

void care_alarm_shutdown(void)
{
    stop_player();
    reap_player(0);
}
