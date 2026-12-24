# Tracer

The tracer records scheduler and application events into memory at nanosecond cost, for scheduler development and performance research: every step of every fiber and every scheduler decision with its inputs, cheap enough to leave on during a benchmark without changing its result. The code is `include/silk/util/trace.h`, `src/util/trace.cpp` and the scheduler events in `src/fibers/trace-events.h`.

## Model

**One ring per thread.** Each thread that emits an event writes into its own ring of 32-byte slots, so a probe takes no lock and no atomic read-modify-write. A scheduler thread is pinned, so its ring is the ring of its processor. A steal helper that runs the service loop of a victim writes into its own ring and names the victim in the event arguments. Rings always overwrite the oldest slots.

**Groups and events.** Every event belongs to one group bit of `Tracer::getGroups`. A probe whose group is off is one relaxed load of the group mask and a branch; its arguments are not evaluated. By default no group is on (`FiberScheduler::Options::traceGroups` is zero), and a ring holds only the `ThreadAttach` record of each owner. `Tracer::setGroups`, `enableGroups` and `disableGroups` change the mask at run time from any thread, `Tracer::parseGroups` turns group names into a mask, and the gdb command `fiber-trace-groups` sets the mask in a live process. Inside an enabled group, `Tracer::setEvents("SpinWait,StealVisit", false, error)` turns single events off; that check costs a second load only when the group is on. Every event starts on at `Tracer::initialize`; `ThreadAttach` cannot be switched off.

**Captures.** `Tracer::startCapture(groups)` enables groups and marks a capture start; the readout ignores the records written before it. `Tracer::stopCapture` disables every group, so the rings keep the capture until a dump. The dump carries the history of the last 256 changes of the group mask and of the event switches, so the readout knows which groups and events covered which time.

**Compiled out.** `./bb configure --no-trace` (CMake `SILK_TRACE=OFF`) compiles every probe to nothing, and `FiberScheduler::initialize` then sets up no tracer at all: no rings, no thread binding.

**Schema in the binary.** A provider declares its events once with `SILK_TRACE_DECLARE_PROVIDER`: a name, a page of 4096 event ids, its groups, and one line per event with typed, named arguments. The macro generates the writer of each event and a static schema table. `Tracer::dump` writes the schemas of all registered providers in front of the rings, and gdb reads the same tables from the process or a core, so the readout tools decode new events without code changes.

## Record

A record is one slot, or two slots for an event with more arguments than one slot holds:

| word | content |
|---|---|
| 0 | TSC cycles at the event |
| 1 | event id (16 bits), CPU the thread ran on (16 bits), 32 bits of small arguments |
| 2, 3 | 64-bit arguments |

The second slot of a two-slot record has the event id `0xFFFF` in word 1 and three more 64-bit argument words in words 0, 2 and 3; a reader that starts inside a wrapped ring skips it. A compile-time layout pass packs the arguments first fit: small arguments (up to 32 bits) share the 32-bit field of word 1, 64-bit arguments take whole words, and an event whose arguments do not fit two slots fails to compile.

Before a record the writer raises the ring's `claimIndex`, after it `writeIndex`. The valid slots of a ring are `[max(writeIndex, claimIndex) - capacity, writeIndex)`: a reader of a live process (`Tracer::dump`), of a stopped process or of a core never takes a slot that a writer is overwriting.

There is no running-fiber field. A ring has one writer, so the fiber that runs at an event is the one between the `FiberRun` and the `FiberSwitchOut` or `FiberStop` around it in the same ring. A `FiberEnqueue` inside the run of fiber W is a wake by W.

## Buffers

`FiberScheduler::initialize` initializes the tracer when `Options::traceSchedulerSlots` is not zero. It reserves one ring per processor (`traceSchedulerSlots`, 32768 slots = 1 MiB by default) and one per thread worker (`traceWorkerSlots`, 4096), plus `traceExternalBuffers` (16) rings of `traceExternalSlots` (4096) for other threads: the main thread and application threads that schedule or wait for fibers. Such a thread takes a ring at its first event and returns it at thread exit; the next owner continues the same ring after a `ThreadAttach` record. When no ring is free, the events of that thread are dropped and `Tracer::getMissingBufferCount` counts the thread. Ring memory is mapped at `initialize`, reported to `Options::accountMemoryMapped` like the fiber stacks, and costs memory only as its owner writes it, on the owner's NUMA node; with every group off a ring holds only the `ThreadAttach` record of each owner. `Tracer::destroy` must run after the last probe and the last dump.

