# Utility Library

All utilities live in `src/util/`. They are used by the fiber scheduler and its synchronization primitives but have no dependency on them.

---

## Platform (`platform.h`)

Cross-platform constants and thin OS wrappers.

| Symbol | Description |
|---|---|
| `UNUSED(x)` | Suppresses unused-variable warnings via `(void)(x)` |
| `PAGE_SIZE` | System page size (4096 bytes) |
| `CACHELINE_SIZE` | Cache line size (64 bytes) |
| `getProcessorCount()` | Highest possible CPU id plus one (`/sys/devices/system/cpu/possible`), covering offline and sparse CPU ids so a raw CPU id indexes per-CPU state in bounds |
| `getCurrentProcessor()` | Index of the CPU the calling thread is on (`sched_getcpu`) |
| `schedYield()` | Yield the calling thread's timeslice (`sched_yield`) |
| `cpuPause()` | CPU pause hint for spin loops |
| `getTimeNanoseconds()` | Monotonic clock in nanoseconds (`CLOCK_MONOTONIC`) |

**`cpuPause()`** emits `PAUSE` on x86-64 and `ISB` on aarch64. `ISB` is used instead of `YIELD` because `YIELD` is a NOP on non-SMT Graviton cores, providing no backoff. `ISB` flushes the pipeline and takes ~13 ns, equivalent to x86 `PAUSE`.

**Prefer `Tsc::getCycles()` over `getTimeNanoseconds()`** for hot-path timing. `getTimeNanoseconds()` calls `clock_gettime` (a syscall on some kernels); `Tsc` is a single instruction with no syscall overhead.

---

## TSC (`tsc.h`)

Reads the CPU timestamp counter and converts between cycles and nanoseconds. Frequency is detected once at startup and cached; conversions use fixed-point multiply-shift (`cycles * fp >> 20`) with no division.

```cpp
uint64_t start = Tsc::getCycles();
// ... work ...
uint64_t elapsed = Tsc::cyclesToNanoseconds(Tsc::getCycles() - start);

uint64_t deadline = Tsc::getCycles() + Tsc::nanosecondsToCycles(1'000'000); // 1 ms
```

**`getCycles()`** is `rdtsc` on x86-64 and `cntvct_el0` on aarch64. No serializing barrier is issued; instruction reordering is not a concern for deadline calculation. For precise interval measurement, bracket the reads with `lfence`.

**Frequency detection** (x86-64, in order):
1. KVM hypervisor leaf `0x40000010` EAX (kHz) -- AWS Nitro, GCP
2. CPUID leaf `0x15` TSC/crystal ratio (bare metal, Azure Hyper-V)
3. CPUID leaf `0x16` base frequency in MHz (fallback)

On aarch64, frequency comes from `cntfrq_el0`.

**Invariant TSC** is expected on x86-64: silk reads the counter on one core and compares it on another (sleep deadlines, work-stealing budgets), so the TSC should tick at a constant rate and stay synchronized across cores. `initialize()` checks CPUID leaf `0x80000007` EDX[8]. Some virtualized hosts (notably KVM guests without `nonstop_tsc`) do not advertise the bit even though `rdtsc` is usable, so a missing bit logs a warning and continues, falling back to `CLOCK_MONOTONIC` frequency calibration rather than aborting. Cross-core timing may be unreliable in that case.

---

## Spin Utilities (`spinlock.h`)

**`spinWait(pred, count = 64)`** -- spins up to `count` iterations calling `cpuPause()` and checking `pred` after each. Returns `true` if `pred` returned `true`, `false` if the limit was exhausted. Default 64 iterations covers ~2 us on Skylake, roughly one OS context-switch latency.

**`SpinLock`** -- test-and-set spinlock with two-phase backoff: spin with `cpuPause()` for `SPIN_COUNT` iterations, then fall back to `schedYield()` and repeat. Conforms to `BasicLockable`. Used where fiber-aware suspension is not available (e.g. inside `MemoryPool`).

---

## LockFreeStack (`stack.h`)

Lock-free intrusive LIFO stack. ABA-safe via 128-bit tagged pointer (`CMPXCHG16B` on x86-64, `CASP LSE` on aarch64).

`TaggedPtr<T>` (`stack.h`) is that pointer-and-tag pair; `LockFreeStack` and `Queue` share it.

