cmake_minimum_required(VERSION 3.20)
project(realx_vcam_mf CXX)
set(CMAKE_CXX_STANDARD 17)

# The camera source, loaded by the Windows Frame Server (registered once with regsvr32, as administrator).
add_library(realx_vcam_mf SHARED source.cpp source.def)
target_link_libraries(realx_vcam_mf PRIVATE mfplat mf mfuuid ole32 uuid advapi32 strmiids propsys)

# Switches the camera on for the current user while it runs.
add_executable(realx_vcam_register register.cpp)
target_link_libraries(realx_vcam_register PRIVATE mfplat mf mfsensorgroup ole32 advapi32)

# Header check kept from the first skeleton.
add_library(realx_vcam_reader_check STATIC reader_check.cpp)