## Timestamps

Records carry raw TSC cycles. The dump carries `Tsc::getFrequency` and two clock anchors, (TSC, `CLOCK_MONOTONIC`, `CLOCK_REALTIME`) at `initialize` and at the dump; the readout converts with them. `SILK_TRACE_AT` takes a TSC value the caller already read, so a probe next to a scheduler `Tsc::getCycles` call does not read the TSC again.

## Scheduler events

| group | events |
|---|---|
| `FIBER` | `FiberCreate` (entry function), `FiberName`, `FiberEnqueue` (home, target, kind), `FiberWakeWhileSuspending`, `FiberRun` (queue), `FiberSwitchOut` (suspend callback), `FiberSuspendCancel`, `FiberSteal` (victim), `FiberStop` (result), `ThreadModeEnter`, `ThreadModeExit` |
| `IO` | `IoEnqueue` (future, processor, opcode, fd), `IoSubmit` (processor, count), `IoComplete` (future, processor, result), `IoCancel` |
| `SYNC` | `SleepStart`, `SleepExpire` |
| `SCHED` | `SpinWait`, `Park` (wait, prefix index, width, kind), `Unpark` (outcome), `Doorbell` (target, kind), `DispatchPass` (dispatched), `StealVisit` (victim, stolen, serviced), `Sweep` (neighbor, hit) |
| `WIDTH` | `WindowVerdict` (window inputs and the verdict), `Grow` (door, started processor), `GrowRefused` (reason), `Shrink` |

**Fiber names.** `FiberCreate` records the entry function of every fiber, so the readout names each fiber after it (for example `Server::connectionFiberMain`) from the symbols of the executable (`--binary`). An application can give a fiber a name of its own, up to 32 characters, at any time: `FiberTrace::setFiberName(fiberId, "listener")` (`<silk/fibers/trace.h>`) records a `FiberName` event, and the last name wins. The readout prints a fiber as `cpu:counter(name)`.

A wake of a fiber that is still in its suspend callback is written by the waker as `FiberWakeWhileSuspending`; the fiber's own scheduler then writes `FiberSuspendCancel` and the `FiberEnqueue`. Processor arguments are typed (`TraceProcessor`), so the readout prints "no processor" only for them. `WindowVerdict` records the inputs of the verdict and its target width; `Park` records the width its kind was decided on.

The suspend reason is the address of the `FiberScheduler::SuspendCallback` in `FiberSwitchOut`; gdb names it, and the dump stores the run-time address of `Tracer::dump` so an offline tool can remove the load offset.

## Application events

An application on top of silk adds its own events the same way silk declares its own, and they record, dump and query together with the scheduler's. Five steps:

**1. Declare a provider once**, in a header of the application: a name, a page of 4096 event ids starting on a multiple of `0x1000` (silk owns pages `0x0000` and `0xF000`), group bits from `Tracer::FIRST_APPLICATION_GROUP` (32) up to 63, and one line per event. Arguments can be integers, `bool`, pointers, enums, `FiberId` (include `<silk/fibers/trace.h>`), and short text as `TraceText` parts of 8 characters (`makeTraceText(text, part)`; parts named `base0`, `base1`, ... read back as one string `base`).

```cpp
#include <silk/fibers/trace.h>

SILK_TRACE_ENUM(RequestKind, READ, WRITE)

#define APP_TRACE_GROUPS(GROUP) GROUP(REQUEST, 32)
#define APP_TRACE_EVENTS(EVENT) \
    EVENT(RequestStart, REQUEST, (uint64_t, RequestKind), ("request", "kind")) \
    EVENT(RequestDone,  REQUEST, (uint64_t, uint32_t, silk::FiberId), ("request", "bytes", "owner"))
SILK_TRACE_DECLARE_PROVIDER(App, 0x1000, APP_TRACE_GROUPS, APP_TRACE_EVENTS)
```

