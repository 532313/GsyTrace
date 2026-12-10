#include "platform.h"
#include "care_alarm.h"
#include "care_client.h"
#include "care_panel.h"
#include "preview_receiver.h"
#include "lvgl.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

static lv_obj_t *state_label;
static bool pause_write_error;
static lv_obj_t *pause_label;
static const char pause_file[] = "/etc/gsytrace/care-paused";
static struct care_preview *preview;
static lv_obj_t *preview_canvas;
static lv_obj_t *preview_message;
static lv_obj_t *detection_label;
static _Alignas(64) uint16_t preview_pixels[CARE_PREVIEW_WIDTH * CARE_PREVIEW_HEIGHT];
static uint64_t preview_cursor_us;
static bool preview_available;

static void update_label(lv_obj_t *label, const char *text)
{
    if (strcmp(lv_label_get_text(label), text) != 0)
        lv_label_set_text(label, text);
}

static void show_object(lv_obj_t *object, bool visible)
{
    bool hidden = lv_obj_has_flag(object, LV_OBJ_FLAG_HIDDEN);
    if (visible && hidden)
        lv_obj_remove_flag(object, LV_OBJ_FLAG_HIDDEN);
    else if (!visible && !hidden)
        lv_obj_add_flag(object, LV_OBJ_FLAG_HIDDEN);
}

static const char *detection_text(enum care_monitor_status status)
{
    switch (status) {
    case CARE_MONITOR_PRESENT: return "Person detected";
    case CARE_MONITOR_EMPTY: return "No person detected";
    case CARE_MONITOR_UNKNOWN: return "Camera view unclear";
    case CARE_MONITOR_STANDING: return "Standing detected";
    case CARE_MONITOR_LOW: return "Checking for a fall";
    case CARE_MONITOR_VERIFYING: return "Verifying detection";
    default: return "";
    }
}

static void refresh_preview(bool paused)
{
    enum care_preview_state update = care_preview_poll(preview, preview_pixels,
        sizeof(preview_pixels) / sizeof(preview_pixels[0]), &preview_cursor_us);
    if (paused || update == CARE_PREVIEW_OFFLINE)
        preview_available = false;
    else if (update == CARE_PREVIEW_UPDATED)
        preview_available = true;

    show_object(preview_canvas, preview_available);
    show_object(preview_message, !paused && !preview_available);
    if (preview_available && update == CARE_PREVIEW_UPDATED)
        lv_obj_invalidate(preview_canvas);
}

static void refresh(lv_timer_t *timer)
{
    (void)timer;
    care_panel_refresh();
    struct care_status state;
    care_client_get(&state);
    bool paused = access(pause_file, F_OK) == 0;
    const char *message = "Connecting...";
    if (pause_write_error)
        message = "Mode change failed";
    else if (paused)
        message = "Monitoring paused";
    else if (state.online && state.monitor_online)
        message = "Monitoring active";
    refresh_preview(paused);
    const char *detail = "";
    if (!paused && state.online && state.monitor_online && !pause_write_error)
        detail = detection_text(state.monitor_status);
    update_label(state_label, message);
    update_label(detection_label, detail);
    update_label(pause_label, paused ? "Resume" : "Pause");
}

static void toggle_monitor(lv_event_t *event)
{
    (void)event;
    pause_write_error = false;
    if (unlink(pause_file) < 0) {
        if (errno == ENOENT) {
            int fd = open(pause_file, O_WRONLY | O_CREAT | O_EXCL, 0600);
            if (fd < 0 || close(fd) < 0)
                pause_write_error = true;
        } else {
            pause_write_error = true;
        }
    }
    refresh(NULL);
}

static void create_preview(lv_obj_t *screen)
{
    preview_canvas = lv_canvas_create(screen);
    lv_canvas_set_buffer(preview_canvas, preview_pixels, CARE_PREVIEW_WIDTH, CARE_PREVIEW_HEIGHT,
                         LV_COLOR_FORMAT_RGB565);
    lv_obj_align(preview_canvas, LV_ALIGN_TOP_MID, 0, 0);
    lv_obj_add_flag(preview_canvas, LV_OBJ_FLAG_HIDDEN);

    preview_message = lv_label_create(screen);
    lv_obj_set_style_text_font(preview_message, &lv_font_montserrat_18, 0);
    lv_label_set_text(preview_message, "Waiting for camera");
    lv_obj_align(preview_message, LV_ALIGN_TOP_MID, 0, 76);

    lv_obj_align(state_label, LV_ALIGN_BOTTOM_LEFT, 10, -29);
    detection_label = lv_label_create(screen);
    lv_obj_set_style_text_font(detection_label, &lv_font_montserrat_16, 0);
    lv_obj_set_style_text_color(detection_label, lv_color_hex(0xbdd1df), 0);
    lv_obj_align(detection_label, LV_ALIGN_BOTTOM_LEFT, 10, -3);
    lv_obj_t *toggle = lv_button_create(screen);
    lv_obj_set_size(toggle, 106, 46);
    lv_obj_align(toggle, LV_ALIGN_BOTTOM_RIGHT, -8, -7);
    lv_obj_set_style_bg_color(toggle, lv_color_hex(0x217360), 0);
    lv_obj_add_event_cb(toggle, toggle_monitor, LV_EVENT_CLICKED, NULL);
    pause_label = lv_label_create(toggle);
    lv_obj_set_style_text_font(pause_label, &lv_font_montserrat_18, 0);
    lv_obj_set_style_text_color(pause_label, lv_color_white(), 0);
    lv_obj_center(pause_label);
}

static void create_screen(void)
{
    lv_obj_t *screen = lv_screen_active();
    lv_obj_remove_flag(screen, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_style_bg_color(screen, lv_color_hex(0x142439), 0);
    lv_obj_set_style_text_color(screen, lv_color_white(), 0);

    state_label = lv_label_create(screen);
    lv_obj_set_style_text_font(state_label, &lv_font_montserrat_18, 0);
    lv_obj_set_style_text_color(state_label, lv_color_white(), 0);
    create_preview(screen);
}

int main(int argc, char **argv)
{
    const char *touch = UI_BOARD_TOUCH;
    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--touch") == 0 && i + 1 < argc)
            touch = argv[++i];
        else {
            fprintf(stderr, "Usage: %s [--touch /dev/input/eventN]\n", argv[0]);
            return 2;
        }
    }
    if (ui_platform_init(UI_BOARD_FB, touch) < 0)
        return 1;
    if (care_client_start() < 0) {
        fprintf(stderr, "Invalid care service configuration or token file\n");
        ui_platform_close();
        return 1;
    }
    preview = care_preview_open();
    if (!preview)
        perror("care preview startup");

    create_screen();
    care_panel_create(lv_screen_active());
    refresh(NULL);
    lv_timer_t *timer = lv_timer_create(refresh, 100, NULL);
    if (timer) {
        ui_platform_run();
        lv_timer_delete(timer);
    }
    care_preview_close(preview);
    care_alarm_shutdown();
    care_client_stop();
    ui_platform_close();
    return timer ? 0 : 1;
}
