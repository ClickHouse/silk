#include <silk/fibers/fiber.h>
#include <silk/fibers/future.h>
#include <silk/util/assert.h>
#include <silk/util/crash-dumper.h>
#include <silk/util/init.h>
#include <silk/util/perf.h>
#include <silk/util/sanitizers.h>
#include <silk/util/tsc.h>

#include <gtest/gtest.h>

#include <cstdio>
#include <cstring>
#include <memory>

#include <sched.h>
#include <unistd.h>

namespace silk
{

/**
 * The scheduler runs the latency width policy. A serial chain of dependent wakes
 * dispatches every fiber right after its waker, so it keeps a narrow prefix, and a
 * burst of queued fibers waits past the latency target, so it widens the prefix.
 */
class LatencyWidthTest : public ::testing::Test
{
protected:
    /** Spawn-and-wait rounds of the serial chain. */
    static constexpr uint32_t CHAIN_ROUND_COUNT = 200'000;

    /** Fibers of the burst, all queued at once on one processor. */
    static constexpr uint32_t BURST_FIBER_COUNT = 2'000;

    /** Target uncontended duration of one burst fiber. */
    static constexpr uint64_t BURST_FIBER_NS = 20'000;

    /** Upper bound on waiting for the prefix to decay to one processor. */
    static constexpr uint64_t DECAY_TIMEOUT_US = 20'000'000;

    /** Poll period while waiting for the decay. */
    static constexpr uint64_t DECAY_POLL_US = 10'000;

    /** Input block for one burst fiber. */
    struct ComputeContext
    {
        /** Compute-loop iterations of one burst fiber. */
        uint64_t iterations;
    };

    /** In/out block for one burst: the fibers' work and the measured wall time. */
    struct BurstContext
    {
        /** The work of every burst fiber. */
        ComputeContext compute;

        /** Wall time of the whole burst in TSC cycles. */
        uint64_t durationCycles;
    };

    /** Fiber entry: return at once - one link of the serial chain. */
    static int runEmptyFiber(void ** context) noexcept;

    /** Fiber entry: spawn one fiber and wait for it, CHAIN_ROUND_COUNT times. */
    static int runChainFiber(void ** context) noexcept;

    /** Fiber entry: run the compute loop of one burst fiber. */
    static int runComputeFiber(ComputeContext ** context) noexcept;

    /** Fiber entry: queue BURST_FIBER_COUNT compute fibers at once and wait for all. */
    static int runBurstFiber(BurstContext ** context) noexcept;

    /** Burn CPU for a fixed amount of work the optimizer cannot elide. */
    static void runComputeLoop(uint64_t iterations) noexcept;

    /** Return the compute-loop iteration count whose uncontended duration is about BURST_FIBER_NS. */
    static uint64_t calibrateIterations() noexcept;

    /** Return the aggregate value of the named scheduler counter across all CPUs. */
    static uint64_t readSimpleCounter(const char * name) noexcept;