Objects must embed a `StackEntry` member. The typed wrapper takes a member pointer at compile time and handles object/entry conversion.

```cpp
struct MyNode {
    StackEntry stackEntry;
    int value;
};

LockFreeStack<MyNode, &MyNode::stackEntry> stack;
stack.push(&node);
MyNode * node = stack.pop();       // nullptr if empty
MyNode * list = stack.popAll();    // atomically drain entire stack
while (list) {
    MyNode * next = LockFreeStack<MyNode, &MyNode::stackEntry>::next(list);
    // process list ...
    list = next;
}
```

`popAll()` detaches the entire chain atomically. Iteration uses the static `next()` helper to follow `stackEntry.next` pointers.

---

## ShardedStack (`sharded-stack.h`)

Per-CPU intrusive LIFO stack backed by restartable sequences (rseq). The fast path (push/pop when the per-CPU list is non-empty/non-full) executes zero atomic instructions. The kernel aborts and restarts the rseq critical section on preemption or migration, so plain loads/stores suffice for per-CPU state. The slow path transfers a full batch to/from a global pool via a single 128-bit CAS, amortizing its cost over `batchSize` operations.

Objects must embed a `StackEntry` member; the typed wrapper `ShardedStack` takes a member pointer as a template argument.

```cpp
struct MyNode {
    StackEntry stackEntry;
    int value;
};

ShardedStack<MyNode, &MyNode::stackEntry> stack(/*batchSize=*/64);
stack.push(&node);
MyNode * node = stack.pop(); // nullptr if empty
stack.flush();               // move per-CPU buffers to the global pool
```

**Performance** (`ShardedStackBench/PushPop`, release build, 32-CPU Intel Xeon Platinum 8488C):

| threads | ShardedStack ns/op | LockFreeStack ns/op | speedup |
|---|---|---|---|
| 1 | 4.57 | 26.9 | 5.9x |
| 2 | 4.61 | 630 | 137x |
| 4 | 4.67 | 1039 | 222x |
| 8 | 4.98 | 2369 | 476x |
| 16 | 5.53 | 6092 | 1101x |
| 32 | 10.7 | 22123 | 2068x |

`ShardedStack` stays below 6 ns up to 16 threads; `LockFreeStack` degrades rapidly because every operation issues a `CMPXCHG16B` that bounces the cache line across all contending CPUs.

---

## Queue (`queue.h`)

Lock-free MPMC FIFO queue (Michael & Scott algorithm). Not intrusive -- nodes are allocated from a shared `MemoryPool<QueueNode>` and store a `void*` value.

```cpp
Queue<MyObject> queue;
queue.enqueue(&obj);
MyObject * obj = queue.dequeue(); // nullptr if empty
```

`empty()` is a relaxed check and may transiently return `true` during a concurrent enqueue. Use it as a hint only.

**Node reuse.** `head`, `tail` and each node's `next` are `TaggedPtr`s, as in the paper's counted pointers. Every link increments the tag of `next`, and the reset of a reused node keeps it, so an enqueue that read `next` before the node was reused fails its CAS.

---

## BoundedQueue (`bounded-queue.h`)

Bounded lock-free MPMC FIFO queue (Dmitry Vyukov sequence-number algorithm). Capacity is fixed at construction and must be a power of two. Slots are heap-allocated once; no per-operation allocation.

```cpp
BoundedQueue<Fiber *> readyQueue(1024);
bool ok = readyQueue.enqueue(fiber); // false if full
Fiber * fiber;
bool ok = readyQueue.dequeue(&fiber); // false if empty
```

Slots are cache-line aligned to prevent false sharing between the enqueue and dequeue positions. Used for the per-CPU ready queue in the fiber scheduler.

`close` refuses every later enqueue in the reservation word itself, so an enqueue either reserves its slot before the close or fails, and it returns once every slot reserved before it carries its value. `FiberBlockingQueue::teardown` closes before it stops. `dequeue` reads `stopped` before it tries the queue, so a dequeue after a `stopped` read sees every slot the close waited for. Thus every enqueue that succeeded drains before `dequeue` reports the queue closed. A stop also ends a waiting `dequeue` with `ECANCELED` and makes every later `post` a no-op, so `dequeue` treats that `ECANCELED` as a signal for one more pass, not as the end.

---

## Tree (`tree.h`)

Intrusive red-black tree wrapping `boost::intrusive::set` / `multiset`. All operations are O(log n).

