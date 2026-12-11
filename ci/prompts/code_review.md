# Silk code-review guidance

Project-specific guidance for the `praktika review` job. This is appended to the
fixed review protocol; keep it focused on what a generic reviewer would not know
about this repository.

## What this repo is
Silk is a cooperative fiber scheduler for Linux: per-CPU scheduler threads
pinned to cores, io_uring-based async IO, topology-aware work stealing, and
fiber synchronization primitives (futures, events, mutexes, futexes, sequencers,
multi-locks), plus a utility library (lock-free structures, memory pools, TSC
timing, perf counters, a BPF profiler, and gdb / crash-dump tooling). It is C++
and performance is a correctness requirement. The design docs under `docs/` are
the source of truth.

## Verdict
- An issue is a defect the PR introduces, or one it claims to fix and does not:
  the code can return a wrong result, corrupt memory, crash, hang, leak, race,
  or allocate, lock, or make a syscall on a steady-state hot path. Confirm it in
  the code at the PR head, and give its failure scenario: the inputs or the
  interleaving, and the wrong outcome.
- The verdict counts every issue still present in the code, also one that an
  open thread of yours already raises.
- A nit is a broken project rule or a clarity problem that cannot cause wrong
  behavior. Start its comment with "Nit:".
- A defect that the base code has too, and that the PR does not claim to fix, is
  pre-existing: list it in the summary under "Pre-existing", one line each, with
  no inline comment. It does not set the verdict.
- A serious risk you cannot confirm is not an issue: name it in the summary as an
  open question, with what would prove the code correct.

## How to review
- **Contract**: derive what the PR promises from its title, body, tests, and the
  design docs it touches. For a fix, walk the input that triggers the bug, and
  its variants (another order, another subset, another interleaving), through
  every statement of the functions the diff touches, unchanged lines included.
  Open each callee the input reaches; its name does not tell you what it does.
- **Impacted surface**: follow a changed invariant through the unchanged callers
  and callees, and through the sibling paths of the same operation: the fiber
  and the plain-thread (proxy fiber) path of a `FiberScheduler` API, the
  synchronous (`future = nullptr`) and the future form of an async-capable call,
  the primitives built on a changed one (`FiberEvent`, `FairFiberMutex` and
  `FiberSemaphore` on `FiberSequencer`, `FiberBlockingQueue` on `FiberFutex`),
  and the gdb commands under `src/gdb/`, which read scheduler fields by name.
- **Concrete traces**: trace suspicious code with a minimal input or
  interleaving, step by step. For a lock-free path, write out the store-buffer
  interleaving: TSan cannot see a missing fence. "Safe in practice" is not a
  proof: report it, or name the test that would prove it.
- **Completeness**: a reported defect is the best predictor of another one next
  to it. After a finding, check its whole class: every primitive that mirrors the
  same protocol, every exit of the same function, and whether a check runs on
  every path before anything is derived from what it guards.
- **Tool budget**: issue several `grep_repo` and `read_file` calls in one turn.

## Project rules
Read `.claude/CLAUDE.md` before you review, and the design doc under `docs/` of
each component the diff touches. A broken rule is a nit, or an issue when the
break causes wrong behavior.

These follow from the rules; do not report them:
- A missing null check on an internal parameter: internal callers are trusted.
- A missing check in a caller that the callee already enforces.
- A missing error path for a race that the stated invariant excludes.
- A missing `static_cast` on an integer narrowing: narrowing is implicit.

## What to prioritise
- **Concurrency correctness**: this is the heart of the project. Flag data
  races, missing or wrong memory ordering, ABA hazards, and lifetime bugs in the
  lock-free fast paths (sharded-stack, memory-pool, the queues, rseq sequences).
  `compare_exchange` must be the weak form. A fiber must never extend its 64 KiB
  stack. One async call followed by its wait breaks a rule: make the call with
  `future = nullptr`, and go async only to fire many calls. The fences in `FiberSequencer`, the mutex, and the stacks
  each record a fixed bug: code that mirrors one of these protocols carries
  every fence and its pairing comment, or proves the omission safe.
- **Publication**: another fiber or thread must not reach an object before all of
  its fields are set. A lock-free publish is a release store that an acquire load
  pairs.
- **Futures and events**: a `FiberFuture` has one setter and one waiter, and is
  reset only by its one owner with no concurrent observer. State that several
  fibers set, wait on, or observe is a `FiberEvent`.
- **Stop and lifetime**: `stop` is cancel-and-join: queued work completes with
  `ECANCELED`, and `stop` waits for it. Each object a spawned fiber or an async
  IO uses must outlive its join on every exit, an error return after the spawn
  included. Every input of a future-form call stays valid until the future
  completes. Every pool and every static that owns heap memory pairs
  `initialize` with `destroy`; nothing is leaked on purpose.
- **Performance regressions on hot paths**: no allocations, no std containers or
  strings, no exceptions in library code. Steady-state memory comes from pools
  and preallocated per-CPU state. Flag anything that allocates, locks, or
  syscalls on a steady-state scheduling path.
- **Error handling**: the model is errno-only (`noexcept` + `int` returns, no
  exceptions, no Result<T>). After a failing syscall, errno must be captured
  immediately before any call that could clobber it. Errors propagate through the
  error macros (`SILK_RETURN_ERROR`, `SILK_CHECK_*`, `SILK_PUSH_ERROR`) and a
  trailing `silk::Error *`; a bare errno stays bare. An allocation outside
  one-time initialization (`initialize` and the constructors it runs) is
  `new (std::nothrow)` with a failure path; a fiber spawn in a test, or a
  first-use allocation on a path with no failure return, may assert instead.

## What to skip
- Formatting and lint: the Formatting job checks them.
- Speculative refactors unrelated to the diff, and changes to the lock-free fast
  paths beyond the diff's explicit scope.

## Style
- Each issue, inline and in the summary: one sentence on what a user or operator
  sees, then the inputs or the interleaving that reach it, then the cause. An
  inline comment is self-contained, because the author may read only it.
- Report every issue you confirm; do not drop one to keep the review short.
- Keep each nit to one or two sentences.
