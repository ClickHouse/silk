#include <silk/fibers/fiber.h>
#include <silk/util/crash-dumper.h>
#include <silk/util/init.h>

#include <gtest/gtest.h>

int main(int argc, char ** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    if (::testing::GTEST_FLAG(list_tests))
    {
        return RUN_ALL_TESTS();
    }

    silk::installCrashDumper();

    silk::initialize();
    // Every trace group on: each scheduler test also runs every probe.
    silk::FiberScheduler::Options options{.enableProfiler = true, .traceGroups = UINT64_MAX};
    int r = silk::FiberScheduler::initialize(&options);
    SILK_ASSERT(!r, "could not initialize the fiber scheduler: r=%d", r);

    r = RUN_ALL_TESTS();

    silk::FiberScheduler::destroy();
    silk::destroy();
    return r;
}
