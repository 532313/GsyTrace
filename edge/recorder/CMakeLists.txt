add_library(gsy-recorder-control STATIC control_io.c)
target_compile_features(gsy-recorder-control PUBLIC c_std_11)
target_include_directories(gsy-recorder-control PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}")
target_link_libraries(gsy-recorder-control PUBLIC rv1106-sysroot "${staging}/usr/lib/libjson-c.so")

add_executable(gsy-recorder
  recorder.c
  mp4_segmenter.c
  wav_segmenter.c
  session_store.c
  control_server.c
  ../capture/video_capture.c
  ../capture/audio_capture.c
  ../capture/video_queue.c
)
target_include_directories(gsy-recorder PRIVATE "${PROJECT_SOURCE_DIR}/third_party/minimp4")
target_link_libraries(gsy-recorder PRIVATE
  gsy-camera-input
  gsy-recorder-control
  "${staging}/usr/lib/libasound.so"
  "${staging}/usr/lib/libcrypto.so"
  Threads::Threads
)

add_executable(gsy-recorder-ctl recorder_ctl.c)
target_link_libraries(gsy-recorder-ctl PRIVATE gsy-recorder-control)
if(DEFINED GSY_RELEASE_ID)
  target_compile_definitions(gsy-recorder-ctl PRIVATE GSY_RELEASE_ID="${GSY_RELEASE_ID}")
endif()
