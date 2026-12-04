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

#recorder.c
set(THREADS_PREFER_PTHREAD_FLAG ON)
find_package(Threads REQUIRED)

add_executable(m2-recorder
  m2/recorder.c
  m2/video_capture.c
  m2/video_input.c
  m2/audio_capture.c
  m2/video_queue.c
  m2/mp4_segmenter.c
  m2/wav_segmenter.c
  m2/session_store.c
  m2/control_server.c
  m2/control_io.c
)

target_compile_features(m2-recorder PRIVATE c_std_11)
target_compile_definitions(m2-recorder PRIVATE ISP_HW_V30 RKPLATFORM UAPI2)

target_include_directories(m2-recorder PRIVATE
  "${MEDIA}/include"
  "${STAGING}/usr/include"
  "${CMAKE_CURRENT_SOURCE_DIR}/third_party/minimp4"
)

foreach(dir rkaiq rkaiq/uAPI2 rkaiq/common rkaiq/xcore
            rkaiq/iq_parser rkaiq/iq_parser_v2 rkaiq/algos)
  target_include_directories(m2-recorder PRIVATE "${MEDIA}/include/${dir}")
endforeach()

target_link_directories(m2-recorder PRIVATE "${MEDIA}/lib")
target_link_options(m2-recorder PRIVATE
  "-Wl,-rpath-link,${MEDIA}/lib"
  "-Wl,-rpath-link,${STAGING}/usr/lib"
)

target_link_libraries(m2-recorder PRIVATE
  rockit
  rockchip_mpp
  rkaiq
  "${STAGING}/usr/lib/libasound.so"
  "${STAGING}/usr/lib/libcrypto.so"
  "${STAGING}/usr/lib/libjson-c.so"
  Threads::Threads
)

set_target_properties(m2-recorder PROPERTIES SKIP_BUILD_RPATH TRUE)

add_executable(care-stream
  m2/care_stream.c
  m2/care_stream_camera.c
  m2/care_preview.c
  m2/care_history.c
  m2/care_avi.c
  m2/care_record.c
  m2/video_input.c
)
target_compile_features(care-stream PRIVATE c_std_11)
target_compile_definitions(care-stream PRIVATE ISP_HW_V30 RKPLATFORM UAPI2)
target_include_directories(care-stream PRIVATE "$<TARGET_PROPERTY:m2-recorder,INCLUDE_DIRECTORIES>")
target_link_directories(care-stream PRIVATE "${MEDIA}/lib")
target_link_options(care-stream PRIVATE "-Wl,-rpath-link,${MEDIA}/lib" "-Wl,-rpath-link,${STAGING}/usr/lib")
target_link_libraries(care-stream PRIVATE rockit rockchip_mpp rkaiq
  "${STAGING}/usr/lib/libcurl.so"
  "${STAGING}/usr/lib/libjson-c.so"
  Threads::Threads
)
set_target_properties(care-stream PROPERTIES SKIP_BUILD_RPATH TRUE)

add_executable(m2-ctl m2/m2_ctl.c m2/control_io.c)
if(DEFINED GSY_RELEASE_ID)
  target_compile_definitions(m2-ctl PRIVATE GSY_RELEASE_ID="${GSY_RELEASE_ID}")
endif()
target_compile_features(m2-ctl PRIVATE c_std_11)
target_include_directories(m2-ctl PRIVATE "${STAGING}/usr/include")
target_link_options(m2-ctl PRIVATE "-Wl,-rpath-link,${STAGING}/usr/lib")
target_link_libraries(m2-ctl PRIVATE "${STAGING}/usr/lib/libjson-c.so")
set_target_properties(m2-ctl PROPERTIES SKIP_BUILD_RPATH TRUE)

add_executable(m2-video-queue-test
  m2/video_queue.c
  m2/video_queue_test.c
)

target_compile_features(m2-video-queue-test PRIVATE c_std_11)
target_link_libraries(m2-video-queue-test PRIVATE Threads::Threads)

include(m2/ui/m2-ui.cmake)
include(m2/ui/m2-ui-link.cmake)
include(m3/m3.cmake)