An enum gets its names in the dump in one of two ways. `SILK_TRACE_ENUM(RequestKind, READ, WRITE)` declares a new enum, as in the example above; its enumerators take no explicit values. An enum the application already has, such as `app::Priority`, gets a specialization of `silk::TraceEnum` with its names, indexed by value from zero:

```cpp
template <>
struct silk::TraceEnum<app::Priority>
{
    static constexpr const char * NAMES[] = {"LOW", "HIGH"};
};
```

The tracer's ring and packing types live in `silk::detail` and are not part of the interface.

**2. Register it**, at any time and in any order with `FiberScheduler::initialize`. The provider and its strings must live as long as the process. It is an error (`EEXIST`) if another provider uses the id page, a group bit or a group name, and `EINVAL` if the page is misaligned or one of silk's, a bit is out of range, or a name is not an identifier or is one of silk's (`Scheduler`, `Trace`, the groups `FIBER`, `IO`, `SYNC`, `SCHED`, `WIDTH`, `TRACE`), whether or not silk's providers registered yet:

```cpp
int r = silk::Tracer::registerProvider(&App::provider, &error);
```

**3. Enable groups by name**, for example from a command-line flag. Names resolve against every registered provider, silk's included:

```cpp
uint64_t mask;
r = silk::Tracer::parseGroups("request,fiber,width", &mask, &error);
if (!r)
{
    silk::Tracer::enableGroups(mask);   // setGroups replaces the mask, disableGroups removes groups
}
```

**4. Emit events.** A probe whose group is off costs a load and a branch, and its arguments are not evaluated:

```cpp
SILK_TRACE(App, RequestStart, requestId, RequestKind::READ);
silk::FiberTrace::setFiberName(silk::FiberScheduler::getCurrentFiberId(), "request-loop");
```

The record has no fiber field: the readout knows which fiber ran, because the record sits in the same ring between that fiber's `FiberRun` and `FiberSwitchOut`.

**5. Dump and query.** `silk::Tracer::dump("run.trace", &error)` writes everything, the application's schema included. Then `./bb trace index run.trace` gives the view `ev_app_request_start` with columns `request` and `kind`, and its `actor_run_id` joins the fiber run that emitted it:

```sql
SELECT f.label AS fiber, r.exec_cpu, count(*) AS requests
FROM ev_app_request_start a JOIN fiber_run r ON r.run_id = a.actor_run_id JOIN fiber f USING(fiber_id)
GROUP BY f.fiber_id, r.exec_cpu ORDER BY requests DESC;
```

## Readout

- `Tracer::dump(fd, error)` writes the schemas and every ring; it is safe while other threads emit events, and it drops the slots that were overwritten during the copy.
- gdb (`src/gdb/fiber.py`): `fiber-dump-trace [--last N] [--cpu C] [--fiber CPU:COUNTER]` prints the newest records merged by time, with suspend callbacks and entry functions named and fibers labeled with their names; `fiber-trace-save PATH` writes a dump from a live process or a core (its snapshot is the newest committed record); `fiber-trace-groups [MASK]` shows or sets the mask; a mask set from gdb is validated, enters the history stamped with the process's TSC (read through a call into it, or after the newest record and history entry when the call fails), and needs a live process with every thread stopped and the provider lock free. A save from a binary without the switch history has unknown event coverage.
- Every reader takes the slots of each ring in write order and the owner of each record from the ring's `ThreadAttach` records, drops the records before a capture start, treats coverage as unknown after the moment the dump copied its providers, switches and history in one locked step (the `snapshot` line), and validates the file: a truncated dump, a bad header or a two-slot record without its continuation is reported, not decoded.
- `./bb trace show DUMP` prints a timeline, `./bb trace stats DUMP` prints the standard analyses (event rates; ready-to-run, run slice, suspended and IO latency; steals and CPU changes; dispatch pass depth; ready queue length at dequeue, an estimate; width verdicts and changes), and `./bb trace perfetto DUMP` writes a Perfetto trace (`CLOCK_MONOTONIC` timestamps) with a track per thread owner and per fiber, flows from enqueue to run and from IO enqueue to completion for `ok` facts, and a width counter. Each track is in time order; the filters select single runs and waits, and slices are clipped to `--begin`/`--end`. A fiber still queued at the end of the dump is ready up to the snapshot, and a `PROXY` wake is an instant. `stats`, `perfetto` and `index` share one reconstruction of runs, passes, waits, parks and IO operations, made on the whole dump; `show` only decodes and filters records. The `--fiber`, `--cpu`, `--event`, `--begin` and `--end` filters apply to its result. `--binary` names the suspend callbacks and entry functions from the symbols of the executable that wrote the dump.
- `./bb trace index DUMP [--output DB] [--binary PATH]` builds a SQLite database, the query interface for agents and scripts; `./bb trace schema DB [TABLE]` describes it, `./bb trace sql DB 'QUERY'` runs a read-only query and prints TSV, and `./bb trace report DB [NAME] [--show-sql] [--fiber CPU:COUNTER]` lists or runs the stored queries. See below.
- `./bb simulator CONFIG --trace GROUPS --trace-out PATH` and `./bb -b release net-perf --trace GROUPS --trace-out PATH [--trace-slots N]` record a run and dump it at exit (`--trace-slots` sizes the scheduler rings); `GROUPS` is what `Tracer::parseGroups` takes: `all`, or group names such as `fiber,io,sync,sched,width`.

