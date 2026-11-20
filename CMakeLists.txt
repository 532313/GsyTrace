cmake_minimum_required(VERSION 3.16)
project(GsyTrace LANGUAGES C)
add_executable(hello-rv main.c)

#video.c
set(GSY_SDK_ROOT "/home/guan/luckfox-pico" CACHE PATH "Luckfox SDK")
set(MEDIA "${GSY_SDK_ROOT}/output/out/media_out")

add_executable(m1-video m1/video.c)

target_compile_definitions(m1-video PRIVATE ISP_HW_V30 RKPLATFORM UAPI2)
target_include_directories(m1-video PRIVATE "${MEDIA}/include")

foreach(dir rkaiq rkaiq/uAPI2 rkaiq/common rkaiq/xcore
            rkaiq/iq_parser rkaiq/iq_parser_v2 rkaiq/algos)
  target_include_directories(m1-video PRIVATE "${MEDIA}/include/${dir}")
endforeach()

target_link_directories(m1-video PRIVATE "${MEDIA}/lib")
target_link_options(m1-video PRIVATE "-Wl,-rpath-link,${MEDIA}/lib")
target_link_libraries(m1-video PRIVATE rockit rockchip_mpp rkaiq)
set_target_properties(m1-video PROPERTIES SKIP_BUILD_RPATH TRUE)

#audio.c
set(STAGING "${GSY_SDK_ROOT}/sysdrv/source/buildroot/buildroot-2023.02.6/output/staging")

add_executable(m1-audio m1/audio.c)
target_include_directories(m1-audio PRIVATE "${STAGING}/usr/include")
target_link_options(m1-audio PRIVATE "-Wl,-rpath-link,${STAGING}/usr/lib")
target_link_libraries(m1-audio PRIVATE "${STAGING}/usr/lib/libasound.so")
set_target_properties(m1-audio PROPERTIES SKIP_BUILD_RPATH TRUE)