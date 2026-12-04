set(gsy_data_home "$ENV{XDG_DATA_HOME}")
if(NOT gsy_data_home)
  set(gsy_data_home "$ENV{HOME}/.local/share")
endif()
set(GSY_LVGL_ROOT "${gsy_data_home}/gsytrace/lvgl" CACHE PATH "LVGL source checkout")
set(expected_lvgl_commit "933b2352bfec08b231e289546286aa0ef63d5ef8")
if(NOT EXISTS "${GSY_LVGL_ROOT}/CMakeLists.txt")
  message(FATAL_ERROR "LVGL source checkout not found at ${GSY_LVGL_ROOT}")
endif()

find_package(Git REQUIRED)
execute_process(
  COMMAND "${GIT_EXECUTABLE}" -C "${GSY_LVGL_ROOT}" rev-parse HEAD
  RESULT_VARIABLE lvgl_git_result
  OUTPUT_VARIABLE lvgl_commit
  OUTPUT_STRIP_TRAILING_WHITESPACE
)
if(NOT lvgl_git_result STREQUAL "0" OR NOT lvgl_commit STREQUAL expected_lvgl_commit)
  message(FATAL_ERROR
    "Expected LVGL commit ${expected_lvgl_commit} at ${GSY_LVGL_ROOT}. Found '${lvgl_commit}'."
  )
endif()

function(gsy_add_ui_lvgl)
  set(LV_CONF_PATH "${CMAKE_CURRENT_SOURCE_DIR}/lv_conf.h")
  set(LV_CONF_BUILD_DISABLE_EXAMPLES ON)
  set(LV_CONF_BUILD_DISABLE_DEMOS ON)
  set(LV_CONF_BUILD_DISABLE_THORVG_INTERNAL ON)
  # The pinned LVGL checkout uses these options from the current scope.
  set(CMAKE_POLICY_DEFAULT_CMP0077 NEW)
  set(BUILD_SHARED_LIBS OFF)
  add_subdirectory("${GSY_LVGL_ROOT}" "${CMAKE_CURRENT_BINARY_DIR}/lvgl" EXCLUDE_FROM_ALL)
endfunction()
gsy_add_ui_lvgl()

add_library(gsy-screen-platform STATIC platform.c)
target_compile_features(gsy-screen-platform PUBLIC c_std_11)
target_include_directories(gsy-screen-platform PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}")
target_link_libraries(gsy-screen-platform PUBLIC lvgl m)

add_executable(gsy-panel
  main.c
  ui_font.c
  care_font.c
  care_panel.c
  care_client.c
  preview_receiver.c
  recorder_client.c
)
target_include_directories(gsy-panel PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/../care")
target_link_libraries(gsy-panel PRIVATE
  gsy-screen-platform
  gsy-recorder-control
  Threads::Threads
  "${staging}/usr/lib/libcurl.so"
)
