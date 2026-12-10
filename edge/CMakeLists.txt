option(GSY_BUILD_UI "Build the RV1106 LVGL care panel" ON)
set(GSY_SDK_ROOT "/home/guan/luckfox-pico" CACHE PATH "Luckfox SDK")
set(media "${GSY_SDK_ROOT}/output/out/media_out")
set(staging "${GSY_SDK_ROOT}/sysdrv/source/buildroot/buildroot-2023.02.6/output/staging")

add_library(rv1106-sysroot INTERFACE)
target_include_directories(rv1106-sysroot INTERFACE "${staging}/usr/include")
target_link_options(rv1106-sysroot INTERFACE "-Wl,-rpath-link,${staging}/usr/lib")

add_library(rv1106-media INTERFACE)
target_compile_definitions(rv1106-media INTERFACE ISP_HW_V30 RKPLATFORM UAPI2)
target_include_directories(rv1106-media INTERFACE "${media}/include")
foreach(dir rkaiq rkaiq/uAPI2 rkaiq/common rkaiq/xcore
            rkaiq/iq_parser rkaiq/iq_parser_v2 rkaiq/algos)
  target_include_directories(rv1106-media INTERFACE "${media}/include/${dir}")
endforeach()
target_link_directories(rv1106-media INTERFACE "${media}/lib")
target_link_options(rv1106-media INTERFACE "-Wl,-rpath-link,${media}/lib")
target_link_libraries(rv1106-media INTERFACE rockit rockchip_mpp rkaiq rv1106-sysroot)

# Firmware resolves its libraries on the board, outside the cross-build sysroot.
set(CMAKE_SKIP_BUILD_RPATH TRUE)
add_subdirectory(capture)
add_subdirectory(care)

if(GSY_BUILD_UI)
  enable_language(CXX ASM)
  add_subdirectory(ui)
endif()
