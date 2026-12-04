add_library(gsy-camera-input STATIC video_input.c)
target_compile_features(gsy-camera-input PUBLIC c_std_11)
target_include_directories(gsy-camera-input PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}")
target_link_libraries(gsy-camera-input PUBLIC rv1106-media)
