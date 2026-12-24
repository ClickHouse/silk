#pragma once

#include <silk/fibers/future.h>
#include <silk/util/platform.h>
#include <silk/util/sanitizers.h>
#include <silk/util/stack.h>
#include <silk/util/tree.h>

#include <atomic>
#include <cerrno>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <utility>

#include <sys/socket.h>
#include <sys/uio.h>

namespace silk
{

class Fiber;

/**
 * Maximum size in bytes of the parameter type passed to run().
 * Types exceeding this limit cause a compile-time error.
 */
static constexpr uint64_t FIBER_PARAMETERS_SIZE = 64;
static constexpr uint64_t FIBER_PARAMETERS_OFFSET = 224;

/**
 * Fiber entry point, stored with its parameter type erased. Returns an integer result code.
 */
using FiberMain = int(void * parameters) noexcept;

/**
 * Calls a FiberMain with its own parameter type, so that the indirect call matches the function type.
 */
using FiberMainInvoker = int(FiberMain * fiberMain, void * parameters) noexcept;

/**
 * Destructor for the fiber's parameter buffer. Called after the entry point returns.
 * Null for trivially destructible parameter types.
 */
using FiberParametersDtor = void(void * parameters) noexcept;

/**
 * Fiber switch callback.  Called when fiber suspended/resumed.
 */
using FiberSwitchCallback = void(Fiber * fiber) noexcept;

/**
 * Key of a per-fiber value. Every fiber holds one void pointer per key, null until set.
 */
using FiberSpecificKey = uint32_t;

/**
 * Destructor of a per-fiber value. Called with the non-null value that a fiber holds when it finishes.
 */
using FiberSpecificDtor = void(void * value) noexcept;

/**
 * Number of keys of per-fiber values.
 */
static constexpr uint32_t FIBER_SPECIFIC_KEY_COUNT = 8;
static constexpr uint64_t FIBER_SPECIFIC_OFFSET = 304;

/**
 * Memory mapping callback.  Called when silk maps or unmaps memory outside the C++ heap.
 */
using MemoryMapCallback = void(void * ptr, size_t size) noexcept;

/**
 * Packed fiber identity: [category:8 | cpu:10 | counter:46] stored as uint64_t.
 *  category: byte passed to run; the runtime treats it as opaque.
 *  cpu:      CPU on which the fiber's id was created at allocation time.
 *  counter:  per-CPU monotonic counter, fresh on every Fiber init/reuse.
 */
union FiberId
{
    struct
    {
        uint64_t counter : 46;
        uint64_t cpu : 10;
        uint64_t category : 8;
    };
    uint64_t raw;
};
static_assert(sizeof(FiberId) == 8);

/**
 * Kind of a profile event emitted by the scheduler.
 */
enum class ProfileEventKind : uint8_t
{
    READY_WAIT = 0, // enqueueReady -> runFiber: ready-queue dwell
    FIBER_RUN = 1, // switchToFiberContext -> return: on-CPU time per slice
    SUSPEND_WAIT = 2, // suspended -> enqueueReady: blocked-on-condition latency
    IO_WAIT = 3, // enqueueIo -> handleCompletion: full IO latency
    SQ_WAIT = 4, // enqueueIo -> io_uring_submit: SQE pending in silk's SQ ring before flush to kernel
    SUBMIT_IO = 5, // io_uring_submit syscall cost, scheduler threads only
    CQ_WAIT = 6, // wall-clock gap between consecutive non-empty CQ drains on a ring
    MAX
};

/**
 * Percentile latency report returned by FiberScheduler::reportLatency.
 * All values are in nanoseconds.
 */
struct LatencyReport
{
    uint64_t p50;
    uint64_t p90;
    uint64_t p99;
    uint64_t p999;
    uint64_t count;
};

/**
 * Cooperative fiber scheduler with per-CPU threads, async IO, and work-stealing.
 */
class FiberScheduler
{
public:
    /**
     * Optional knobs passed to initialize.  Add fields with defaults to extend
     * without changing the API.
     */
    struct Options
    {
        // Per-fiber stack size in bytes. Must be a multiple of the system page size.
        // The pool also reserves two guard pages adjacent to each stack.
        uint32_t fiberStackSize = 64 * 1024;

        // Per-CPU ready queue capacity (fibers). Must be a power of two and >= 2.
        // Sized to absorb dispatch bursts without falling back to the global queue.
        uint32_t readyQueueCapacity = 1024;

