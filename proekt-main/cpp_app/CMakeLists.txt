cmake_minimum_required(VERSION 3.16)
project(CerberusDesktop VERSION 5.0.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

set(APP_SOURCES
    src/main.cpp
    src/python_bridge.cpp
)

if(WIN32)
    if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/assets/cerberus.ico")
        list(APPEND APP_SOURCES assets/app_icon.rc)
    endif()
    add_executable(Cerberus WIN32 ${APP_SOURCES})
    target_compile_definitions(Cerberus PRIVATE UNICODE _UNICODE)
    target_link_libraries(Cerberus PRIVATE gdiplus comdlg32 ole32 dwmapi shell32 gdi32 user32)
    if(MSVC)
        target_compile_options(Cerberus PRIVATE /utf-8 /W4)
    else()
        target_compile_options(Cerberus PRIVATE -finput-charset=UTF-8 -Wall -Wextra)
        target_link_options(Cerberus PRIVATE -municode -static-libgcc -static-libstdc++)
    endif()
else()
    find_package(Threads REQUIRED)
    add_executable(Cerberus ${APP_SOURCES})
    target_link_libraries(Cerberus PRIVATE Threads::Threads)
    target_compile_options(Cerberus PRIVATE -Wall -Wextra)
endif()

target_include_directories(Cerberus PRIVATE src)

enable_testing()
add_executable(test_cpp_core tests/test_cpp_core.cpp)
target_include_directories(test_cpp_core PRIVATE src)
add_test(NAME CerberusCppCoreTests COMMAND test_cpp_core)
