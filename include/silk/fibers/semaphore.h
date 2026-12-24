#pragma once

#include <silk/fibers/sequencer.h>
#include <silk/util/assert.h>

#include <atomic>
#include <cstdint>

namespace silk
{

/**
 * Fair counting semaphore over units: an acquire takes its units in FIFO order once the releases cover them. Every unit an
 * acquire claims goes back through release exactly once, a cancelled or stopped acquire's included, and an acquire claims at
 * most the semaphore's own count, so the units claimed in all never wrap 64 bits.
 */
class FiberSemaphore
{
public:
    using Future = FiberSequencer::Future;

    /** A semaphore that holds count units. */
    explicit FiberSemaphore(uint64_t count) noexcept { sequencer.increment(count); }

    /** Take count units, suspending until they are free; ECANCELED after stop. */
    int acquire(uint64_t count, uint64_t * waitCycles = nullptr) noexcept
    {
        uint64_t ticket = issued.fetch_add(count, std::memory_order_relaxed) + count;
        SILK_ASSERT_DEBUG(ticket >= count, "a semaphore's claims wrapped: count=%lu", count);
        return sequencer.wait(ticket, waitCycles);
    }

    /** Claim count units and register future to be set once they are free, with ECANCELED after stop; the caller waits on it. */
    void acquire(uint64_t count, Future * future) noexcept
    {
        uint64_t ticket = issued.fetch_add(count, std::memory_order_relaxed) + count;
        SILK_ASSERT_DEBUG(ticket >= count, "a semaphore's claims wrapped: count=%lu", count);
        sequencer.wait(ticket, future);
    }

    /** Give count units back. */
    void release(uint64_t count) noexcept { sequencer.increment(count); }

    /** Wake every waiting acquire with ECANCELED; a later acquire its releases do not cover completes ECANCELED. */
    void stop() noexcept { sequencer.stop(); }

private:
    /** The units every acquire claimed, in all. */
    std::atomic<uint64_t> issued{};

    /** The units the semaphore held and every release gave back, in all; an acquire is served once they reach its claim. */
    FiberSequencer sequencer;
};

} // namespace silk