## SQLite index

The index is built once per dump and answers questions with plain SQL; it needs only Python's `sqlite3`. It has three layers, and all of them describe themselves in the database: the `doc` table holds the grain of every derived table and the meaning of its columns, `recipe` holds the stored queries.

**Records.** `event` has one row per record: `eid` (the position in TSC, ring, slot order), `cycles`, `ring_id`, `slot` (order by `ring_id, slot` for the exact sequence of one ring: TSC values of different CPUs are not ordered exactly and can step back inside a ring), `epoch_id` (the owning thread, from `ring_epoch`), `type_id`, `ts_ns` (since the first record), `cpu`, and `actor_run_id`, the fiber run during which the record was written in its ring (NULL also where that run is unknown). Every event type of every provider in the dump gets a typed view `ev_<provider>_<event>` with one column per argument: enums as names, fibers as the 64-bit id plus a `_label` column, pointers plus a `_hex` column, processors as NULL for none, text parts joined. An application's events appear without code changes; a record whose id is in no schema keeps its id and gets no view. A view column that would collide with an `event` column (`eid`, `cpu`, ...) gets an `arg_` prefix, recorded in `arg_def.view_column`. `mask_change` holds the history of the group mask and of the event switches, `event_type` marks the events switched off at the dump (NULL where the dump's list may be incomplete), and `meta` holds the dump's coverage, its snapshot time, `missing_buffers` (threads that found no ring; their events, and the wakes they caused, are not in the dump), `io_complete_from_ns` for IO operations, and `complete_from_ns`, the time up to which a ring may have lost records that ready waits and wakes depend on (each ring with an allowance for its own largest backward TSC step; IO operations use a bound of their own).

**Scheduler facts.** The indexer reconstructs, each ring in write order:

| table | one row per |
|---|---|
| `fiber_run` | run of a fiber, with its source (local pass, steal, worker, or unknown when a steal may be missing), victim, dispatch pass, end and suspend callback |
| `ready_wait` | run with a known enqueue: wait, enqueue kind, the waker run and fiber (for a wake during the suspend callback, the waker of `FiberWakeWhileSuspending`), and the run that held the target CPU (what the fiber waited behind; `none` for a wait in the shared queue), each with its own quality; the suspension before it (`suspended_run_id`, `suspended_ns`) |
| `dispatch_pass` | `handleReadyQueue` pass: depth, runs matched, distinct fibers |
| `io_op` | IO from `IoEnqueue` to the `IoComplete` of the same future, and the CPU that drained the CQE |
| `park_interval` | park of a scheduler thread |
| `width_change` (view) | grow or shrink, with the window verdict of the same decision for a `VOTE` grow (`verdict_link`: the same ring, epoch and TSC, an earlier slot, a `GROW` to one more processor, one verdict per grow; NULL when no recorded verdict matches) and the processor a grow started |