        // Max fibers handleReadyQueue dispatches before yielding to runServiceLoop.
        // Bounds the queue so a self-re-enqueuing yield loop cannot starve timer
        // expiry and io_uring completions; the rest run on the next pass.
        uint32_t readyDispatchBatch = 256;

        // Hash-table size for futex-style waiter lookups. Must be a power of two.
        uint32_t waiterTableSize = 4096;

        // Per-CPU io_uring SQ ring capacity. Must be a power of two; the kernel
        // rounds up to the nearest supported size.
        uint32_t ioUringQueueSize = 256;

        // Upper bound on the number of SQEs that may sit in silk's SQ ring
        // before being flushed to the kernel.  Must be <= ioUringQueueSize.
        uint32_t ioUringFlushThreshold = 64;

        // Upper bound on how long an SQE may sit in silk's SQ ring before
        // being flushed to the kernel.
        uint32_t ioUringFlushTimeout = 100'000;

        // Scheduler park backoff (nanoseconds). The dispatch loop spins for up to
        // spinThresholdNs after going idle; past that it parks with an exponential
        // backoff starting at initialWaitNs and capped at maxWaitNs. Timed parks
        // cover sleep deadlines and the deferred-SQE retry; outside the prefix a
        // rammed-out park has no timeout - wakeups are doorbell-driven, and the
        // pre-park backlog sweep ensures none is lost. maxWaitNs is also the width
        // adaptation window: the backlog age that grows the prefix and the
        // wait-outcome window that shrinks it.
        uint32_t initialWaitNs = 1'000;
        uint32_t maxWaitNs = 10'000'000;
        uint32_t spinThresholdNs = 20'000;

        // The nanosecond knobs above in TSC cycles - derived by initialize, any
        // input values are overwritten. backlogAgeCycles is maxWaitNs, the backlog
        // age and width-adaptation window.
        uint64_t ioUringFlushTimeoutCycles = 0;
        uint64_t backlogAgeCycles = 0;
        uint64_t spinThresholdCycles = 0;

        // Allocate per-CPU latency profilers.
        bool enableProfiler = false;

        // Disable work-stealing. Set to study the effect of work-stealing in
        // isolation (e.g. head-of-line blocking benchmarks). Stealing distributes
        // the work behind every width transition, so this also pins the processor
        // prefix at full width. Production should leave this off.
        bool disableWorkStealing = false;

        // Disable CPU-width adaptation, pinning the processor prefix at full width
        // while stealing stays active. Set to measure static-width baselines under
        // a fixed CPU set. Production should leave this off.
        bool disableCpuAdjust = false;

        // Optional per-fiber context-switch hooks. fiberResume fires on the
        // thread about to run the fiber, immediately before control enters it
        // (first run and every resume); fiberSuspend fires on the same thread
        // immediately after control leaves it (on suspend and on termination).
        // Calls always balance, so they suit save/restore of per-fiber state
        // across the OS thread the fiber borrows. Not invoked for proxy fibers.
        // The fiber's parameters stay valid in both hooks, including the last fiberSuspend.
        FiberSwitchCallback * fiberSuspend = nullptr;
        FiberSwitchCallback * fiberResume = nullptr;

        // Optional hooks for silk memory maps/unmaps outside the heap: fiber stacks (guard pages
        // excluded) and io_uring rings.
        MemoryMapCallback * accountMemoryMapped = nullptr;
        MemoryMapCallback * accountMemoryUnmapped = nullptr;

        // Restrict scheduler and worker threads to the CPUs whose bit is set
        // here, intersected with the affinity mask of the thread calling
        // initialize. All CPUs are set by default, admitting the whole affinity
        // mask; clear the bits of CPUs to reserve (CPU_CLR). The intersection
        // must be non-empty. Consumed by initialize; no steady-state reader.
        cpu_set_t cpuMask = defaultCpuMask();

        // Event tracer ring of each scheduler thread, in 32-byte slots (rounded up to a power of
        // two). Zero leaves the tracer to the application: nothing is recorded unless it calls
        // Tracer::initialize itself, and the scheduler threads then use its reserved buffers.
        uint32_t traceSchedulerSlots = 32 * 1024;

        // Event tracer ring of each thread worker, in slots.
        uint32_t traceWorkerSlots = 4 * 1024;

        // Event tracer ring of each other thread (the main thread, application threads that
        // schedule or wait for fibers), in slots.
        uint32_t traceExternalSlots = 4 * 1024;

        // Event tracer rings for other threads; a thread takes one at its first event and returns
        // it at exit.
        uint16_t traceExternalBuffers = 16;

