#include "care_panel.h"
#include "care_alarm.h"
#include "care_client.h"

#include <stdio.h>
#include <string.h>

static lv_obj_t *panel, *heading, *detail, *badge, *cancel_button, *help_button;
static char visible_id[37];
static uint32_t cancel_tick;
static bool cancel_notice;

static void show(lv_obj_t *object, bool visible)
{
    if (visible)
        lv_obj_remove_flag(object, LV_OBJ_FLAG_HIDDEN);
    else
        lv_obj_add_flag(object, LV_OBJ_FLAG_HIDDEN);
}

static void label_text(lv_obj_t *object, const char *value)
{
    if (strcmp(lv_label_get_text(object), value) != 0)
        lv_label_set_text(object, value);
}

static void clicked(lv_event_t *event)
{
    lv_obj_t *target = lv_event_get_target(event);
    care_client_submit(visible_id, target == help_button);
    care_panel_refresh();
}

static lv_obj_t *button(const char *label, int x, unsigned color)
{
    lv_obj_t *b = lv_button_create(panel);
    lv_obj_set_size(b, 146, 76);
    lv_obj_align(b, LV_ALIGN_BOTTOM_MID, x, -12);
    lv_obj_set_style_bg_color(b, lv_color_hex(color), 0);
    lv_obj_add_event_cb(b, clicked, LV_EVENT_CLICKED, NULL);
    lv_obj_t *txt = lv_label_create(b);
    lv_obj_set_style_text_font(txt, &lv_font_montserrat_18, 0);
    lv_label_set_text(txt, label);
    lv_obj_center(txt);
    return b;
}

static lv_obj_t *label(lv_obj_t *parent, const lv_font_t *font, int y)
{
    lv_obj_t *txt = lv_label_create(parent);
    lv_obj_set_width(txt, LV_PCT(92));
    lv_label_set_long_mode(txt, LV_LABEL_LONG_WRAP);
    lv_obj_set_style_text_align(txt, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(txt, font, 0);
    lv_obj_set_style_text_color(txt, lv_color_white(), 0);
    lv_label_set_text(txt, "");
    lv_obj_align(txt, LV_ALIGN_TOP_MID, 0, y);
    return txt;
}

void care_panel_create(lv_obj_t *screen)
{
    badge = label(screen, &lv_font_montserrat_18, 0);
    lv_obj_set_style_bg_color(badge, lv_color_hex(0x18344c), 0);
    lv_obj_set_style_bg_opa(badge, LV_OPA_COVER, 0);
    show(badge, false);
    panel = lv_obj_create(screen);
    lv_obj_set_size(panel, LV_PCT(100), LV_PCT(100));
    lv_obj_center(panel);
    lv_obj_remove_flag(panel, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_style_pad_all(panel, 0, 0);
    lv_obj_set_style_radius(panel, 0, 0);
    lv_obj_set_style_border_width(panel, 0, 0);
    lv_obj_set_style_bg_color(panel, lv_color_hex(0x18344c), 0);
    heading = label(panel, &lv_font_montserrat_20, 35);
    detail = label(panel, &lv_font_montserrat_16, 106);
    cancel_button = button("I'm okay", -76, 0x22705a);
    help_button = button("I need help", 76, 0xa43c46);

    show(panel, false);
}

void care_panel_refresh(void)
{
    if (!panel)
        return;
    struct care_status s;
    care_client_get(&s);
    care_alarm_update(&s);
    bool visible = s.state == CARE_PENDING;
    if (s.online && s.state == CARE_CANCELLED && visible_id[0] && strcmp(s.id, visible_id) == 0) {
        cancel_tick = lv_tick_get();
        cancel_notice = true;
        visible_id[0] = '\0';
    }
    if (visible || lv_tick_elaps(cancel_tick) >= 1800)
        cancel_notice = false;
    label_text(badge, !s.online ? "Alerts offline" : cancel_notice ? "Alert cancelled" : "");
    show(badge, !visible && (!s.online || cancel_notice));
    show(panel, visible);
    if (!visible)
        return;
    strcpy(visible_id, s.id);
    show(cancel_button, s.online && !s.sending);
    show(help_button, s.online && !s.sending);
    char line[96] = "";
    const char *title;
    if (!s.online) {
        title = "Alerts offline";
        snprintf(line, sizeof(line), "Reconnecting...");
    } else {
        title = s.test ? "Test: Do you need help?" : "Do you need help?";
        if (s.sending)
            snprintf(line, sizeof(line), "Sending your response...");
        else
            snprintf(line, sizeof(line), "Alerting family in %d s", s.remaining_s);
    }
    label_text(heading, title);
    label_text(detail, line);
}
