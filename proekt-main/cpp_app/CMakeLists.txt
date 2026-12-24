cmake_minimum_required(VERSION 3.16)
project(FaceAccessDesktop VERSION 4.0.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

set(APP_SOURCES
    src/main.cpp
    src/python_bridge.cpp
)

if(WIN32)
    if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/assets/faceaccess.ico")
        list(APPEND APP_SOURCES assets/app_icon.rc)
    endif()
    add_executable(FaceAccess WIN32 ${APP_SOURCES})
    target_compile_definitions(FaceAccess PRIVATE UNICODE _UNICODE)
    target_link_libraries(FaceAccess PRIVATE gdiplus comdlg32 ole32 dwmapi shell32 gdi32 user32)
    if(MSVC)
        target_compile_options(FaceAccess PRIVATE /utf-8 /W4)
    else()
        target_compile_options(FaceAccess PRIVATE -finput-charset=UTF-8 -Wall -Wextra)
        target_link_options(FaceAccess PRIVATE -municode -static-libgcc -static-libstdc++)
    endif()
else()
    find_package(Threads REQUIRED)
    add_executable(FaceAccess ${APP_SOURCES})
    target_link_libraries(FaceAccess PRIVATE Threads::Threads)
    target_compile_options(FaceAccess PRIVATE -Wall -Wextra)
endif()

target_include_directories(FaceAccess PRIVATE src)

enable_testing()
add_executable(test_cpp_core tests/test_cpp_core.cpp)
target_include_directories(test_cpp_core PRIVATE src)
add_test(NAME FaceAccessCppCoreTests COMMAND test_cpp_core)