        // Trace groups enabled at initialize; none by default.
        uint64_t traceGroups = 0;
    };

    /** Return the cpu_set_t with every CPU set - the cpuMask default. */
    static cpu_set_t defaultCpuMask() noexcept;

    /**
     * Initialize the scheduler and start per-CPU scheduler threads.
     * Must be called once before any other FiberScheduler method.
     * @param options  Optional configuration; defaults are used when null.
     * @return         0 on success, or the errno of a per-CPU file descriptor or io_uring ring that could not be
     *                 created (EMFILE at RLIMIT_NOFILE, ENOMEM when the ring memory exceeds RLIMIT_MEMLOCK). On failure
     *                 the scheduler is not initialized, and initialize can be called again.
     */
    [[nodiscard]] static int initialize(const Options * options = nullptr) noexcept;

    /**
     * Return the active configuration. Set by initialize; immutable thereafter.
     */
    static const Options & getOptions() noexcept { return options; }

    /**
     * Stop all scheduler threads and release all resources.
     * No fibers may be running or scheduled when this is called, and no thread that has used a
     * fiber-aware API may call one or exit concurrently with it.
     */
    static void destroy() noexcept;

    /**
     * Start a fiber whose result will be delivered to a FiberFuture.
     *
     * @param fiberMain      Entry point; receives a pointer to a copy of parameters.
     * @param parameters     Moved into the fiber's parameter buffer; destroyed before future is set.
     * @param future         Receives the fiber's integer result on completion.
     * @return               0 on success, or ENOMEM if fiber allocation failed.
     */
    template <typename T>
    [[nodiscard]] static int run(int (*fiberMain)(T *) noexcept, T && parameters, FiberFuture * future) noexcept
    {
        return run(fiberMain, std::forward<T>(parameters), 0, future);
    }

    /**
     * Start a fiber whose result will be delivered to a FiberFuture and stamp
     * the fiber's identity with @p category (FiberId::category field).
     * The runtime treats the category as opaque; profilers and tracers use it
     * to group samples by fiber role.
     */
    template <typename T>
    [[nodiscard]] static int run(int (*fiberMain)(T *) noexcept, T && parameters, uint8_t category, FiberFuture * future) noexcept
    {
        static_assert(sizeof(T) <= FIBER_PARAMETERS_SIZE);
        Fiber * fiber = allocateFiber(
            reinterpret_cast<FiberMain *>(fiberMain),
            invokeFiberMain<T>,
            std::is_trivially_destructible_v<T> ? nullptr : destroyParameters<T>,
            category,
            future);
        if (fiber)
        {
            std::construct_at(static_cast<T *>(getFiberParameters(fiber)), std::forward<T>(parameters));
            schedule(fiber);
            return 0;
        }
        return ENOMEM;
    }

    /**
     * Start a fiber, block until it completes, and return its result.
     * Suspends the calling fiber cooperatively if called from a fiber context;
     * blocks the calling thread otherwise.
     *
     * @param fiberMain  Entry point; receives a pointer to a copy of parameters.
     * @param parameters Moved into the fiber's parameter buffer; destroyed before run returns.
     * @return           The fiber's integer result code.
     */
    template <typename T>
    static int run(int (*fiberMain)(T *) noexcept, T && parameters, uint8_t category = 0) noexcept
    {
        FiberFuture future;
        int r = run(fiberMain, std::forward<T>(parameters), category, &future);
        return r ? r : future.wait();
    }

    /**
     * Return the current fiber's identity, or a zero-initialized FiberId if
     * the calling thread is not currently inside a fiber's context (e.g. proxy
     * fiber thread, or scheduler thread between fibers).
     */
    static FiberId getCurrentFiberId() noexcept;

    /** Return true if the caller runs inside a fiber's context, false on a non-fiber thread. */
    static bool isInsideFiber() noexcept { return getCurrentFiberId().raw != 0; }

    /**
     * Return the Fiber handle for the calling context.
     * Valid from any context, including non-fiber threads.
     */
    static Fiber * getCurrentFiber() noexcept;

    /**
     * Return true if fiber is currently running.
     */
    static bool isFiberRunning(Fiber * fiber) noexcept;

    /**
     * Return a pointer to fiber parameters block.
     */
    static void * getFiberParameters(Fiber * fiber) noexcept { return reinterpret_cast<uint8_t *>(fiber) + FIBER_PARAMETERS_OFFSET; }

