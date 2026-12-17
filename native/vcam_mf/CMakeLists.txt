cmake_minimum_required(VERSION 3.20)
project(realx_vcam_mf CXX)

# Skeleton: the media source (adapted from Microsoft's public VCamSample) is not added yet.
# Today only the pipe reader is compiled, as a header check.
set(CMAKE_CXX_STANDARD 17)
add_library(realx_vcam_reader_check STATIC reader_check.cpp)
