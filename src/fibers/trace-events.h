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
#define SILK_TRACE_SCHEDULER_GROUPS(GROUP) \
    GROUP(FIBER, 0) \
    GROUP(IO,    1) \
    GROUP(SYNC,  2) \
    GROUP(SCHED, 3) \
    GROUP(WIDTH, 4)

#define SILK_TRACE_SCHEDULER_EVENTS(EVENT) \
    EVENT(FiberCreate,          FIBER, (FiberId, const void *), ("fiber", "entry")) \
    EVENT(FiberName,            FIBER, (FiberId, TraceText, TraceText, TraceText, TraceText), \
                                   ("fiber", "name0", "name1", "name2", "name3")) \
    EVENT(FiberEnqueue,         FIBER, (FiberId, TraceProcessor, TraceProcessor, TraceEnqueueKind), ("fiber", "home", "target", "kind")) \
    EVENT(FiberWakeWhileSuspending, FIBER, (FiberId), ("fiber")) \
    EVENT(FiberRun,             FIBER, (FiberId, TraceProcessor), ("fiber", "queue")) \
    EVENT(FiberSwitchOut,       FIBER, (FiberId, const void *), ("fiber", "callback")) \
    EVENT(FiberSuspendCancel,   FIBER, (FiberId), ("fiber")) \
    EVENT(FiberSteal,           FIBER, (FiberId, TraceProcessor), ("fiber", "victim")) \
    EVENT(FiberStop,            FIBER, (FiberId, int32_t), ("fiber", "result")) \
    EVENT(ThreadModeEnter,      FIBER, (FiberId), ("fiber")) \
    EVENT(ThreadModeExit,       FIBER, (FiberId), ("fiber")) \
    EVENT(IoEnqueue,            IO,    (const void *, TraceProcessor, uint8_t, int32_t), ("future", "processor", "opcode", "fd")) \
    EVENT(IoSubmit,             IO,    (TraceProcessor, int32_t), ("processor", "count")) \
    EVENT(IoComplete,           IO,    (const void *, TraceProcessor, int32_t), ("future", "processor", "result")) \
    EVENT(IoCancel,             IO,    (const void *, TraceProcessor), ("future", "processor")) \
    EVENT(SleepStart,           SYNC,  (const void *, uint64_t), ("future", "ns")) \
    EVENT(SleepExpire,          SYNC,  (TraceProcessor, uint64_t), ("processor", "count")) \
    EVENT(SpinWait,             SCHED, (uint64_t, bool), ("waitNs", "hit")) \
    EVENT(Park,                 SCHED, (uint64_t, uint16_t, uint16_t, TraceParkKind), ("waitNs", "prefixIndex", "width", "kind")) \
    EVENT(Unpark,               SCHED, (TraceUnparkOutcome), ("outcome")) \
    EVENT(Doorbell,             SCHED, (TraceProcessor, TraceDoorbellKind), ("target", "kind")) \
    EVENT(DispatchPass,         SCHED, (uint32_t), ("dispatched")) \
    EVENT(StealVisit,           SCHED, (TraceProcessor, uint32_t, bool), ("victim", "stolen", "serviced")) \
    EVENT(Sweep,                SCHED, (TraceProcessor, TraceSweepHit), ("neighbor", "hit")) \
    EVENT(WindowVerdict,        WIDTH, (uint16_t, uint16_t, uint64_t, uint64_t, uint64_t, uint32_t, uint32_t, TraceWidthAction, uint16_t), \
                                   ("prefixIndex", "width", "reward", "waste", "backlog", "peakDispatched", "lowWindows", "action", "target")) \
    EVENT(Grow,                 WIDTH, (uint16_t, TraceProcessor, TraceProcessor, TraceGrowDoor), ("from", "producer", "started", "door")) \
    EVENT(GrowRefused,          WIDTH, (TraceProcessor, TraceGrowRefusal), ("producer", "reason")) \
    EVENT(Shrink,               WIDTH, (uint16_t, uint16_t, TraceProcessor), ("from", "to", "processor"))
// clang-format on

SILK_TRACE_DECLARE_PROVIDER(Scheduler, 0x0000, SILK_TRACE_SCHEDULER_GROUPS, SILK_TRACE_SCHEDULER_EVENTS)

} // namespace silk
