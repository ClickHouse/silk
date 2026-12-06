file(GLOB SIMULATOR_SOURCES CONFIGURE_DEPENDS *.cpp)

add_executable(fibers-simulator ${SIMULATOR_SOURCES})
target_link_libraries(fibers-simulator PRIVATE silk-perf cxxopts::cxxopts)

# The trace readout (./bb trace stats and index) checked end to end on a short traced run.
find_package(Python3 COMPONENTS Interpreter)
if(Python3_Interpreter_FOUND AND BUILD_TESTING AND SILK_TRACE)
    add_test(
        NAME trace-readout-py
        COMMAND ${Python3_EXECUTABLE} ${CMAKE_SOURCE_DIR}/ci/commands/trace_readout_test.py
                $<TARGET_FILE:fibers-simulator> ${CMAKE_CURRENT_SOURCE_DIR}/configs/chain.cfg ${CMAKE_BINARY_DIR}/tmp
        WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}
    )
    set_tests_properties(trace-readout-py PROPERTIES TIMEOUT 120 RESOURCE_LOCK iouring)
endif()
