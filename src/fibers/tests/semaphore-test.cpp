#include <silk/fibers/semaphore.h>

#include <silk/fibers/fiber.h>
#include <silk/fibers/future.h>
#include <silk/util/assert.h>

#include <gtest/gtest.h>

#include <atomic>
#include <cerrno>
#include <cstdint>

namespace silk
{

TEST(FiberSemaphore, anAcquireWithinTheFreeUnitsReturnsAtOnce)
{
    FiberSemaphore semaphore(4);
    int r = semaphore.acquire(3);
    ASSERT_EQ(r, 0);
    r = semaphore.acquire(1);
    ASSERT_EQ(r, 0);
    semaphore.release(4);
}

TEST(FiberSemaphore, anAcquirePastTheFreeUnitsWaitsForTheReleasesThatCoverIt)
{
    FiberSemaphore semaphore(4);
    int r = semaphore.acquire(4);
    ASSERT_EQ(r, 0);

    FiberSemaphore::Future future;
    semaphore.acquire(2, &future);
    int result;
    bool set = future.isSet(&result);
    ASSERT_FALSE(set);

    // One unit back covers half the claim.
    semaphore.release(1);
    set = future.isSet(&result);
    ASSERT_FALSE(set);

    semaphore.release(1);
    r = future.wait();
    ASSERT_EQ(r, 0);
}

TEST(FiberSemaphore, aLargeAcquireKeepsTheLaterSmallOnesBehindIt)
{
    FiberSemaphore semaphore(2);
    int r = semaphore.acquire(2);
    ASSERT_EQ(r, 0);

    FiberSemaphore::Future large;
    FiberSemaphore::Future small;
    semaphore.acquire(2, &large);
    semaphore.acquire(1, &small);

    // A free unit would fit the small acquire, which still waits behind the large one.
    semaphore.release(1);
    int result;
    bool set = large.isSet(&result);
    ASSERT_FALSE(set);
    set = small.isSet(&result);
    ASSERT_FALSE(set);

    semaphore.release(1);
    r = large.wait();
    ASSERT_EQ(r, 0);
    set = small.isSet(&result);
    ASSERT_FALSE(set);

    semaphore.release(1);
    r = small.wait();
    ASSERT_EQ(r, 0);
}

TEST(FiberSemaphore, aCancelledAcquireGivesItsUnitsBackThroughRelease)
{
    FiberSemaphore semaphore(1);
    int r = semaphore.acquire(1);
    ASSERT_EQ(r, 0);

    FiberSemaphore::Future cancelled;
    FiberSemaphore::Future behind;
    semaphore.acquire(1, &cancelled);
    semaphore.acquire(1, &behind);

    cancelled.cancel();
    r = cancelled.wait();
    ASSERT_EQ(r, ECANCELED);

    // The cancelled claim keeps its place, so its release and the holder's together serve the acquire behind it.
    semaphore.release(1);
    int result;
    bool set = behind.isSet(&result);
    ASSERT_FALSE(set);

    semaphore.release(1);
    r = behind.wait();
    ASSERT_EQ(r, 0);
}

TEST(FiberSemaphore, aStopEndsTheWaitingAcquiresAndTheUncoveredLaterOnes)
{
    FiberSemaphore semaphore(2);
    int r = semaphore.acquire(1);
    ASSERT_EQ(r, 0);

    FiberSemaphore::Future waiting;
    semaphore.acquire(2, &waiting);
    semaphore.stop();
    r = waiting.wait();
    ASSERT_EQ(r, ECANCELED);

    // The releases cover a later claim within them, and every other one ends at once.
    semaphore.release(2);
    r = semaphore.acquire(1);
    ASSERT_EQ(r, 0);
    r = semaphore.acquire(1);
    ASSERT_EQ(r, ECANCELED);
}

TEST(FiberSemaphore, concurrentAcquiresNeverHoldMoreThanTheCount)
{
    static constexpr uint32_t COUNT = 8;
    static constexpr uint32_t FIBERS = 16;
    static constexpr uint32_t ITERATIONS = 1000;

    struct Params
    {
        FiberSemaphore * semaphore;
        std::atomic<uint64_t> * held;
        std::atomic<uint64_t> * mostHeld;
        uint32_t index;

        static int fiberMain(Params * params) noexcept
        {
            for (uint32_t i = 0; i < ITERATIONS; ++i)
            {
                uint64_t units = 1 + (params->index + i) % 4;
                int r = params->semaphore->acquire(units);
                SILK_ASSERT(r == 0, "could not acquire the semaphore: r=%d", r);

                uint64_t now = params->held->fetch_add(units, std::memory_order_acq_rel) + units;
                uint64_t most = params->mostHeld->load(std::memory_order_relaxed);
                while (now > most && !params->mostHeld->compare_exchange_weak(most, now, std::memory_order_relaxed))
                {
                }

                FiberScheduler::yield();
                params->held->fetch_sub(units, std::memory_order_acq_rel);
                params->semaphore->release(units);
            }

            return 0;
        }
    };

    FiberSemaphore semaphore(COUNT);
    std::atomic<uint64_t> held{0};
    std::atomic<uint64_t> mostHeld{0};
    FiberFuture futures[FIBERS];
    for (uint32_t i = 0; i < FIBERS; ++i)
    {
        int r = FiberScheduler::run(Params::fiberMain, {&semaphore, &held, &mostHeld, i}, &futures[i]);
        ASSERT_EQ(r, 0);
    }

    for (FiberFuture & future : futures)
    {
        int r = future.wait();
        ASSERT_EQ(r, 0);
    }

    // Every unit came back, so the whole count is free again.
    ASSERT_LE(mostHeld.load(), COUNT);
    int r = semaphore.acquire(COUNT);
    ASSERT_EQ(r, 0);
}

} // namespace silk