Every fact table carries a `quality`, and `doc` lists its values per table: `ok`; `unproven` for a fact the records support in a dump without a coverage history (an older binary, or a gdb save of one), also for the waker and holder of a wait; `right_open` when the dump ends inside the fact and no record follows the snapshot (otherwise `cut`); `left_open` for the first pass of a ring that lost older records; `cut` when a group or an event the fact needs was off during it (FIBER with `FiberRun` and `FiberEnqueue` for waits, FIBER and the run events for runs and passes, SCHED for passes and parks, IO for IO operations; a missing switch-out, stop or wake event makes only the waker or holder unknown), when the history does not cover that time, or when the ring changed owner; `ambiguous` for a wait or an IO that starts before `complete_from_ns`, whose ends carry the same TSC on different rings, or, for an IO, whose future and processor a later IO reused before it completed. A probe does not synchronize with a change of the group mask or of an event switch, so each change carries two TSC values: when it was made, and when every thread of the process was fenced (`membarrier`) and therefore sees it. Between the two, coverage of the changed groups or events is unknown on every ring, and before an OFF change also for the ring's largest backward TSC step (`SILK_TRACE_AT` may stamp an event before its probe ran). Where the kernel cannot fence the process, a ring is covered again only from its first record under the new mask. A wait or an IO whose ends are on different rings is `ok` only if no ring that wrote those events in the dump had unknown coverage between them. A fact that is not `ok` is reported, never invented.

**Stored queries.** `./bb trace report DB` lists them; the ones about wakers and holders print `unknown` where the waker is not proven and `no fiber` only for a proven absence, and `wake-pairs` shows the waker quality: `deep-passes`, `pass-fibers`, `ready-p99`, `wakers`, `long-waits`, `wake-pairs`, `width-changes`, `io-latency`, `suspend-reasons`, `cpu-time`. The `fiber` table carries each fiber's `name` and `entry_name`. For example, the fibers behind the passes that win the width grow vote:

```sql
SELECT p.exec_cpu, f.label, count(*) AS runs
FROM dispatch_pass p JOIN fiber_run r USING(pass_id) JOIN fiber f USING(fiber_id)
WHERE p.dispatched > 18 AND p.quality = 'ok' GROUP BY p.exec_cpu, f.fiber_id ORDER BY runs DESC;
```

The reader and the indexer hold every record in memory: about 80 s and 5.6 GB for 6 million records. A streaming decoder for traces of 100 million records is future work.

## Cost

Measured on a 36-vCPU Intel Xeon Platinum 8124M VM, release build.

**Probe.** `./bb -b release bench -R TraceBench`, pinned to one CPU:

| case | ns |
|---|---|
| loop without a probe | 1.61 |
| probe, group off | 1.55 |
| probe, group on, event off (`setEvents`) | 1.47 |
| probe on | 12.2 |
| probe on, TSC passed in (`SILK_TRACE_AT`) | 6.5 |
| two-slot event on | 14.3 |
| `Tsc::getCycles` alone | 7.7 |

A disabled probe is a load of the group mask, a bit test and a not-taken branch; a probe whose event is off adds a load of the event switches. An enabled one adds an out-of-line call that finds the thread's ring (out of line, so a fiber that migrates between threads never keeps the previous thread's ring), the claim store and the record. The TSC read is most of an enabled probe, so `FiberRun`, `FiberSwitchOut` and `FiberStop` take the TSC value of the scheduler's `CpuTimer`.

**net-perf** (1000 connections, 10 s, 2 s warmup, RPS of three interleaved runs):

| groups | run 1 | run 2 | run 3 |
|---|---|---|---|
| off | 1694k | 1695k | 1657k |
| all | 1630k | 1652k | 1645k |
| `fiber,sched,width` | 1662k | 1660k | 1688k |

The server records about 10 million events per second at this load, about 6 per request; a third of them are IO records, each with its own TSC read. On the means of the three runs, all groups cost 2.4% of throughput here, slightly more than the spread of the untraced runs (2.3%); the groups without IO cost 0.7%, within it.
