# 在项目根 CMakeLists.txt 的末尾加入 include(m2/ui/m2-ui.cmake)。
option(GSY_BUILD_M2_UI "Build the RV1106 LVGL recording UI" OFF)
if(NOT GSY_BUILD_M2_UI)
  return()
endif()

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

# LVGL 在 CMake 中声明了 C、CXX 和 ASM 三种语言。
enable_language(CXX ASM)

function(gsy_add_ui_lvgl)
  set(LV_CONF_PATH "${CMAKE_CURRENT_LIST_DIR}/lv_conf.h")
  set(LV_CONF_BUILD_DISABLE_EXAMPLES ON)
  set(LV_CONF_BUILD_DISABLE_DEMOS ON)
  set(LV_CONF_BUILD_DISABLE_THORVG_INTERNAL ON)
  # 固定 LVGL 的旧版 CMake 项目采用当前作用域中的静态库选项。
  set(CMAKE_POLICY_DEFAULT_CMP0077 NEW)
  set(BUILD_SHARED_LIBS OFF)
  add_subdirectory("${GSY_LVGL_ROOT}" "${CMAKE_CURRENT_BINARY_DIR}/lvgl" EXCLUDE_FROM_ALL)
endfunction()
gsy_add_ui_lvgl()

add_executable(m2-ui
  "${CMAKE_CURRENT_LIST_DIR}/main.c"
  "${CMAKE_CURRENT_LIST_DIR}/platform.c"
)
target_compile_features(m2-ui PRIVATE c_std_11)
target_link_libraries(m2-ui PRIVATE lvgl m)
set_target_properties(m2-ui PROPERTIES SKIP_BUILD_RPATH TRUE)