Objects must embed a `TreeEntry` member (`boost::intrusive::set_member_hook<>`). Template parameters: element type, member pointer to hook, comparator, `AllowDuplicates` (defaults to `false`).

```cpp
struct Task {
    TreeEntry treeEntry;
    uint64_t deadline;
};

struct DeadlineCompare {
    bool operator()(const Task & a, const Task & b) const { return a.deadline < b.deadline; }
};

Tree<Task, &Task::treeEntry, DeadlineCompare> tree;
tree.insert(&task);
Task * earliest = tree.min();
tree.remove(earliest);
```

`insert()` returns `nullptr` on success; for unique trees it returns the existing element if the key is already present. `remove()` returns the in-order successor, or `nullptr` if none. Used for sleep deadline ordering in the fiber scheduler and for the ordered waiter tree in `FiberSequencer`.

**Keyed search**: `find(key, compare)` searches by a key that is not an element, with a comparator that orders a key and an element both ways. On a unique tree, `findForInsert(key, compare, &position)` returns the match or fills an `InsertPosition`, and `insertAt(object, position)` links the new element there with no second descent; the tree must not change in between.

---

## List (`list.h`)

Intrusive doubly linked list wrapping `boost::intrusive::list`. Objects embed a `ListEntry` member; every operation is O(1). `push_back`, `push_front`, `pop_front`, `pop_back` and `remove` change it, `next` and `prev` walk it, and `insert_before(position, object)` links an object just ahead of an element already in the list.

---

## Memory (`memory.h`)

`makeUnique<T>(args...)` builds a `std::unique_ptr<T>` with `new (std::nothrow)` and returns null on `ENOMEM`; the caller checks the pointer. It requires `std::is_nothrow_constructible_v<T, Args...>`, so a type whose constructor can throw does not compile. `makeArray<T>(count)` value-initializes the elements, as `std::make_unique<T[]>` does. `makeArrayForOverwrite<T>(count)` default-initializes them, as `std::make_unique_for_overwrite` does, for a buffer the caller writes before it reads. Both require `std::is_nothrow_default_constructible_v<T>`. `List` and `Tree` declare `noexcept` default constructors, so the types that embed them pass these checks.

---

## MemoryPool (`memory-pool.h`)

Lock-free per-CPU memory pool. Objects are allocated in 4-page chunks; freed objects go onto a per-CPU free list and are reused before a new chunk is allocated.

Objects must embed a `StackEntry` member. Pass a pointer-to-member as the second template argument to the typed wrapper.

```cpp
struct MyNode {
    StackEntry stackEntry;
    int value;
};

MemoryPool<MyNode, &MyNode::stackEntry> pool;
MyNode * node = pool.allocate(); // nullptr if OOM
pool.deallocate(node);
```

**Per-CPU design** -- the free list is a `ShardedStack`: each CPU holds a local linked list updated via rseq critical sections (zero atomic instructions on the fast path). When the list fills or empties, a batch is transferred to/from a global pool via a single 128-bit CAS. Allocation and deallocation stay local to one CPU with no contention on the fast path.

Objects are constructed once (via placement new) when first carved from a chunk, and destroyed (via `std::destroy_at`) when the pool is torn down.

---

## CPU Topology (`cpu.h`)

Reads CPU topology from sysfs and computes steal cost between two CPUs. Used by the work-stealing scheduler to order steal candidates.

```cpp
std::vector<CpuTopology> topologies(processorCount);
readCpuTopologies(topologies.data(), processorCount);
uint64_t cost = topologyCostCycles(topologies[a], topologies[b]);
```

**`readCpuTopologies()`** reads from:
- `/sys/devices/system/cpu/cpuN/topology/physical_package_id`
- `/sys/devices/system/cpu/cpuN/topology/core_id`
- `/sys/devices/system/node/nodeN/cpulist` (NUMA node membership)

Fields are left as `UINT32_MAX` for CPUs whose sysfs entries are absent (containers, some VMs).

**`topologyCostCycles()`** returns estimated steal cost in TSC cycles:

| Relationship | Cost |
|---|---|
| HT sibling (same package, same core) | ~1 us |
| Same NUMA node | ~50 us |
| Cross-NUMA (or unknown topology) | ~500 us |

---

## Assert (`assert.h`)

