#pragma once

#include "cpu-controller.h"

#include <silk/fibers/fiber.h>
#include <silk/fibers/trace.h>
#include <silk/util/trace.h>

#include <cstdint>

namespace silk
{

/** Where enqueueReady put a fiber. */
SILK_TRACE_ENUM(TraceEnqueueKind, HOME, MIGRATE, SHARED_QUEUE_FULL, SHARED_THREAD_MODE, PROXY)

/** How a scheduler thread parks. */
SILK_TRACE_ENUM(TraceParkKind, TIMED, STANDBY, INDEFINITE)

/** Why a scheduler thread returned from its park. */
SILK_TRACE_ENUM(TraceUnparkOutcome, WOKEN, EXPIRED)

/** Which doorbell rang a parked scheduler thread. */
SILK_TRACE_ENUM(TraceDoorbellKind, MSG_RING, EVENTFD)

/** What a pre-park sweep found on a neighbor. */
SILK_TRACE_ENUM(TraceSweepHit, BACKLOG, COMPLETIONS, SLEEP)

/** The width controller's window verdict, value for value CpuController::Action. */
SILK_TRACE_ENUM(TraceWidthAction, NONE, GROW, SHRINK)
static_assert(
    uint8_t(TraceWidthAction::NONE) == uint8_t(CpuController::Action::NONE)
        && uint8_t(TraceWidthAction::GROW) == uint8_t(CpuController::Action::GROW)
        && uint8_t(TraceWidthAction::SHRINK) == uint8_t(CpuController::Action::SHRINK),
    "TraceWidthAction must mirror CpuController::Action");

/** Which door started a processor. */
SILK_TRACE_ENUM(TraceGrowDoor, VOTE, BACKLOG, STANDBY)

/** Why a processor start was refused. */
SILK_TRACE_ENUM(TraceGrowRefusal, PACE, RACE)

// clang-format off
#define SILK_TRACE_SCHEDULER_GROUPS(x) \
    x(FIBER, 0) \
    x(IO,    1) \
    x(SYNC,  2) \
    x(SCHED, 3) \
    x(WIDTH, 4)

#define SILK_TRACE_SCHEDULER_EVENTS(x) \
    x(FiberCreate,          FIBER, (FiberId, const void *), ("fiber", "entry")) \
    x(FiberName,            FIBER, (FiberId, TraceText, TraceText, TraceText, TraceText), \
                                   ("fiber", "name0", "name1", "name2", "name3")) \
    x(FiberEnqueue,         FIBER, (FiberId, TraceProcessor, TraceProcessor, TraceEnqueueKind), ("fiber", "home", "target", "kind")) \
    x(FiberWakeWhileSuspending, FIBER, (FiberId), ("fiber")) \
    x(FiberRun,             FIBER, (FiberId, TraceProcessor), ("fiber", "queue")) \
    x(FiberSwitchOut,       FIBER, (FiberId, const void *), ("fiber", "callback")) \
    x(FiberSuspendCancel,   FIBER, (FiberId), ("fiber")) \
    x(FiberSteal,           FIBER, (FiberId, TraceProcessor), ("fiber", "victim")) \
    x(FiberStop,            FIBER, (FiberId, int32_t), ("fiber", "result")) \
    x(ThreadModeEnter,      FIBER, (FiberId), ("fiber")) \
    x(ThreadModeExit,       FIBER, (FiberId), ("fiber")) \
    x(IoEnqueue,            IO,    (const void *, TraceProcessor, uint8_t, int32_t), ("future", "processor", "opcode", "fd")) \
    x(IoSubmit,             IO,    (TraceProcessor, int32_t), ("processor", "count")) \
    x(IoComplete,           IO,    (const void *, TraceProcessor, int32_t), ("future", "processor", "result")) \
    x(IoCancel,             IO,    (const void *, TraceProcessor), ("future", "processor")) \
    x(SleepStart,           SYNC,  (const void *, uint64_t), ("future", "ns")) \
    x(SleepExpire,          SYNC,  (TraceProcessor, uint64_t), ("processor", "count")) \
    x(SpinWait,             SCHED, (uint64_t, bool), ("waitNs", "hit")) \
    x(Park,                 SCHED, (uint64_t, uint16_t, uint16_t, TraceParkKind), ("waitNs", "prefixIndex", "width", "kind")) \
    x(Unpark,               SCHED, (TraceUnparkOutcome), ("outcome")) \
    x(Doorbell,             SCHED, (TraceProcessor, TraceDoorbellKind), ("target", "kind")) \
    x(DispatchPass,         SCHED, (uint32_t), ("dispatched")) \
    x(StealVisit,           SCHED, (TraceProcessor, uint32_t, bool), ("victim", "stolen", "serviced")) \
    x(Sweep,                SCHED, (TraceProcessor, TraceSweepHit), ("neighbor", "hit")) \
    x(WindowVerdict,        WIDTH, (uint16_t, uint16_t, uint64_t, uint64_t, uint64_t, uint32_t, uint32_t, TraceWidthAction, uint16_t), \
                                   ("prefixIndex", "width", "reward", "waste", "backlog", "peakDispatched", "lowWindows", "action", "target")) \
    x(Grow,                 WIDTH, (uint16_t, TraceProcessor, TraceGrowDoor), ("from", "producer", "door")) \
    x(GrowRefused,          WIDTH, (TraceProcessor, TraceGrowRefusal), ("producer", "reason")) \
    x(Shrink,               WIDTH, (uint16_t, uint16_t, TraceProcessor), ("from", "to", "processor"))
// clang-format on

SILK_TRACE_DECLARE_PROVIDER(Scheduler, 0x0000, SILK_TRACE_SCHEDULER_GROUPS, SILK_TRACE_SCHEDULER_EVENTS)

} // namespace silk
