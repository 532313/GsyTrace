#ifndef GSYTRACE_M2_UI_PLATFORM_H
#define GSYTRACE_M2_UI_PLATFORM_H

#define UI_BOARD_FB "/dev/fb0"
#define UI_BOARD_TOUCH "/dev/input/event0"

int ui_platform_init(const char *fb_path, const char *touch_path);
void ui_platform_run(void);
void ui_platform_close(void);

#endif
