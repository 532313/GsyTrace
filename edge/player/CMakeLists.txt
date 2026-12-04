add_executable(gsy-player player.c)
target_compile_options(gsy-player PRIVATE -Wall -Wextra)
target_link_libraries(gsy-player PRIVATE
  gsy-screen-platform
  rv1106-sysroot
  "${staging}/usr/lib/libasound.so"
)
