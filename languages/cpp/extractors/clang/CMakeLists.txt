cmake_minimum_required(VERSION 3.20)
project(relic_cpp_extractor CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# Use `HINTS` to suggest the LLVM 22 installation. The version is not
# a requirement of `find_package`. To select a different installation,
# set `LLVM_DIR` and `Clang_DIR` to its package directories.
# Check the version that CMake reports. Another LLVM version can have
# an incompatible API and cause the build to fail.
find_package(LLVM REQUIRED CONFIG HINTS /usr/lib/llvm-22/cmake)
find_package(Clang REQUIRED CONFIG HINTS /usr/lib/llvm-22/lib/cmake/clang)
message(STATUS "relic: using LLVM ${LLVM_PACKAGE_VERSION} (${LLVM_DIR})")

add_executable(relic-cpp-extractor src/main.cpp)

target_include_directories(relic-cpp-extractor SYSTEM PRIVATE
  ${LLVM_INCLUDE_DIRS} ${CLANG_INCLUDE_DIRS})

target_compile_options(relic-cpp-extractor PRIVATE -fno-rtti)
target_link_libraries(relic-cpp-extractor PRIVATE clang-cpp LLVM ${CMAKE_DL_LIBS})

# Run these commands in `languages/cpp/extractors/clang` to check for memory errors.
# Replace `<file>` with the source path and `<flags>` with the compiler options.
#   `cmake -S . -B build-asan -DCMAKE_BUILD_TYPE=Debug -DRELIC_ASAN=ON`
#   `cmake --build build-asan -j`
#   `ASAN_OPTIONS=abort_on_error=1 ./build-asan/relic-cpp-extractor <file> -- <flags>`
# AddressSanitizer reports a memory error before it stops the extractor.
# A successful run writes the fact files in `facts/`. A run without a
# report covers only the code that the input exercised.
option(RELIC_ASAN "Build with AddressSanitizer" OFF)
if(RELIC_ASAN)
  message(STATUS "relic: AddressSanitizer enabled")
  target_compile_options(relic-cpp-extractor PRIVATE
    -fsanitize=address -fno-omit-frame-pointer -g)
  target_link_options(relic-cpp-extractor PRIVATE -fsanitize=address)
endif()