    /**
     * Create a key of a per-fiber value. The key is valid for the process lifetime. Aborts if all
     * FIBER_SPECIFIC_KEY_COUNT keys are in use.
     *
     * @param destructor  Called with the non-null value that a fiber holds when it finishes, after the
     *                    last fiberSuspend of the fiber and before its result is delivered. For the fiber
     *                    of a non-fiber thread, called when the thread exits. Must not call
     *                    setFiberSpecific. May be null.
     * @return            The key.
     */
    static FiberSpecificKey createFiberSpecificKey(FiberSpecificDtor * destructor) noexcept;

    /**
     * Return the value that fiber holds for key, null until setFiberSpecific sets one.
     * Call only from fiber itself or from its fiber switch callbacks.
     */
    static void * getFiberSpecific(Fiber * fiber, FiberSpecificKey key) noexcept
    {
        return reinterpret_cast<void **>(reinterpret_cast<uint8_t *>(fiber) + FIBER_SPECIFIC_OFFSET)[key];
    }

    /**
     * Set the value that fiber holds for key. The destructor of key does not run for the value it replaces.
     * Call only from fiber itself or from its fiber switch callbacks.
     */
    static void setFiberSpecific(Fiber * fiber, FiberSpecificKey key, void * value) noexcept;

    /**
     * Resume a suspended fiber.
     *
     * @return true  if the fiber was successfully resumed.
     * @return false if the fiber was not in a suspendable state.
     */
    static bool schedule(Fiber * fiber) noexcept;

    /**
     * Resume a batch of suspended fibers, coalescing their cross-CPU wakeups: each is enqueued to its
     * home processor, then at most one doorbell per distinct target processor is posted and all are
     * delivered with a single io_uring_submit. Used by FiberFuture::setAll for mass wakeups.
     */
    static void scheduleAll(Fiber ** fibers, uint64_t count) noexcept;

    /**
     * Suspend the current fiber and immediately reschedule it, giving other
     * fibers a chance to run. No-op when called from a non-fiber thread.
     */
    static void yield() noexcept;

    /**
     * RAII guard that moves the current fiber out of the cooperative scheduler
     * for its lifetime, allowing blocking calls, then returns it on destruction.
     * Must be used from a fiber context. Scopes nest: only the outermost one
     * migrates the fiber.
     */
    class [[nodiscard]] ThreadModeScope
    {
    public:
        ThreadModeScope() noexcept { enterThreadMode(); }
        ~ThreadModeScope() noexcept { exitThreadMode(); }

        ThreadModeScope(const ThreadModeScope &) = delete;
        ThreadModeScope & operator=(const ThreadModeScope &) = delete;
    };

    /**
     * Move the current fiber out of the cooperative scheduler so it may make
     * blocking calls or perform heavy CPU work without delaying other fibers.
     * Must be paired with exitThreadMode(). Calls nest: the fiber migrates on
     * the first call and returns on the matching exitThreadMode().
     */
    static void enterThreadMode() noexcept;

    /**
     * Return the current fiber to the cooperative scheduler.
     * Must be called after enterThreadMode().
     */
    static void exitThreadMode() noexcept;

    /**
     * Callback invoked by suspend() after the calling fiber has yielded control.
     * @param fiber    The suspended fiber; call schedule() to resume it.
     * @param context  Caller-supplied context pointer.
     */
    using SuspendCallback = void(Fiber * fiber, void * context) noexcept;

    /**
     * Suspend the current fiber and invoke callback.
     *
     * The callback is responsible for arranging wakeup - typically by registering
     * the fiber as a waiter and calling schedule() when the condition is met.
     * The callback must handle the race where the wakeup arrives before the fiber
     * is fully suspended.
     */
    static void suspend(SuspendCallback * callback, void * context, uint64_t * waitCycles = nullptr) noexcept;

    /**
     * Park a suspended fiber under key until a matching releaseWaiters() call.
     * Used by synchronization primitives.
     *
     * @param key   Arbitrary key identifying the wait condition (e.g. address of the primitive).
     * @param fiber Suspended fiber to park.
     */
    static void enqueueWaiter(uint64_t key, Fiber * fiber) noexcept;

    /**
     * Resume all fibers parked under key. Spurious wakeups are possible;
     * callers must re-check their wait condition after being woken.
     *
     * @param key  Same key passed to enqueueWaiter().
     */
    static void releaseWaiters(uint64_t key) noexcept;

    /**
     * Completion handle for an async IO operation submitted via read() or write().
     */
    class IoFuture : public FiberFuture
    {
    public:
        /**
         * Request cancellation of the pending IO operation.
         * Returns immediately; the operation's future will complete with ECANCELED
         * (or with the normal result if the operation already completed before the
         * cancellation was processed).
         */
        void cancel() noexcept { FiberScheduler::cancelIo(this); }

