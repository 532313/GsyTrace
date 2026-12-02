#include "platform.h"
#include "care_client.h"
#include "care_panel.h"
#include "recorder_client.h"
#include "lvgl.h"

#include <stdio.h>
#include <string.h>

LV_FONT_DECLARE(gsy_ui_font);

static lv_obj_t *state_label;
static lv_obj_t *elapsed_label;
static lv_obj_t *error_label;
static lv_obj_t *start_button;
static lv_obj_t *stop_button;
static bool status_only;

static void update_label(lv_obj_t *label, const char *text)
{
    if (strcmp(lv_label_get_text(label), text) != 0)
        lv_label_set_text(label, text);
}

static void set_button_enabled(lv_obj_t *button, bool enabled)
{
    bool disabled = lv_obj_has_state(button, LV_STATE_DISABLED);
    if (enabled && disabled)
        lv_obj_remove_state(button, LV_STATE_DISABLED);
    else if (!enabled && !disabled)
        lv_obj_add_state(button, LV_STATE_DISABLED);
}

static void refresh(lv_timer_t *timer)
{
    (void)timer;
    care_panel_refresh();
    static const char *const states[] = {"空闲", "启动中", "录制中", "收尾中"};
    static char logged_error[160];
    struct ui_snapshot snapshot;
    ui_recorder_get(&snapshot);

    const char *state = snapshot.online ? states[snapshot.state] : "未连接";
    update_label(state_label, state);

    unsigned long long seconds = snapshot.elapsed_ms / 1000;
    char elapsed[24];
    snprintf(elapsed, sizeof(elapsed), "%02llu:%02llu", seconds / 60, seconds % 60);
    update_label(elapsed_label, elapsed);

    const char *message = snapshot.pending ? "请求中" : "";
    if (snapshot.online && snapshot.error[0] && !snapshot.pending)
        message = "操作失败";
    update_label(error_label, message);

    if (strcmp(logged_error, snapshot.error) != 0) {
        snprintf(logged_error, sizeof(logged_error), "%s", snapshot.error);
        if (*logged_error)
            fprintf(stderr, "[m2-ui] %s\n", logged_error);
    }

    bool can_operate = snapshot.online && !snapshot.pending && !status_only;
    set_button_enabled(start_button, can_operate && snapshot.state == UI_IDLE);
    set_button_enabled(stop_button, can_operate && snapshot.state == UI_RECORDING);
}

static void start_clicked(lv_event_t *event)
{
    (void)event;
    if (!status_only && ui_recorder_submit(UI_START))
        refresh(NULL);
}

static void stop_clicked(lv_event_t *event)
{
    (void)event;
    if (!status_only && ui_recorder_submit(UI_STOP))
        refresh(NULL);
}

static lv_obj_t *make_button(lv_obj_t *screen, const char *text,
                            int x, uint32_t color, lv_event_cb_t on_click)
{
    lv_obj_t *button = lv_button_create(screen);
    lv_obj_set_size(button, 126, 64);
    lv_obj_align(button, LV_ALIGN_BOTTOM_MID, x, -20);
    lv_obj_set_style_bg_color(button, lv_color_hex(color), 0);
    lv_obj_set_style_bg_color(button, lv_color_hex(0x46586e), LV_STATE_DISABLED);
    lv_obj_add_state(button, LV_STATE_DISABLED);
    lv_obj_add_event_cb(button, on_click, LV_EVENT_CLICKED, NULL);
    lv_obj_t *label = lv_label_create(button);
    lv_obj_set_style_text_font(label, &gsy_ui_font, 0);
    lv_obj_set_style_text_color(label, lv_color_white(), 0);
    lv_label_set_text(label, text);
    lv_obj_center(label);
    return button;
}

static void create_screen(void)
{
    lv_obj_t *screen = lv_screen_active();
    lv_obj_remove_flag(screen, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_style_bg_color(screen, lv_color_hex(0x142439), 0);
    lv_obj_set_style_text_color(screen, lv_color_white(), 0);

    state_label = lv_label_create(screen);
    lv_obj_set_style_text_font(state_label, &gsy_ui_font, 0);
    lv_obj_set_style_text_color(state_label, lv_color_white(), 0);
    lv_obj_align(state_label, LV_ALIGN_TOP_MID, 0, 24);

    elapsed_label = lv_label_create(screen);
    lv_obj_set_style_text_color(elapsed_label, lv_color_hex(0xc0d4e9), 0);
    lv_obj_align(elapsed_label, LV_ALIGN_TOP_MID, 0, 70);

    error_label = lv_label_create(screen);
    lv_obj_set_style_text_font(error_label, &gsy_ui_font, 0);
    lv_obj_set_style_text_color(error_label, lv_color_hex(0xffda9d), 0);
    lv_obj_align(error_label, LV_ALIGN_TOP_MID, 0, 96);

    start_button = make_button(screen, "开始", -72, 0x217360, start_clicked);
    stop_button = make_button(screen, "结束", 72, 0xa13b48, stop_clicked);
}

int main(int argc, char **argv)
{
    const char *touch = UI_BOARD_TOUCH;
    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--status-only") == 0)
            status_only = true;
        else if (strcmp(argv[i], "--touch") == 0 && i + 1 < argc)
            touch = argv[++i];
        else {
            fprintf(stderr, "Usage: %s [--status-only] [--touch /dev/input/eventN]\n", argv[0]);
            return 2;
        }
    }
    if (ui_platform_init(UI_BOARD_FB, touch) < 0)
        return 1;
    int care = status_only ? 0 : care_client_start();
    if (care < 0) {
        fprintf(stderr, "Invalid care service configuration or token file\n");
        ui_platform_close();
        return 1;
    }
    /* The course detector starts after a recording closes. */
    if (ui_recorder_init(care > 0 ? 12 : 60, 0) < 0) {
        perror("ui_recorder_init");
        care_client_stop();
        ui_platform_close();
        return 1;
    }
    create_screen();
    if (care > 0)
        care_panel_create(lv_screen_active());
    refresh(NULL);
    lv_timer_t *timer = lv_timer_create(refresh, 100, NULL);
    if (timer) {
        ui_platform_run();
        lv_timer_delete(timer);
    }
    ui_recorder_deinit();
    care_client_stop();
    ui_platform_close();
    return timer ? 0 : 1;
}
