#pragma once

#include <silk/fibers/fiber.h>
#include <silk/util/assert.h>
#include <silk/util/sanitizers.h>

#include <atomic>
#include <cstdint>

namespace silk
{

/**
 * Fiber-aware shared mutex. Suspends the calling fiber (rather than blocking
 * the thread) while waiting for the lock.
 *
 * Conforms to the BasicLockable, Lockable, and SharedMutex named requirements;
 * compatible with std::lock_guard, std::unique_lock, and std::shared_lock.
 *
 * Wake model is wake-all on every release. Writer-priority is best-effort:
 * while an exclusive waiter is queued, hasExclusiveWaiters forces new
 * lock_shared callers off the fast path. The bit is briefly cleared at each
 * release and re-armed when the writer re-suspends, so a wake-up race or a
 * reader arriving in that gap can still slip ahead. This strongly favors
 * writers in practice without providing strict starvation-freedom.
 */
class FiberMutex
{
public:
#if defined(__SANITIZE_THREAD__)
    /** The mutex must not be held, exclusive or shared, when it is destroyed. */
    ~FiberMutex() noexcept;
#endif

    /** Attempt to acquire the exclusive lock without suspending; returns true on success. */
    [[nodiscard]] bool try_lock() noexcept
    {
        // In FiberScheduler::getCurrentFiber, a plain thread's first call pops a proxy fiber.
        // TSan is only aware of that happens-before edge if the call is outside
        // TSAN_MUTEX_PRE_TRY_LOCK-TSAN_MUTEX_POST_TRY_LOCK annotations.
#if defined(__SANITIZE_THREAD__)
        FiberScheduler::getCurrentFiber();
#endif
        TSAN_MUTEX_PRE_TRY_LOCK(this);
        State currentState;
        currentState.raw = state.load(std::memory_order_relaxed);
        if (!currentState.raw)
        {
            State newState;
            newState.exclusive = 1;
            newState.value = reinterpret_cast<uint64_t>(FiberScheduler::getCurrentFiber());
            if (state.compare_exchange_weak(currentState.raw, newState.raw, std::memory_order_acq_rel, std::memory_order_relaxed))
            {
                TSAN_MUTEX_POST_TRY_LOCK(this, true);
                return true;
            }
        }
        TSAN_MUTEX_POST_TRY_LOCK(this, false);
        return false;
    }

    /** Acquire the exclusive lock, suspending the calling fiber until it becomes available. */
    void lock(uint64_t * waitCycles = nullptr) noexcept
    {
        // In FiberScheduler::getCurrentFiber, a plain thread's first call pops a proxy fiber.
        // TSan is only aware of that happens-before edge if the call is outside
        // TSAN_MUTEX_PRE_LOCK-TSAN_MUTEX_POST_LOCK annotations.
#if defined(__SANITIZE_THREAD__)
        FiberScheduler::getCurrentFiber();
#endif
        TSAN_MUTEX_PRE_LOCK(this);
        State currentState;
        currentState.raw = state.load(std::memory_order_acquire);
        if (!currentState.raw)
        {
            State newState;
            newState.exclusive = 1;
            newState.value = reinterpret_cast<uint64_t>(FiberScheduler::getCurrentFiber());
            if (state.compare_exchange_weak(currentState.raw, newState.raw, std::memory_order_acq_rel, std::memory_order_acquire))
            {
                TSAN_MUTEX_POST_LOCK(this);
                return;
            }
        }

        lockSlow(currentState, waitCycles);
        TSAN_MUTEX_POST_LOCK(this);
    }

    /** Release the exclusive lock and wake any waiting fibers. Must be called by the owning fiber. */
    void unlock() noexcept
    {
        TSAN_MUTEX_PRE_UNLOCK(this);
        State currentState;
        currentState.raw = state.load(std::memory_order_relaxed);

        SILK_ASSERT_DEBUG(
            currentState.exclusive && currentState.value == reinterpret_cast<uint64_t>(FiberScheduler::getCurrentFiber()),
            "FiberMutex::unlock called by non-owner fiber");

        for (;;)
        {
            SILK_ASSERT(currentState.exclusive && currentState.value);

            if (state.compare_exchange_weak(currentState.raw, 0, std::memory_order_release, std::memory_order_relaxed))
            {
                if (currentState.hasExclusiveWaiters || currentState.hasSharedWaiters) [[unlikely]]
                {
                    TSAN_MUTEX_PRE_DIVERT(this);
                    FiberScheduler::releaseWaiters(reinterpret_cast<uint64_t>(this));
                    TSAN_MUTEX_POST_DIVERT(this);
                }
                TSAN_MUTEX_POST_UNLOCK(this);
                return;
            }
        }
    }

