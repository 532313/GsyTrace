option(GSY_BUILD_M3 "Build the RV1106 M3 client" OFF)
if(NOT GSY_BUILD_M3)
  return()
endif()

enable_language(CXX)
set(GSY_ASIO_INCLUDE "/home/guan/EchoTrace/build/deps/asio/asio/include"
    CACHE PATH "Standalone Asio 1.28.0 include directory")
if(NOT EXISTS "${GSY_ASIO_INCLUDE}/asio.hpp")
  message(FATAL_ERROR "Standalone Asio unavailable: ${GSY_ASIO_INCLUDE}")
endif()

add_library(m3-edge-peer STATIC "${CMAKE_CURRENT_LIST_DIR}/edge_peer.cpp")
target_compile_features(m3-edge-peer PUBLIC cxx_std_17)
target_compile_definitions(m3-edge-peer PRIVATE ASIO_STANDALONE _WEBSOCKETPP_CPP11_STL_)
target_include_directories(m3-edge-peer PUBLIC "${STAGING}/usr/include"
                           PRIVATE "${GSY_ASIO_INCLUDE}")
target_link_options(m3-edge-peer INTERFACE "-Wl,-rpath-link,${STAGING}/usr/lib"
                    -static-libstdc++ -static-libgcc)
target_link_libraries(m3-edge-peer PUBLIC Threads::Threads "${STAGING}/usr/lib/libjson-c.so")

add_executable(m3-hello "${CMAKE_CURRENT_LIST_DIR}/edge_hello.cpp")
target_link_libraries(m3-hello PRIVATE m3-edge-peer)

add_executable(m3-sync "${CMAKE_CURRENT_LIST_DIR}/edge_sync.cpp"
                      "${CMAKE_CURRENT_LIST_DIR}/catalog.cpp")
target_link_libraries(m3-sync PRIVATE m3-edge-peer)
set_target_properties(m3-hello m3-sync PROPERTIES SKIP_BUILD_RPATH TRUE)
add_executable(m3-catalog
  "${CMAKE_CURRENT_LIST_DIR}/catalog.cpp"
  "${CMAKE_CURRENT_LIST_DIR}/catalog_main.cpp"
)
target_compile_features(m3-catalog PRIVATE cxx_std_17)
target_include_directories(m3-catalog PRIVATE "${STAGING}/usr/include")
target_link_options(m3-catalog PRIVATE "-Wl,-rpath-link,${STAGING}/usr/lib"
                    -static-libstdc++ -static-libgcc)
target_link_libraries(m3-catalog PRIVATE "${STAGING}/usr/lib/libjson-c.so")
set_target_properties(m3-catalog PROPERTIES SKIP_BUILD_RPATH TRUE)

add_executable(m3-originals "${CMAKE_CURRENT_LIST_DIR}/original_sender.cpp"
                           "${CMAKE_CURRENT_LIST_DIR}/catalog.cpp")
target_compile_features(m3-originals PRIVATE cxx_std_17)
target_compile_definitions(m3-originals PRIVATE ASIO_STANDALONE _WEBSOCKETPP_CPP11_STL_)
target_compile_definitions(m3-originals PRIVATE _FILE_OFFSET_BITS=64)
target_include_directories(m3-originals PRIVATE "${GSY_ASIO_INCLUDE}" "${STAGING}/usr/include")
target_link_options(m3-originals PRIVATE "-Wl,-rpath-link,${STAGING}/usr/lib"
                    -static-libstdc++ -static-libgcc)
target_link_libraries(m3-originals PRIVATE Threads::Threads "${STAGING}/usr/lib/libjson-c.so")
set_target_properties(m3-originals PROPERTIES SKIP_BUILD_RPATH TRUE)