    private:
        friend class FiberScheduler;
        uint64_t * result = nullptr;
        uint64_t submitTimestamp = 0;
        uint8_t category = 0;
        // Processor whose io_uring ring holds this SQE; cancelIo must submit
        // the cancel to the same ring to avoid a cross-ring -ENOENT failure.
        uint16_t processorNumber = kInvalidProcessorNumber;
#if defined(__SANITIZE_MEMORY__)
        // Used to mark the kernel-written bytes as initialized for MSan.
        iovec * readIov = nullptr;
        uint32_t readIovLen = 0;
        // Backing storage for the single contiguous region of a fixed read
        // (readFixed api has no caller-owned iovec to point at).
        // readIov is pointed here in that case. Needed for Memory sanitizer.
        iovec readIovStorage{};
#endif
    };

    /**
     * Blocking read: submit a read into @p buf and suspend the calling fiber
     * until the IO completes.
     *
     * @param fd        File descriptor to read from.
     * @param buf       Destination buffer.
     * @param len       Number of bytes to read.
     * @param offset    Byte offset within the file.
     * @param bytesRead If not null, receives the number of bytes read on success.
     * @return          0 on success, or a errno on failure.
     */
    static int read(int fd, void * buf, uint64_t len, uint64_t offset, uint64_t * bytesRead = nullptr) noexcept
    {
        IoFuture future;
        iovec iov{buf, len};
        read(fd, &iov, 1, offset, bytesRead, &future);
        return future.wait();
    }

    /**
     * Async scatter read. Returns immediately; the caller must wait on @p future
     * for the result.
     *
     * @param fd        File descriptor to read from.
     * @param iov       Array of buffers (scatter list).
     * @param iov_len   Number of elements in @p iov.
     * @param offset    Byte offset within the file.
     * @param bytesRead If not null, receives the number of bytes read on success.
     * @param future    Completion handle; wait() returns 0 on success or a errno on failure.
     */
    static void read(int fd, iovec * iov, uint32_t iov_len, uint64_t offset, uint64_t * bytesRead, IoFuture * future) noexcept;

    /**
     * Blocking write: submit a write from @p buf and suspend the calling fiber
     * until the IO completes.
     *
     * @param fd           File descriptor to write to.
     * @param buf          Source buffer.
     * @param len          Number of bytes to write.
     * @param offset       Byte offset within the file.
     * @param bytesWritten If not null, receives the number of bytes written on success.
     * @return             0 on success, or a errno on failure.
     */
    static int write(int fd, const void * buf, uint64_t len, uint64_t offset, uint64_t * bytesWritten = nullptr) noexcept
    {
        IoFuture future;
        iovec iov{const_cast<void *>(buf), len};
        write(fd, &iov, 1, offset, bytesWritten, &future);
        return future.wait();
    }

    /**
     * Async gather write. Returns immediately; the caller must wait on @p future
     * for the result.
     *
     * @param fd           File descriptor to write to.
     * @param iov          Array of buffers (gather list).
     * @param iov_len      Number of elements in @p iov.
     * @param offset       Byte offset within the file.
     * @param bytesWritten If not null, receives the number of bytes written on success.
     * @param future       Completion handle; wait() returns 0 on success or a errno on failure.
     */
    static void write(int fd, iovec * iov, uint32_t iov_len, uint64_t offset, uint64_t * bytesWritten, IoFuture * future) noexcept;

    /**
     * Async fixed-buffer read: submits IORING_OP_READ_FIXED against the buffer
     * previously registered at @p bufIndex (see registerBuffers). @p buf must lie
     * within that registered buffer. Single contiguous region (no iovec import);
     * the kernel skips the per-IO page-pin by reusing the pre-pinned registration.
     *
     * @param fd        File descriptor to read from.
     * @param buf       Destination, inside the registered buffer at @p bufIndex.
     * @param len       Number of bytes to read.
     * @param offset    Byte offset within the file.
     * @param bufIndex  Index into the registered buffer table.
     * @param bytesRead If not null, receives the number of bytes read on success.
     * @param future    Completion handle.
     */
    static void
    readFixed(int fd, void * buf, uint32_t len, uint64_t offset, int bufIndex, uint64_t * bytesRead, IoFuture * future) noexcept;