`ASSERT(condition[, message])` -- evaluates `condition` and, if false, prints a symbolized stack trace (via libbacktrace), the failed condition, file, line, and optional formatted message, then calls `abort()`. The condition string and location are captured at the call site; the optional message supports `std::format`-style arguments.

```cpp
ASSERT(ptr != nullptr);
ASSERT(index < size, "index {} out of range [0, {})", index, size);
```

---

## Crash Dumper (`crash-dumper.h`)

**`installCrashDumper(dumpSignal, exitCode)`** installs hang and crash diagnosis. It forks a dumper process while the process is single-threaded, so call it first in `main`, before `silk::initialize`. On a crash signal (`SIGSEGV`, `SIGABRT`, `SIGBUS`, `SIGFPE`, `SIGILL`) or on `dumpSignal`, the handler wakes the dumper and waits. The dumper attaches gdb, which sources `crash-dumper.py` and writes the backtrace of every OS thread, the fiber list and the scheduler state to the output of the process. Then the process dies of the original signal (crash) or exits with `exitCode` (hang).

**Dump timeout**: the dumper kills a gdb that does not finish the dump in 300 s, so a stalled gdb cannot keep the process alive. When the environment variable `SILK_CRASH_DUMP_TIMEOUT_SECONDS` is set, gdb gets that number of seconds. The default is enough for a core of about 150 GB on an NVMe SSD at 0.5 GB/s; set a longer time for a larger core or a slower disk. The dumper frames the dump with the lines `===== crash-dumper: dumping process state via gdb (with <N> seconds timeout) BEGIN =====` and `... END =====`, and writes `crash-dumper: gdb did not finish the dump in <N> seconds` before the END line when it kills gdb; a dump without the END line was cut off by the end of the process.

**Concurrent crashes**: the first thread that enters the handler owns the dump. A crash signal or `dumpSignal` on a different thread waits in the handler until the owner ends the process, so the dump is always complete. A second crash signal on the owner abandons the dump and takes the default action.

**Core file**: when the environment variable `SILK_CRASH_CORE_DIR` is set, gdb writes `core.<pid>` into that directory with `generate-core-file` after the dumps, so a slow core write cannot cost the text dump. This needs no root, no `ulimit -c` and no `core_pattern` change. The dumper process inherits the environment at `installCrashDumper`, so set this variable and `SILK_CRASH_DUMP_TIMEOUT_SECONDS` before the process starts. Do not set it for an ASan, MSan or TSan build: gdb writes the terabytes of sanitizer shadow memory into the core, and the write does not end before the test timeout.

---

## Tracer (`trace.h`)

An in-memory event tracer with one ring of 32-byte records per thread, so a probe takes no lock: a disabled probe is a load and a branch, an enabled one about 13 ns. Events are declared once per provider with typed, named arguments, and the readout tools decode them from the schema in the dump. The design, the scheduler events and the readout are in `docs/trace.md`.

## Logger (`logger.h`)

Thread-safe structured logger with a global level filter. Use the macros:

```cpp
LOG_DEBUG("fiber {} scheduled on cpu {}", fiberId, cpu);
LOG_INFO("scheduler started with {} CPUs", count);
LOG_WARN("io_uring submission queue full");
LOG_ERROR("failed to allocate fiber stack: {}", strerror(errno));
```

The level check is inlined at the call site so disabled levels have no formatting overhead. Default level is `INFO`. Change it with `Logger::setLevel(LogLevel::DEBUG)`.

---

## Sanitizer Support (`sanitizers.h`)

Macros that expand to sanitizer runtime calls when the build is instrumented, and to no-ops otherwise.

| Macro | Purpose |
|---|---|
| `TSAN_FIBER_CREATE()` | Register a new fiber with TSan |
| `TSAN_FIBER_SWITCH(fiber)` | Notify TSan of a context switch |
| `TSAN_FIBER_DESTROY(fiber)` | Deregister a fiber from TSan |
| `TSAN_ACQUIRE(addr)` / `TSAN_RELEASE(addr)` | Synthesize happens-before edges |
| `TSAN_IGNORE_BEGIN()` / `TSAN_IGNORE_END()` | Suppress TSan reports for a region |

These are called by the fiber scheduler around every `fcontext_t` switch so that TSan correctly tracks happens-before across fiber boundaries. Without them, TSan would report false positives for every access to fiber-local state.
