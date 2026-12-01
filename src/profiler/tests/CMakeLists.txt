add_executable(profiler-test symbolizer-test.cpp)
target_link_libraries(profiler-test PRIVATE symbolizer GTest::gtest_main)

# A PIE whose text lies far above its file offset has the address layout of lld's aarch64 binaries.
add_executable(symbolizer-test-target symbolizer-test-target.cpp)
target_compile_options(symbolizer-test-target PRIVATE -fPIE)
target_link_options(symbolizer-test-target PRIVATE -pie -Wl,--section-start=.text=0x100000)
add_dependencies(profiler-test symbolizer-test-target)
target_compile_definitions(profiler-test PRIVATE SYMBOLIZER_TEST_TARGET="$<TARGET_FILE:symbolizer-test-target>")

gtest_discover_tests(profiler-test)