    /**
     * Async fixed-buffer write: IORING_OP_WRITE_FIXED. See readFixed.
     */
    static void
    writeFixed(int fd, const void * buf, uint32_t len, uint64_t offset, int bufIndex, uint64_t * bytesWritten, IoFuture * future) noexcept;

    /**
     * Register a fixed buffer set on every active CPU's io_uring ring, so a fiber
     * that is work-stolen to another CPU can still submit READ_FIXED/WRITE_FIXED
     * referencing the same index. Call once after initialize(), before issuing any
     * fixed-buffer IO. @p count buffers are addressable as bufIndex 0..count-1.
     *
     * You can only call this once. io_uring allows one buffer set per ring, and
     * there is no way to undo or change it, so a second call fails (-EBUSY) and
     * trips an assert.
     *
     * Each ring pins its own copy of the buffers in memory, so the total locked
     * memory is (number of active CPUs) * (size of all buffers). With many CPUs or
     * large buffers this can go over the RLIMIT_MEMLOCK limit; if it does,
     * registration fails and trips an assert.
     *
     * Not NUMA-aware. Registration only pins the existing pages (it never copies
     * or migrates them), so the physical pages stay on whatever node first-touched
     * them, regardless of which CPU's ring they are registered on or which CPU a
     * fiber is later work-stolen to. If NUMA placement matters, control it at
     * allocation/first-touch time on the caller side (e.g. mbind/set_mempolicy
     * before writing the buffer); this API cannot influence it.
     */
    static void registerBuffers(const iovec * iovecs, unsigned count) noexcept;

    /**
     * Blocking poll: suspend the calling fiber until one of the requested
     * events becomes ready on @p fd.
     *
     * @param fd              File descriptor to poll.
     * @param events          Requested events bitmask (e.g. POLLIN, POLLOUT).
     * @param triggeredEvents If not null, receives the triggered events bitmask on success.
     * @return                0 on success, or a errno on failure.
     */
    static int poll(int fd, uint32_t events, uint64_t * triggeredEvents = nullptr) noexcept
    {
        IoFuture future;
        poll(fd, events, triggeredEvents, &future);
        return future.wait();
    }

    /**
     * Async poll. Returns immediately; the caller must wait on @p future for
     * the result.
     *
     * @param fd              File descriptor to poll.
     * @param events          Requested events bitmask (e.g. POLLIN, POLLOUT).
     * @param triggeredEvents If not null, receives the triggered events bitmask on success.
     * @param future          Completion handle; wait() returns 0 on success or a errno on failure.
     */
    static void poll(int fd, uint32_t events, uint64_t * triggeredEvents, IoFuture * future) noexcept;

    /**
     * Blocking connect: connect @p fd to @p addr.
     *
     * @param fd       File descriptor to connect.
     * @param addr     Destination address.
     * @param addrlen  Length of @p addr.
     * @return         0 on success, or a errno on failure.
     */
    static int connect(int fd, const sockaddr * addr, socklen_t addrlen) noexcept
    {
        IoFuture future;
        connect(fd, addr, addrlen, &future);
        return future.wait();
    }

    /**
     * Async connect. Returns immediately; the caller must wait on @p future
     * for the result.
     *
     * @param fd       File descriptor to connect.
     * @param addr     Destination address; must remain valid until @p future completes.
     * @param addrlen  Length of @p addr.
     * @param future   Completion handle; wait() returns 0 on success or a errno on failure.
     */
    static void connect(int fd, const sockaddr * addr, socklen_t addrlen, IoFuture * future) noexcept;

    /**
     * Blocking accept: accept a connection on the listening socket @p fd.
     *
     * @param fd          Listening socket to accept on.
     * @param addr        If not null, receives the peer address.
     * @param addrlen     In/out length of @p addr; ignored if @p addr is null.
     * @param flags       accept4() flags applied to the accepted socket (e.g. SOCK_CLOEXEC).
     * @param acceptedFd  If not null, receives the accepted socket fd on success.
     * @return            0 on success, or a errno on failure.
     */
    static int accept(int fd, sockaddr * addr, socklen_t * addrlen, int flags, uint64_t * acceptedFd = nullptr) noexcept
    {
        IoFuture future;
        accept(fd, addr, addrlen, flags, acceptedFd, &future);
        return future.wait();
    }

