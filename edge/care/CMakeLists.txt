add_executable(care-stream
  care_stream.c
  care_stream_camera.c
  care_preview.c
  care_history.c
  care_audio.c
  care_avi.c
  care_record.c
)
target_link_libraries(care-stream PRIVATE
  gsy-camera-input
  "${staging}/usr/lib/libasound.so"
  "${staging}/usr/lib/libcurl.so"
  "${staging}/usr/lib/libjson-c.so"
  Threads::Threads
)
