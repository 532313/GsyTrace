if(NOT EXISTS "${staging}/usr/include/boost/asio.hpp" OR
   NOT EXISTS "${staging}/usr/include/websocketpp/client.hpp")
  message(FATAL_ERROR "Build Boost.Asio and WebSocket++ in the Luckfox SDK staging sysroot: ${staging}")
endif()

add_library(gsy-sync-platform INTERFACE)
target_compile_features(gsy-sync-platform INTERFACE cxx_std_17)
target_link_options(gsy-sync-platform INTERFACE -static-libstdc++ -static-libgcc)
target_link_libraries(gsy-sync-platform INTERFACE rv1106-sysroot "${staging}/usr/lib/libjson-c.so")

add_library(gsy-edge-peer STATIC edge_peer.cpp)
target_compile_definitions(gsy-edge-peer PRIVATE _WEBSOCKETPP_CPP11_STL_)
target_link_libraries(gsy-edge-peer PUBLIC gsy-sync-platform Threads::Threads)

add_library(gsy-session-catalog STATIC catalog.cpp)
target_link_libraries(gsy-session-catalog PUBLIC gsy-sync-platform)

add_executable(gsy-sync edge_sync.cpp)
target_link_libraries(gsy-sync PRIVATE gsy-edge-peer gsy-session-catalog)

add_executable(gsy-catalog catalog_main.cpp)
target_link_libraries(gsy-catalog PRIVATE gsy-session-catalog)

add_executable(gsy-originals original_sender.cpp)
target_compile_definitions(gsy-originals PRIVATE _WEBSOCKETPP_CPP11_STL_ _FILE_OFFSET_BITS=64)
target_link_libraries(gsy-originals PRIVATE gsy-session-catalog Threads::Threads)
