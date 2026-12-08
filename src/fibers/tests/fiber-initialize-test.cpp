#include <silk/fibers/fiber.h>
#include <silk/util/crash-dumper.h>
#include <silk/util/init.h>

#include <gtest/gtest.h>

#include <cerrno>
#include <cstdint>

#include <unistd.h>

#include <sys/eventfd.h>
#include <sys/resource.h>

namespace silk
{

/** Above IORING_MAX_ENTRIES, so the kernel refuses the ring of every CPU with EINVAL. */
static constexpr uint32_t OVERSIZED_QUEUE_SIZE = 65536;

/** Above the file descriptors that a test process has open, so the test can take all free descriptors below it. */
static constexpr uint32_t LOWERED_FILE_LIMIT = 256;

TEST(InitializeTest, returnsEventFdError)
{
    rlimit fileLimit;
    int r = ::getrlimit(RLIMIT_NOFILE, &fileLimit);
    ASSERT_EQ(r, 0);

    rlimit loweredFileLimit = fileLimit;
    loweredFileLimit.rlim_cur = LOWERED_FILE_LIMIT;
    r = ::setrlimit(RLIMIT_NOFILE, &loweredFileLimit);
    ASSERT_EQ(r, 0);

    // Take all free file descriptors, so the eventfd of every CPU fails with EMFILE. The CPU count,
    // which needs a descriptor to read, is already read by silk::initialize in main.
    int fds[LOWERED_FILE_LIMIT];
    uint32_t fdCount = 0;
    int eventFdError;
    for (;;)
    {
        int fd = ::eventfd(0, EFD_CLOEXEC);
        if (fd < 0)
        {
            eventFdError = errno;
            break;
        }

        fds[fdCount++] = fd;
    }

    int initializeError = FiberScheduler::initialize();

    for (uint32_t i = 0; i < fdCount; ++i)
    {
        ::close(fds[i]);
    }

    r = ::setrlimit(RLIMIT_NOFILE, &fileLimit);
    ASSERT_EQ(r, 0);
    ASSERT_EQ(eventFdError, EMFILE);
    ASSERT_EQ(initializeError, EMFILE);
}

// A process can initialize the scheduler successfully once, so only this test initializes it successfully.
TEST(InitializeTest, retriesAfterRingError)
{
    FiberScheduler::Options options;
    options.ioUringQueueSize = OVERSIZED_QUEUE_SIZE;

    int r = FiberScheduler::initialize(&options);
    ASSERT_EQ(r, EINVAL);

    // The retry uses the default options, not the options of the failed call.
    r = FiberScheduler::initialize();
    ASSERT_EQ(r, 0);

    FiberScheduler::destroy();
}

} // namespace silk

int main(int argc, char ** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    if (::testing::GTEST_FLAG(list_tests))
    {
        return RUN_ALL_TESTS();
    }

    silk::installCrashDumper();
    silk::initialize();

    int r = RUN_ALL_TESTS();

    silk::destroy();
    return r;
}
