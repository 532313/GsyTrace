#include "recorder.h"
#include "session_store.h"
#include "control.h"

#include <errno.h>
#include <signal.h>
#include <time.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

uint64_t recorder_now_us(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000 + (uint64_t)now.tv_nsec / 1000;
}

uint64_t recorder_now_ms(void)
{
    return recorder_now_us() / 1000;
}

bool recorder_wait_start(struct recorder *r)
{
    const struct timespec tick = {.tv_nsec = 5000000};

    atomic_fetch_add(&r->ready_count, 1);
    while (!recorder_should_stop(r) && !atomic_load(&r->start))
        nanosleep(&tick, NULL);

    return !recorder_should_stop(r);
}

static void *video_thread(void *arg)
{
    struct recorder *r = arg;
    fprintf(stderr, "[video] started\n");

    r->video_exit = video_capture_run(r);
    if (r->video_exit != 0)
        atomic_store(&r->stop, true);

    fprintf(stderr, "[video] exit=%d\n", r->video_exit);
    return NULL;
}

static void *audio_thread(void *arg)
{
    struct recorder *r = arg;
    fprintf(stderr, "[audio] started\n");

    r->audio_exit = audio_capture_run(r);
    if (r->audio_exit != 0)
        atomic_store(&r->stop, true);

    fprintf(stderr, "[audio] exit=%d\n", r->audio_exit);
    return NULL;
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "serve") == 0)
        return control_serve();

    if ((argc != 6 && argc != 8) || strcmp(argv[1], "record") != 0 ||
        strcmp(argv[2], "--seconds") != 0 || strcmp(argv[4], "--mic") != 0 ||
        (strcmp(argv[5], "0") != 0 && strcmp(argv[5], "1") != 0) ||
        (argc == 8 && strcmp(argv[6], "--reserve-mib") != 0))
    {
        fprintf(stderr, "Usage: %s record --seconds N --mic 0|1 [--reserve-mib N]\n", argv[0]);
        fprintf(stderr, "       %s serve\n", argv[0]);
        return 2;
    }

    char *end = NULL;
    const uint64_t mib = 1024 * 1024;
    uint64_t reserve_bytes = 256 * mib;
    if (argc == 8)
    {
        errno = 0;
        unsigned long long reserve_mib = strtoull(argv[7], &end, 10);
        if (errno != 0 || argv[7][0] < '0' || argv[7][0] > '9' ||
            end == argv[7] || *end != '\0' || reserve_mib > UINT64_MAX / mib)
        {
            fprintf(stderr, "Invalid --reserve-mib value\n");
            return 2;
        }
        reserve_bytes = (uint64_t)reserve_mib * mib;
    }

    errno = 0;
    long seconds = strtol(argv[3], &end, 10);
    if (errno != 0 || end == argv[3] || *end != '\0' ||
        seconds < 1 || seconds > 300)
    {
        fprintf(stderr, "--seconds must be between 1 and 300\n");
        return 2;
    }

    if (setenv("HDR_MODE", "0", 1) != 0)
    {
        perror("setenv HDR_MODE");
        return 1;
    }

    sigset_t stop_signals;
    sigemptyset(&stop_signals);
    sigaddset(&stop_signals, SIGINT);
    sigaddset(&stop_signals, SIGTERM);

    int rc = pthread_sigmask(SIG_BLOCK, &stop_signals, NULL);
    if (rc != 0)
    {
        fprintf(stderr, "pthread_sigmask: %s\n", strerror(rc));
        return 1;
    }

    struct recorder r = {.mic = argv[5][0] - '0'};
    atomic_init(&r.stop, false);
    atomic_init(&r.start, false);
    atomic_init(&r.ready_count, 0);
    if (session_store_begin(&r.store, "/mnt/sdcard", reserve_bytes) != 0)
    {
        perror("[storage] begin SD recording");
        return 1;
    }
    fprintf(stderr, "session_dir=%s\n", session_store_path(r.store));

    pthread_t video_tid;
    pthread_t audio_tid;

    rc = pthread_create(&video_tid, NULL, video_thread, &r);
    if (rc != 0)
    {
        fprintf(stderr, "pthread_create(video): %s\n", strerror(rc));
        session_store_finish(r.store, false, 0, recorder_now_us());
        session_store_destroy(r.store);
        return 1;
    }

    rc = pthread_create(&audio_tid, NULL, audio_thread, &r);
    if (rc != 0)
    {
        fprintf(stderr, "pthread_create(audio): %s\n", strerror(rc));
        atomic_store(&r.stop, true);
        if (pthread_join(video_tid, NULL) != 0)
            abort();
        session_store_finish(r.store, false, 0, recorder_now_us());
        session_store_destroy(r.store);
        return 1;
    }

    const uint64_t ready_deadline = recorder_now_us() + 10000000;
    const struct timespec tick = {.tv_nsec = 20000000};
    uint64_t started_us = 0;
    uint64_t recording_deadline = 0;
    int control_failed = 0;
    const char *reason = "capture_error";

    while (!recorder_should_stop(&r))
    {
        uint64_t now = recorder_now_us();
        if (session_store_check(r.store) != 0)
        {
            perror("[storage] session error");
            reason = "storage_error";
            control_failed = 1;
            break;
        }

        if (!atomic_load(&r.start))
        {
            if (atomic_load(&r.ready_count) == 2)
            {
                started_us = now;
                if (session_store_mark_started(r.store, started_us) != 0)
                {
                    perror("[storage] persist recording start");
                    reason = "storage_error";
                    control_failed = 1;
                    break;
                }
                recording_deadline = recorder_now_us() + (uint64_t)seconds * 1000000;
                fprintf(stderr, "START mono_ms=%llu\n",
                        (unsigned long long)(started_us / 1000));
                atomic_store(&r.start, true);
            }
            else if (now >= ready_deadline)
            {
                reason = "startup_timeout";
                control_failed = 1;
                break;
            }
        }
        else if (now >= recording_deadline)
        {
            reason = "deadline";
            break;
        }

        int signo = sigtimedwait(&stop_signals, NULL, &tick);
        if (signo == SIGINT || signo == SIGTERM)
        {
            reason = signo == SIGINT ? "SIGINT" : "SIGTERM";
            break;
        }
        if (signo < 0 && errno != EAGAIN && errno != EINTR)
        {
            perror("sigtimedwait");
            reason = "signal_wait_error";
            control_failed = 1;
            break;
        }
    }

    fprintf(stderr, "STOP reason=%s\n", reason);
    atomic_store(&r.stop, true);

    int video_join = pthread_join(video_tid, NULL);
    int audio_join = pthread_join(audio_tid, NULL);
    if (video_join || audio_join)
    {
        fprintf(stderr, "pthread_join: video=%d audio=%d\n",
                video_join, audio_join);
        abort();
    }

    printf("video_exit=%d\n", r.video_exit);
    printf("audio_exit=%d\n", r.audio_exit);
    bool complete = started_us != 0 && !control_failed &&
                    r.video_exit == 0 && r.audio_exit == 0;
    if (session_store_finish(r.store, complete, started_us, recorder_now_us()) != 0)
    {
        perror("[storage] finish SD recording");
        complete = false;
    }
    session_store_destroy(r.store);
    return complete ? 0 : 1;
}
