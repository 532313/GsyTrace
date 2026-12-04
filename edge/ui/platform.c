#define _POSIX_C_SOURCE 200809L
#include "platform.h"
#include "lvgl.h"

#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t exiting;

static void on_exit_signal(int signo)
{
    (void)signo;
    exiting = 1;
}

static uint32_t tick_ms(void)
{
    struct timespec now = {0};
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint32_t)((uint64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000);
}

static int open_touch(lv_display_t *display, const char *path)
{
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        perror(path);
        return -1;
    }

    char name[32] = {0};
    bool board_touch = ioctl(fd, EVIOCGNAME(sizeof(name) - 1), name) >= 0 &&
                       strcmp(name, "fts_ts") == 0;

    struct input_absinfo x, y;
    /* FocalTech exposes multitouch axes. LVGL 9.2's auto-probe uses ABS_X/Y. */
    int have_axes = ioctl(fd, EVIOCGABS(ABS_MT_POSITION_X), &x) == 0 &&
                    ioctl(fd, EVIOCGABS(ABS_MT_POSITION_Y), &y) == 0;
    if (!have_axes)
        have_axes = ioctl(fd, EVIOCGABS(ABS_X), &x) == 0 &&
                    ioctl(fd, EVIOCGABS(ABS_Y), &y) == 0;
    close(fd);
    if (!have_axes || x.minimum >= x.maximum || y.minimum >= y.maximum) {
        fprintf(stderr, "Cannot read usable touch axes from %s\n", path);
        return -1;
    }

    lv_indev_t *touch = lv_evdev_create(LV_INDEV_TYPE_POINTER, path);
    if (!touch) {
        fprintf(stderr, "LVGL cannot open %s\n", path);
        return -1;
    }
    lv_indev_set_display(touch, display);
    if (board_touch) {
        /* The board's 240x320 FocalTech panel reports a larger axis range.
         * Rotate its raw coordinates by 270 degrees for the 320x240 display. */
        enum { FTS_RAW_X_MAX = 240, FTS_RAW_Y_MAX = 320 };
        lv_evdev_set_swap_axes(touch, true);
        lv_evdev_set_calibration(touch, 0, FTS_RAW_X_MAX, FTS_RAW_Y_MAX, 0);
    } else {
        lv_evdev_set_calibration(touch, x.minimum, y.minimum, x.maximum, y.maximum);
    }

    printf("touch=%s x=%d..%d y=%d..%d%s\n", path,
           x.minimum, x.maximum, y.minimum, y.maximum,
           board_touch ? " (FocalTech 240x320, rotated 270 degrees)" : "");
    return 0;
}

int ui_platform_init(const char *fb_path, const char *touch_path)
{
    struct sigaction handler = {.sa_handler = on_exit_signal};
    sigemptyset(&handler.sa_mask);
    if (sigaction(SIGINT, &handler, NULL) < 0 ||
        sigaction(SIGTERM, &handler, NULL) < 0) {
        perror("sigaction");
        return -1;
    }

    lv_init();
    lv_tick_set_cb(tick_ms);
    lv_display_t *display = lv_linux_fbdev_create();
    if (display) {
        lv_linux_fbdev_set_file(display, fb_path);
        int width = lv_display_get_horizontal_resolution(display);
        int height = lv_display_get_vertical_resolution(display);
        if (width == 320 && height == 240 &&
            lv_display_get_color_format(display) == LV_COLOR_FORMAT_RGB565) {
            printf("display=%s %dx%d RGB565\n", fb_path, width, height);
            if (!touch_path || open_touch(display, touch_path) == 0) {
                fflush(stdout);
                return 0;
            }
        } else {
            fprintf(stderr, "%s reported %dx%d, expected 320x240 RGB565\n",
                    fb_path, width, height);
        }
    }
    lv_deinit();
    return -1;
}

void ui_platform_run(void)
{
    const struct timespec interval = {.tv_nsec = 5000000};
    while (!exiting) {
        lv_timer_handler();
        nanosleep(&interval, NULL);
    }
}

void ui_platform_close(void)
{
    lv_deinit();
}
