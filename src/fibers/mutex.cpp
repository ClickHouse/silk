#include <silk/fibers/mutex.h>

#include <silk/fibers/fiber.h>
#include <silk/util/assert.h>
#include <silk/util/sanitizers.h>
#include <silk/util/spinlock.h>

#include <atomic>

namespace silk
{

#if defined(__SANITIZE_THREAD__)
FiberMutex::~FiberMutex() noexcept
{
    TSAN_MUTEX_DESTROY(this);
}
#endif

void FiberMutex::lockSlow(State currentState, uint64_t * waitCycles) noexcept
{
    // MSan does not follow manual fiber stack switching (google/sanitizers#1232): its per-thread
    // shadow TLS does not travel with a fiber across suspend/resume, so it can read the by-value
    // State param as uninitialized though it is initialized. This is the thread-pointer hazard
    // getCurrentProcessor documents: only arm64 trips it, because reaching __msan_param_tls there
    // materializes the thread pointer into a callee-saved register jump_fcontext preserves across
    // the switch, so a migrated fiber reads the old thread's shadow; x86-64's %fs-relative access
    // stays current. getCurrentProcessor cures its own reads with volatile asm, but param_tls access
    // is compiler-emitted, so we clear the value's address-based shadow instead.
    MSAN_UNPOISON(&currentState, sizeof(currentState));

    if (currentState.exclusive)
    {
        SILK_ASSERT_DEBUG(
            currentState.value != reinterpret_cast<uint64_t>(FiberScheduler::getCurrentFiber()), "FiberMutex is not reentrant");

        // Spin for ~500 ns (16 x ~35 ns PAUSE on Skylake) before suspending.
        static constexpr uint32_t SPIN_COUNT = 16;

        // Spin briefly only when the blocker is an identifiable exclusive owner currently
        // running on another CPU and no waiter is yet queued. Shared holders have no recorded
        // identity, so we cannot verify they are running and skip the spin in that case -
        // exclusive acquirers waiting on shared traffic go straight to suspend.
        //
        // The owner pointer comes from a stale snapshot of state, so by the time isFiberRunning
        // runs the owner may have unlocked and been recycled by the fiber pool or reused by another
        // thread's proxy. Fiber memory, pooled or proxy, is never freed while the scheduler is
        // initialized, so the load of owner->state is always safe; the worst case is a spurious
        // 500 ns spin against the wrong fiber's state, after which lockHelper takes the slow path.
        if (!currentState.hasExclusiveWaiters && !currentState.hasSharedWaiters)
        {
            Fiber * owner = reinterpret_cast<Fiber *>(currentState.value);
            bool ownerRunning = owner && FiberScheduler::isFiberRunning(owner);
            if (ownerRunning)
            {
                spinWait([this]() noexcept { return !state.load(std::memory_order_relaxed); }, SPIN_COUNT);
                currentState.raw = state.load(std::memory_order_relaxed);
            }
        }
    }

    while (!lockHelper(&currentState))
    {
        SuspendCtx ctx{this, true};
        TSAN_MUTEX_PRE_DIVERT(this);
        FiberScheduler::suspend(suspendCallback, &ctx, waitCycles);
        TSAN_MUTEX_POST_DIVERT(this);
        currentState.raw = state.load(std::memory_order_relaxed);
    }
}

void FiberMutex::lockSharedSlow(State currentState, uint64_t * waitCycles) noexcept
{
    // Same MSan manual-stack-switching workaround as lockSlow (google/sanitizers#1232).
    MSAN_UNPOISON(&currentState, sizeof(currentState));

    static constexpr uint32_t SPIN_COUNT = 16;

    // Same spin policy as lockSlow: only when the blocker is an identifiable exclusive owner
    // running on another CPU and no waiter is yet queued.
    if (!currentState.hasExclusiveWaiters && !currentState.hasSharedWaiters && currentState.exclusive)
    {
        Fiber * owner = reinterpret_cast<Fiber *>(currentState.value);
        bool ownerRunning = owner && FiberScheduler::isFiberRunning(owner);
        if (ownerRunning)
        {
            spinWait(
                [this]() noexcept
                {
                    State s;
                    s.raw = state.load(std::memory_order_relaxed);
                    return !s.exclusive && !s.hasExclusiveWaiters;
                },
                SPIN_COUNT);
            currentState.raw = state.load(std::memory_order_relaxed);
        }
    }

    while (!lockSharedHelper(&currentState))
    {
        SuspendCtx ctx{this, false};
        TSAN_MUTEX_PRE_DIVERT(this);
        FiberScheduler::suspend(suspendCallback, &ctx, waitCycles);
        TSAN_MUTEX_POST_DIVERT(this);
        currentState.raw = state.load(std::memory_order_relaxed);
    }
}

bool FiberMutex::lockHelper(State * currentState) noexcept
{
    for (;;)
    {
        if (!currentState->raw)
        {
            State newState;
            newState.exclusive = 1;
            newState.value = reinterpret_cast<uint64_t>(FiberScheduler::getCurrentFiber());
            SILK_ASSERT(!newState.hasExclusiveWaiters && !newState.hasSharedWaiters);

            if (state.compare_exchange_weak(currentState->raw, newState.raw, std::memory_order_acq_rel, std::memory_order_relaxed))
            {
                return true;
            }
            continue;
        }

        // hasExclusiveWaiters signals to the releasing fiber that an exclusive waiter is queued.
        // The first exclusive waiter to find the lock held sets the bit; subsequent waiters see
        // it already set and skip straight to the last return false below.
        if (!currentState->hasExclusiveWaiters)
        {
            State newState(*currentState);
            newState.hasExclusiveWaiters = 1;

            if (state.compare_exchange_weak(currentState->raw, newState.raw, std::memory_order_release, std::memory_order_relaxed))
            {
                return false;
            }
            continue;
        }

        return false;
    }
}

bool FiberMutex::lockSharedHelper(State * currentState) noexcept
{
    for (;;)
    {
        // Writer priority: queue if an exclusive holder is present or an exclusive waiter is
        // ahead in the queue.
        if (!currentState->exclusive && !currentState->hasExclusiveWaiters)
        {
            State newState(*currentState);
            newState.value = currentState->value + 1;

            if (state.compare_exchange_weak(currentState->raw, newState.raw, std::memory_order_acquire, std::memory_order_relaxed))
            {
                return true;
            }
            continue;
        }

        if (!currentState->hasSharedWaiters)
        {
            State newState(*currentState);
            newState.hasSharedWaiters = 1;

            if (state.compare_exchange_weak(currentState->raw, newState.raw, std::memory_order_release, std::memory_order_relaxed))
            {
                return false;
            }
            continue;
        }

        return false;
    }
}

void FiberMutex::suspendCallback(Fiber * fiber, void * context) noexcept
{
    SuspendCtx * ctx = static_cast<SuspendCtx *>(context);
    FiberMutex * mutex = ctx->mutex;
    bool exclusive = ctx->exclusive;

    State currentState;
    currentState.raw = mutex->state.load(std::memory_order_acquire);
    bool satisfied = exclusive ? !currentState.raw : (!currentState.exclusive && !currentState.hasExclusiveWaiters);
    if (satisfied)
    {
        FiberScheduler::schedule(fiber);
        return;
    }

    FiberScheduler::enqueueWaiter(reinterpret_cast<uint64_t>(mutex), fiber);

    // Re-check after enqueue. If the matching waiter bit is false, the previous releasing fiber
    // already called releaseWaiters but missed us (we were not yet in the waiter table).
    // Self-release here is correct: the popped fiber will retry its helper and either acquire or
    // re-arm the bit.
    currentState.raw = mutex->state.load(std::memory_order_acquire);
    bool waiterBitSet = exclusive ? currentState.hasExclusiveWaiters : currentState.hasSharedWaiters;
    if (!waiterBitSet)
    {
        FiberScheduler::releaseWaiters(reinterpret_cast<uint64_t>(mutex));
    }
}

} // namespace silk
