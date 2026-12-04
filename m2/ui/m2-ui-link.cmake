# 控制客户端写完后，在 include(m2/ui/m2-ui.cmake) 下方加入
# include(m2/ui/m2-ui-link.cmake)。
if(TARGET m2-ui)
  target_sources(m2-ui PRIVATE
    "${CMAKE_CURRENT_LIST_DIR}/ui_font.c"
    "${CMAKE_CURRENT_LIST_DIR}/care_font.c"
    "${CMAKE_CURRENT_LIST_DIR}/care_panel.c"
    "${CMAKE_CURRENT_LIST_DIR}/care_client.c"
    "${CMAKE_CURRENT_LIST_DIR}/preview_receiver.c"
    "${CMAKE_CURRENT_LIST_DIR}/recorder_client.c"
    "${CMAKE_CURRENT_LIST_DIR}/../control_io.c"
  )
  target_include_directories(m2-ui PRIVATE
    "${CMAKE_CURRENT_LIST_DIR}/.."
    "${STAGING}/usr/include"
  )
  target_link_options(m2-ui PRIVATE "-Wl,-rpath-link,${STAGING}/usr/lib")
  target_link_libraries(m2-ui PRIVATE
    Threads::Threads
    "${STAGING}/usr/lib/libjson-c.so"
    "${STAGING}/usr/lib/libcurl.so"
  )
endif()