    /**
     * Attempt to acquire a shared lock without suspending; returns true on success. Respects
     * writer priority - returns false only when the lock is held exclusive or an exclusive
     * waiter is queued; racing shared lockers retry, never a spurious failure.
     */
    [[nodiscard]] bool try_lock_shared() noexcept
    {
        TSAN_MUTEX_PRE_TRY_LOCK_SHARED(this);
        State currentState;
        currentState.raw = state.load(std::memory_order_relaxed);
        while (!currentState.exclusive && !currentState.hasExclusiveWaiters)
        {
            State newState(currentState);
            newState.value = currentState.value + 1;
            if (state.compare_exchange_weak(currentState.raw, newState.raw, std::memory_order_acquire, std::memory_order_relaxed))
            {
                TSAN_MUTEX_POST_TRY_LOCK_SHARED(this, true);
                return true;
            }
        }
        TSAN_MUTEX_POST_TRY_LOCK_SHARED(this, false);
        return false;
    }

    /**
     * Acquire a shared lock, suspending the calling fiber until no exclusive holder remains and
     * no exclusive waiter is queued ahead.
     */
    void lock_shared(uint64_t * waitCycles = nullptr) noexcept
    {
        TSAN_MUTEX_PRE_LOCK_SHARED(this);
        State currentState;
        currentState.raw = state.load(std::memory_order_acquire);
        if (!currentState.exclusive && !currentState.hasExclusiveWaiters)
        {
            State newState(currentState);
            newState.value = currentState.value + 1;
            if (state.compare_exchange_weak(currentState.raw, newState.raw, std::memory_order_acquire, std::memory_order_acquire))
            {
                TSAN_MUTEX_POST_LOCK_SHARED(this);
                return;
            }
        }

        lockSharedSlow(currentState, waitCycles);
        TSAN_MUTEX_POST_LOCK_SHARED(this);
    }

    /** Release a shared lock and, if last shared holder, wake any waiting fibers. */
    void unlock_shared() noexcept
    {
        TSAN_MUTEX_PRE_UNLOCK_SHARED(this);
        State currentState;
        currentState.raw = state.load(std::memory_order_relaxed);

        SILK_ASSERT_DEBUG(!currentState.exclusive && currentState.value > 0, "unlock_shared called without shared lock");

        for (;;)
        {
            SILK_ASSERT(!currentState.exclusive && currentState.value > 0);

            State newState(currentState);
            newState.value = currentState.value - 1;
            if (newState.value == 0)
            {
                // Last shared holder out - clear waiter bits atomically so the next acquirer
                // sees a clean unlocked state.
                newState.hasExclusiveWaiters = 0;
                newState.hasSharedWaiters = 0;
            }

            if (state.compare_exchange_weak(currentState.raw, newState.raw, std::memory_order_release, std::memory_order_relaxed))
            {
                if (newState.value == 0 && (currentState.hasExclusiveWaiters || currentState.hasSharedWaiters)) [[unlikely]]
                {
                    TSAN_MUTEX_PRE_DIVERT(this);
                    FiberScheduler::releaseWaiters(reinterpret_cast<uint64_t>(this));
                    TSAN_MUTEX_POST_DIVERT(this);
                }
                TSAN_MUTEX_POST_UNLOCK_SHARED(this);
                return;
            }
        }
    }

private:
    /**
     * Packed mutex state. value reinterprets based on exclusive: shared holder count when
     * exclusive=0, Fiber * (owner) when exclusive=1. raw=0 is the canonical unlocked state.
     * hasExclusiveWaiters / hasSharedWaiters are set by waiters when they suspend and indicate
     * to the releaser that releaseWaiters must be called.
     */
    union State
    {
        struct
        {
            uint64_t value : 61;
            uint64_t exclusive : 1;
            uint64_t hasExclusiveWaiters : 1;
            uint64_t hasSharedWaiters : 1;
        };
        uint64_t raw = 0;
    };

    static_assert(sizeof(State) == 8);

    /** Suspend context: mutex pointer plus the acquire mode the waiter is blocked on. */
    struct SuspendCtx
    {
        FiberMutex * mutex;
        bool exclusive;
    };

    //
    // Helpers.
    //

    void lockSlow(State currentState, uint64_t * waitCycles) noexcept;
    void lockSharedSlow(State currentState, uint64_t * waitCycles) noexcept;
    bool lockHelper(State * currentState) noexcept;
    bool lockSharedHelper(State * currentState) noexcept;
    static void suspendCallback(Fiber * fiber, void * context) noexcept;

    //
    // State.
    //

    std::atomic<uint64_t> state{};
};

} // namespace silk