    /** Wait until the prefix has decayed to one processor; false on timeout. */
    static bool waitForDecay() noexcept;
};

int LatencyWidthTest::runEmptyFiber(void ** context) noexcept
{
    SILK_UNUSED(context);
    return 0;
}

int LatencyWidthTest::runChainFiber(void ** context) noexcept
{
    SILK_UNUSED(context);

    for (uint32_t i = 0; i < CHAIN_ROUND_COUNT; ++i)
    {
        FiberFuture future;
        int r = FiberScheduler::run(runEmptyFiber, static_cast<void *>(nullptr), &future);
        SILK_ASSERT(!r);

        int result = future.wait();
        SILK_ASSERT(!result);
    }

    return 0;
}

int LatencyWidthTest::runComputeFiber(ComputeContext ** context) noexcept
{
    runComputeLoop((*context)->iterations);
    return 0;
}

int LatencyWidthTest::runBurstFiber(BurstContext ** context) noexcept
{
    BurstContext * burst = *context;
    std::unique_ptr<FiberFuture[]> futures = std::make_unique<FiberFuture[]>(BURST_FIBER_COUNT);

    uint64_t startCycles = Tsc::getCycles();

    for (uint32_t i = 0; i < BURST_FIBER_COUNT; ++i)
    {
        int r = FiberScheduler::run(runComputeFiber, &burst->compute, &futures[i]);
        SILK_ASSERT(!r);
    }

    for (uint32_t i = 0; i < BURST_FIBER_COUNT; ++i)
    {
        int result = futures[i].wait();
        SILK_ASSERT(!result);
    }

    burst->durationCycles = Tsc::getCycles() - startCycles;
    return 0;
}

void LatencyWidthTest::runComputeLoop(uint64_t iterations) noexcept
{
    volatile uint64_t accumulator = 0;

    for (uint64_t i = 0; i < iterations; ++i)
    {
        accumulator = accumulator + i;
    }
}

uint64_t LatencyWidthTest::calibrateIterations() noexcept
{
    uint64_t iterations = 1 << 22;
    uint64_t startCycles = Tsc::getCycles();
    runComputeLoop(iterations);
    uint64_t durationCycles = Tsc::getCycles() - startCycles;
    SILK_ASSERT(durationCycles > 0);

    return iterations * Tsc::nanosecondsToCycles(BURST_FIBER_NS) / durationCycles;
}

uint64_t LatencyWidthTest::readSimpleCounter(const char * name) noexcept
{
    uint32_t count = Perf::getSimpleCounterCount();

    for (uint32_t index = 0; index < count; ++index)
    {
        const Perf::CounterInfo & info = Perf::getSimpleCounterInfo(index);

        if (info.name && !strcmp(info.name, name))
        {
            Perf::SimpleCounter total;
            uint32_t filled = Perf::getSimpleCounters(index, &total, 1);
            SILK_ASSERT(filled == 1, "could not read the simple counter: %s", name);
            return total.value.load(std::memory_order_relaxed);
        }
    }

    SILK_FAIL("could not find the simple counter: %s", name);
}

bool LatencyWidthTest::waitForDecay() noexcept
{
    cpu_set_t affinity;
    CPU_ZERO(&affinity);
    int r = ::sched_getaffinity(0, sizeof(affinity), &affinity);
    SILK_ASSERT(!r);

    // The width is the boot width plus grows minus shrinks and floors at one.
    uint64_t decayCount = CPU_COUNT(&affinity) - 1;

    for (uint64_t waitedUs = 0; waitedUs < DECAY_TIMEOUT_US; waitedUs += DECAY_POLL_US)
    {
        uint64_t shrinkCount = readSimpleCounter("SchedulerThreadShrink");
        uint64_t growCount = readSimpleCounter("SchedulerThreadGrow");

        if (shrinkCount - growCount == decayCount)
        {
            return true;
        }

        ::usleep(DECAY_POLL_US);
    }

    return false;
}

// Each spawned fiber runs right after its spawner suspends, so no wait reaches the
// target and the chain keeps one processor. The occupancy policy reads the same
// chain as dispatch depth and widens.
TEST_F(LatencyWidthTest, serialChainKeepsOneProcessor)
{
    ASSERT_TRUE(waitForDecay());

    uint64_t growBefore = readSimpleCounter("SchedulerThreadGrow");

    int r = FiberScheduler::run(runChainFiber, static_cast<void *>(nullptr));
    ASSERT_EQ(r, 0);

    uint64_t growCount = readSimpleCounter("SchedulerThreadGrow") - growBefore;
    printf("serial chain grows: %lu\n", static_cast<unsigned long>(growCount));

    // One grow is the margin for a preempted scheduler thread on a loaded host.
    ASSERT_LE(growCount, 1);
}

// The queued fibers wait past the target, the prefix widens by the late share, and
// the burst completes well before one processor could run it.
TEST_F(LatencyWidthTest, queuedBurstWidens)
{
    BurstContext burst;
    burst.compute.iterations = calibrateIterations();

    ASSERT_TRUE(waitForDecay());

    uint64_t growBefore = readSimpleCounter("SchedulerThreadGrow");

    int r = FiberScheduler::run(runBurstFiber, &burst);
    ASSERT_EQ(r, 0);

    uint64_t growCount = readSimpleCounter("SchedulerThreadGrow") - growBefore;
    uint64_t durationNs = Tsc::cyclesToNanoseconds(burst.durationCycles);
    uint64_t serialNs = BURST_FIBER_COUNT * BURST_FIBER_NS;
    printf(
        "burst grows: %lu, burst %lu us, one processor %lu us\n",
        static_cast<unsigned long>(growCount),
        static_cast<unsigned long>(durationNs / 1000),
        static_cast<unsigned long>(serialNs / 1000));

    ASSERT_GE(growCount, 2);

    // A sanitizer multiplies the scheduler's own cost per dispatch, so only the
    // widening is checked there.
#if !defined(__SANITIZE_ADDRESS__) && !defined(__SANITIZE_THREAD__)
    ASSERT_LT(durationNs, serialNs * 3 / 4);
#endif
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

    silk::FiberScheduler::Options options{.cpuWidthPolicy = silk::FiberScheduler::CpuWidthPolicy::LATENCY};
    silk::FiberScheduler::initialize(&options);

    int r = RUN_ALL_TESTS();

    silk::FiberScheduler::destroy();
    silk::destroy();
    return r;
}