    /**
     * Async accept. Returns immediately; the caller must wait on @p future
     * for the result.
     *
     * @param fd          Listening socket to accept on.
     * @param addr        If not null, receives the peer address; must remain valid until @p future completes.
     * @param addrlen     In/out length of @p addr; must remain valid until @p future completes; ignored if @p addr is null.
     * @param flags       accept4() flags applied to the accepted socket (e.g. SOCK_CLOEXEC).
     * @param acceptedFd  If not null, receives the accepted socket fd on success.
     * @param future      Completion handle; wait() returns 0 on success or a errno on failure.
     */
    static void accept(int fd, sockaddr * addr, socklen_t * addrlen, int flags, uint64_t * acceptedFd, IoFuture * future) noexcept;

    /**
     * Blocking splice: move up to @p len bytes from @p fdIn to @p fdOut without copying
     * through user space. As with splice(2), at least one descriptor must refer to a pipe.
     * Offsets apply to seekable files; pass -1 for a pipe or a socket.
     *
     * @param fdIn         Source descriptor.
     * @param offsetIn     Byte offset within @p fdIn, or -1 for a pipe or a socket.
     * @param fdOut        Destination descriptor.
     * @param offsetOut    Byte offset within @p fdOut, or -1 for a pipe or a socket.
     * @param len          Maximum number of bytes to move.
     * @param flags        splice(2) flags (e.g. SPLICE_F_MOVE, SPLICE_F_MORE).
     * @param bytesSpliced If not null, receives the number of bytes moved (0 means end of input).
     * @return             0 on success, or a errno on failure.
     */
    static int splice(
        int fdIn, int64_t offsetIn, int fdOut, int64_t offsetOut, uint64_t len, uint32_t flags, uint64_t * bytesSpliced = nullptr) noexcept
    {
        IoFuture future;
        splice(fdIn, offsetIn, fdOut, offsetOut, len, flags, bytesSpliced, &future);
        return future.wait();
    }

    /**
     * Async splice. Returns immediately; the caller must wait on @p future for the result.
     * See the blocking overload for the parameter meanings.
     *
     * @param future Completion handle; wait() returns 0 on success or a errno on failure.
     */
    static void splice(
        int fdIn,
        int64_t offsetIn,
        int fdOut,
        int64_t offsetOut,
        uint64_t len,
        uint32_t flags,
        uint64_t * bytesSpliced,
        IoFuture * future) noexcept;

    /**
     * Completion handle for an async sleep submitted via sleep().
     */
    class SleepFuture : public FiberFuture
    {
    public:
        /**
         * Request cancellation of the pending sleep.
         * Returns immediately; the future will complete with ECANCELED
         * (or with 0 if the sleep expired before cancellation was processed).
         */
        void cancel() noexcept { FiberScheduler::cancelSleep(this); }

    private:
        friend class FiberScheduler;

        static constexpr uint32_t IN_TABLE = 1 << 0;
        static constexpr uint32_t CANCELLED = 1 << 1;

        StackEntry stackEntry;
        TreeEntry treeEntry;
        uint64_t deadlineCycles = 0;
        uint16_t processorNumber = kInvalidProcessorNumber;
        std::atomic<uint32_t> state{};
    };

    /**
     * Blocking sleep: suspend the calling fiber for at least @p nanoseconds.
     */
    static void sleep(uint64_t nanoseconds) noexcept
    {
        SleepFuture future;
        sleep(nanoseconds, &future);
        future.wait();
    }

    /**
     * Async sleep. Returns immediately; the caller must wait on @p future
     * for the result. The future completes with 0 on normal expiry or
     * ECANCELED if future->cancel() is called before the deadline.
     *
     * @param nanoseconds  Minimum sleep duration.
     * @param future       Completion handle.
     */
    static void sleep(uint64_t nanoseconds, SleepFuture * future) noexcept;

    /**
     * Return latency percentiles for the given event kind and fiber category,
     * aggregated across all per-CPU profilers.
     * @param kind      Profile event kind.
     * @param category  Fiber category (FiberId::category).
     */
    static LatencyReport reportLatency(ProfileEventKind kind, uint8_t category) noexcept;

private:
    struct SchedulerState;
    struct ProcessorState;
    struct ProxyFiberSlot;
    struct CpuTimer;

    struct CompareDeadline
    {
        bool operator()(const SleepFuture & l, const SleepFuture & r) const noexcept { return l.deadlineCycles < r.deadlineCycles; }
    };

    using SleepStack = LockFreeStack<SleepFuture, &SleepFuture::stackEntry>;
    using SleepTree = Tree<SleepFuture, &SleepFuture::treeEntry, CompareDeadline, true /* AllowDuplicates */>;

    struct StealCandidate
    {
        uint16_t processorNumber;
        uint64_t costCycles;
    };

