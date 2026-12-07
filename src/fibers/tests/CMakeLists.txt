file(GLOB_RECURSE TEST_SOURCES CONFIGURE_DEPENDS *.cpp)

# fiber-cpuset-test and fiber-steal-test are their own executables: each needs a main
# that restricts the scheduler to a CPU subset before running, so they cannot share
# fibers-test's global init. fiber-destroy-test initializes and destroys the scheduler
# once per child process it spawns, so it has no global init at all. fiber-switch-hook-test
# needs a main that installs the fiber switch hooks. fiber-latency-width-test needs a main that selects the
# latency width policy. crash-dumper-test spawns itself as a child
# that hangs or crashes on purpose, so the crash never takes a test binary down.
list(REMOVE_ITEM TEST_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/fiber-cpuset-test.cpp)
list(REMOVE_ITEM TEST_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/fiber-steal-test.cpp)
list(REMOVE_ITEM TEST_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/fiber-destroy-test.cpp)
list(REMOVE_ITEM TEST_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/fiber-switch-hook-test.cpp)
list(REMOVE_ITEM TEST_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/crash-dumper-test.cpp)
list(REMOVE_ITEM TEST_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/fiber-latency-width-test.cpp)

add_executable(fibers-test ${TEST_SOURCES})
target_link_libraries(fibers-test PRIVATE silk-fibers GTest::gtest)

# Each fiber test initializes one io_uring instance per CPU, quickly exhausting
# the per-process memlock limit when many tests run concurrently. Serializing
# them avoids the limit without affecting the (io_uring-free) util tests.
# On a test timeout ctest sends SIGQUIT (caught by the crash-dumper installed in main) and waits the grace
# period for the gdb dump, instead of the default uncatchable SIGKILL.
gtest_discover_tests(fibers-test
    PROPERTIES RESOURCE_LOCK iouring TIMEOUT_SIGNAL_NAME SIGQUIT TIMEOUT_SIGNAL_GRACE_PERIOD 60)

add_executable(fibers-cpuset-test fiber-cpuset-test.cpp)
target_link_libraries(fibers-cpuset-test PRIVATE silk-fibers GTest::gtest)
gtest_discover_tests(fibers-cpuset-test
    PROPERTIES RESOURCE_LOCK iouring TIMEOUT_SIGNAL_NAME SIGQUIT TIMEOUT_SIGNAL_GRACE_PERIOD 60)

add_executable(fibers-switch-hook-test fiber-switch-hook-test.cpp)
target_link_libraries(fibers-switch-hook-test PRIVATE silk-fibers GTest::gtest)
gtest_discover_tests(fibers-switch-hook-test
    PROPERTIES RESOURCE_LOCK iouring TIMEOUT_SIGNAL_NAME SIGQUIT TIMEOUT_SIGNAL_GRACE_PERIOD 60)

# fiber-steal-test asserts on compute-fiber placement and discovery latency, so it
# runs alone: concurrent test binaries on the same CPUs would distort the trials.
add_executable(fibers-steal-test fiber-steal-test.cpp)
target_link_libraries(fibers-steal-test PRIVATE silk-fibers GTest::gtest)
gtest_discover_tests(fibers-steal-test
    PROPERTIES RUN_SERIAL TRUE RESOURCE_LOCK iouring TIMEOUT_SIGNAL_NAME SIGQUIT TIMEOUT_SIGNAL_GRACE_PERIOD 60)

# The steal invariants must hold under the latency width policy too.
add_executable(fibers-steal-latency-test fiber-steal-test.cpp)
target_compile_definitions(fibers-steal-latency-test PRIVATE SILK_STEAL_TEST_LATENCY_POLICY)
target_link_libraries(fibers-steal-latency-test PRIVATE silk-fibers GTest::gtest)
gtest_discover_tests(fibers-steal-latency-test
    TEST_PREFIX "Latency."
    PROPERTIES RUN_SERIAL TRUE RESOURCE_LOCK iouring TIMEOUT_SIGNAL_NAME SIGQUIT TIMEOUT_SIGNAL_GRACE_PERIOD 60)

# fiber-latency-width-test counts width changes against a decayed prefix, so it runs alone.
add_executable(fibers-latency-width-test fiber-latency-width-test.cpp)
target_link_libraries(fibers-latency-width-test PRIVATE silk-fibers GTest::gtest)
gtest_discover_tests(fibers-latency-width-test
    PROPERTIES RUN_SERIAL TRUE RESOURCE_LOCK iouring TIMEOUT_SIGNAL_NAME SIGQUIT TIMEOUT_SIGNAL_GRACE_PERIOD 60)

# fiber-destroy-test packs several short-lived children onto two CPUs to provoke preemption,
# so it runs alone: a concurrent test would both dilute that load and be distorted by it.
add_executable(fibers-destroy-test fiber-destroy-test.cpp)
target_link_libraries(fibers-destroy-test PRIVATE silk-fibers GTest::gtest)
gtest_discover_tests(fibers-destroy-test
    PROPERTIES RUN_SERIAL TRUE RESOURCE_LOCK iouring TIMEOUT_SIGNAL_NAME SIGQUIT TIMEOUT_SIGNAL_GRACE_PERIOD 60)

add_executable(fibers-crash-dumper-test crash-dumper-test.cpp)
target_link_libraries(fibers-crash-dumper-test PRIVATE silk-fibers GTest::gtest)
gtest_discover_tests(fibers-crash-dumper-test
    PROPERTIES RESOURCE_LOCK iouring TIMEOUT_SIGNAL_NAME SIGQUIT TIMEOUT_SIGNAL_GRACE_PERIOD 60)
