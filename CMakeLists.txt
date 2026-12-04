cmake_minimum_required(VERSION 3.16)
project(GsyTrace LANGUAGES C)

option(GSY_BUILD_EDGE "Build the RV1106 application" ON)
include(CTest)

if(NOT DEFINED CMAKE_RUNTIME_OUTPUT_DIRECTORY)
  set(CMAKE_RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/bin")
endif()

if(GSY_BUILD_EDGE OR BUILD_TESTING)
  set(THREADS_PREFER_PTHREAD_FLAG ON)
  find_package(Threads REQUIRED)
endif()

if(GSY_BUILD_EDGE)
  add_subdirectory(edge)
endif()
if(BUILD_TESTING)
  add_subdirectory(tests/edge)
endif()