    struct CompareStealCost
    {
        bool operator()(const StealCandidate & l, const StealCandidate & r) const noexcept
        {
            if (l.costCycles != r.costCycles)
            {
                return l.costCycles < r.costCycles;
            }
            return l.processorNumber < r.processorNumber;
        }
    };

    //
    // Helpers.
    //

    template <typename T>
    static void destroyParameters(void * p) noexcept
    {
        std::destroy_at(static_cast<T *>(p));
    }

    /** Calls fiberMain with the parameter type it was declared with. */
    template <typename T>
    static int invokeFiberMain(FiberMain * fiberMain, void * parameters) noexcept
    {
        return reinterpret_cast<int (*)(T *) noexcept>(fiberMain)(static_cast<T *>(parameters));
    }

    static ProcessorState * currentProcessor() noexcept;
    static void buildStealCandidates() noexcept;
    static Fiber * allocateFiber(
        FiberMain * fiberMain,
        FiberMainInvoker * fiberMainInvoker,
        FiberParametersDtor * parametersDtor,
        uint8_t category,
        FiberFuture * future) noexcept;
    static void freeFiber(Fiber * fiber) noexcept;
    static void destroyFiberSpecific(Fiber * fiber) noexcept;
    static ProcessorState * enqueueReady(ProcessorState * processor, Fiber * fiber) noexcept;
    static void yieldSuspendCallback(Fiber * fiber, void * context) noexcept;
    static void enterThreadModeSuspendCallback(Fiber * fiber, void * context) noexcept;
    static void exitThreadModeSuspendCallback(Fiber * fiber, void * context) noexcept;
    template <typename Setup>
    static void enqueueIo(IoFuture * future, Setup && setup) noexcept;
    static void cancelIo(IoFuture * future) noexcept;
    static void cancelSleep(SleepFuture * future) noexcept;
    static void runScheduler(ProcessorState * processor) noexcept;
    static void * schedulerThreadMain(void * processor) noexcept;
    static bool runServiceLoop(ProcessorState * processor, uint64_t waitNs, CpuTimer * timer) noexcept;
    static bool runStealLoop(ProcessorState * processor, uint64_t idleSinceCycles, CpuTimer * timer) noexcept;
    static bool parkProcessor(ProcessorState * processor, uint64_t waitNs, bool deadlineBounded, CpuTimer * timer) noexcept;
    static bool startProcessor(ProcessorState * producer, uint16_t prefixCount, uint64_t nowCycles) noexcept;
    static bool sweepBacklog(ProcessorState * processor) noexcept;
    static void adjustPrefix(ProcessorState * processor, uint64_t nowCycles) noexcept;
    static void adjustPrefixSlow(ProcessorState * processor, uint64_t nowCycles, uint16_t prefixCount) noexcept;
    static void growPrefix(ProcessorState * producer, ProcessorState * target) noexcept;
    static void growPrefixSlow(ProcessorState * producer, ProcessorState * target, uint16_t prefixCount) noexcept;
    static bool handleReadyQueue(ProcessorState * processor, CpuTimer * timer) noexcept;
    static bool handleCompletionQueue(ProcessorState * processor) noexcept;
    static bool handleCompletionQueueSlow(ProcessorState * processor) noexcept;
    static bool handleSleepQueue(ProcessorState * processor) noexcept;
    static void handleSleepQueueSlow(ProcessorState * processor, SleepFuture * sleepFuture) noexcept;
    static bool handleCancelQueue(ProcessorState * processor) noexcept;
    static void handleCancelQueueSlow(ProcessorState * processor, SleepFuture * cancelEntry) noexcept;
    static bool handleExpiredWaiters(ProcessorState * processor) noexcept;
    static void handleExpiredWaitersSlow(ProcessorState * processor, SleepFuture * sleepFuture, uint64_t nowCycles) noexcept;
    static void runFiber(Fiber * fiber, CpuTimer * timer) noexcept;
    /** Record a profile event into the profiler of the calling scheduler thread; any other thread drops it. */
    static void profileEvent(ProfileEventKind kind, uint8_t category, uint64_t durationCycles) noexcept;
    static void runThreadWorker(uint16_t workerNumber) noexcept;
    static void * workerThreadMain(void * workerIndex) noexcept;

    //
    // State.
    //

    static Options options;
    static SchedulerState * scheduler;
    static std::atomic<uint32_t> fiberSpecificKeyCount;
    static FiberSpecificDtor * fiberSpecificDtors[FIBER_SPECIFIC_KEY_COUNT];
};

} // namespace silk
