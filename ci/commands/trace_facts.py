"""Scheduler facts of a decoded trace dump, reconstructed once for stats, perfetto and the SQLite index.

Ring-local facts (fiber runs and the record actors, dispatch passes, parks) come from each ring in slot
order. Cross-ring facts (ready waits with their waker and holder, IO operations, ready queue lengths) come
from all records in (cycles, ring, slot) order; raw cycles decide, and a cross-ring tie is ambiguous. The
change history of the dump bounds every fact: a fact that spans a period its group was off, an event switch
change, or a time the history does not cover is cut, not invented. A pair that starts before every ring
retains its records is ambiguous: a lost record may have come between.
"""

import bisect
import re
from dataclasses import dataclass, field

from ci.commands.trace import (
    INVALID_PROCESSOR,
    MASK_HISTORY_SIZE,
    Dump,
    Record,
    RingEpoch,
    TraceParams,
    parse_fiber,
)

NEVER = 1 << 64

# What each kind of fact needs recorded: Scheduler groups and Scheduler events.
REQUIREMENTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "run": (("FIBER",), ("FiberRun", "FiberSwitchOut", "FiberStop")),
    "wait": (("FIBER",), ("FiberRun", "FiberSwitchOut", "FiberStop", "FiberEnqueue")),
    "wake": (("FIBER",), ("FiberWakeWhileSuspending", "FiberSuspendCancel")),
    "pass": (("SCHED",), ("DispatchPass",)),
    "park": (("SCHED",), ("Park", "Unpark")),
    "io": (("IO",), ("IoEnqueue", "IoComplete")),
    "verdict": (("WIDTH",), ("WindowVerdict",)),
}


def _merge_intervals(intervals: list[tuple[int, int]]) -> tuple[list[int], list[int]]:
    """Sorted disjoint [start, end) intervals covering the given ones, as start and end lists."""
    starts: list[int] = []
    ends: list[int] = []
    for start, end in sorted(intervals):
        if starts and start <= ends[-1]:
            ends[-1] = max(ends[-1], end)
            continue
        starts.append(start)
        ends.append(end)
    return starts, ends


def _get_group_off(dump: Dump, bit: int) -> list[tuple[int, int]]:
    """The periods the group bit was off, from the mask history."""
    intervals: list[tuple[int, int]] = []
    off_since: int | None = None
    for cycles, mask in dump.mask_history:
        enabled = bool(mask >> bit & 1)
        if not enabled and off_since is None:
            off_since = cycles
        elif enabled and off_since is not None:
            intervals.append((off_since, cycles))
            off_since = None
    if off_since is not None:
        intervals.append((off_since, NEVER))
    return intervals


def _get_event_off(dump: Dump, event_id: int) -> list[tuple[int, int]]:
    """The periods the switch of an event was off. Before a switch line the state is the opposite of the
    line's; after the last one it is that line's; without one, off when the schema marks it disabled.
    """
    switches = [
        (cycles, enabled)
        for cycles, switched_id, enabled in dump.event_switches
        if switched_id == event_id
    ]
    if not switches:
        return [(0, NEVER)] if event_id in dump.disabled_events else []
    intervals: list[tuple[int, int]] = []
    if switches[0][1]:
        intervals.append((0, switches[0][0]))
    for index, (cycles, enabled) in enumerate(switches):
        following = switches[index + 1][0] if index + 1 < len(switches) else NEVER
        if not enabled:
            intervals.append((cycles, following))
    return intervals


class Coverage:
    """The cycles at which each kind of fact is not proven recorded: a group or an event switch it needs was
    off (REQUIREMENTS), the time before the first entry of a change history that may have lost older entries,
    or the time after the snapshot. known is False for a dump without a history: it proves nothing, and
    every group and event counts as on."""

    def __init__(self, dump: Dump) -> None:
        self.known = dump.history_entries > 0
        shared: list[tuple[int, int]] = []
        entries = [cycles for cycles, _ in dump.mask_history]
        entries += [cycles for cycles, _, _ in dump.event_switches]
        if dump.history_entries >= MASK_HISTORY_SIZE and entries:
            shared.append((0, min(entries)))
        if dump.snapshot_cycles:
            shared.append((dump.snapshot_cycles + 1, NEVER))
        # The end of the time the facts can be proven in: the snapshot, else the end of the dump.
        self.end = min(dump.end_cycles, dump.snapshot_cycles or NEVER)
        event_ids = {
            event.role: event.id
            for event in dump.events.values()
            if event.role and event.provider == "Scheduler"
        }
        self.event_off: dict[int, tuple[list[int], list[int]]] = {
            event_id: _merge_intervals(_get_event_off(dump, event_id))
            for event_id in event_ids.values()
        }
        self.off: dict[str, tuple[list[int], list[int]]] = {}
        for requirement, (groups, events) in REQUIREMENTS.items():
            intervals = list(shared)
            for group in groups:
                bit = dump.get_group_bit("Scheduler", group)
                if bit is not None:
                    intervals += _get_group_off(dump, bit)
            for name in events:
                if name in event_ids:
                    intervals += _get_event_off(dump, event_ids[name])
            self.off[requirement] = _merge_intervals(intervals)
        self.has_gaps = any(starts for starts, _ in self.off.values())

    def has_gap(self, requirement: str, begin: int, end: int) -> bool:
        """True when requirement is not proven recorded at some point of the cycles [begin, end]."""
        starts, ends = self.off[requirement]
        if not starts:
            return False
        index = bisect.bisect_right(starts, end) - 1
        return index >= 0 and ends[index] > begin

    def get_gap_start(self, requirement: str, begin: int, end: int) -> int | None:
        """The first cycles of [begin, end] at which requirement is not proven recorded, or None."""
        starts, ends = self.off[requirement]
        index = bisect.bisect_right(starts, begin) - 1
        if index >= 0 and ends[index] > begin:
            return begin
        if index + 1 < len(starts) and starts[index + 1] <= end:
            return starts[index + 1]
        return None


@dataclass(slots=True, eq=False)
class Run:
    """A run of a fiber: FiberRun to FiberSwitchOut or FiberStop in the same ring. quality is ok, right_open
    (the dump ends inside it) or cut (FIBER was not proven recorded, or the ring changed owner, during it: its
    end is unknown); last is the last record of the ring written during it. migrated is True when the
    previous scheduler run of the fiber in the dump ran on another CPU."""

    record: Record
    fiber: int
    epoch: RingEpoch
    source: str
    victim: int | None
    last: Record
    steal: Record | None = None
    end: Record | None = None
    quality: str = "open"
    pass_record: Record | None = None
    queue_length: int | None = None
    migrated: bool = False


@dataclass(slots=True, eq=False)
class ReadyWait:
    """A run with a known enqueue: the FiberEnqueue before it of the same fiber. waker is the run that
    caused the wake: for an enqueue after a FiberSuspendCancel, the run of the FiberWakeWhileSuspending of
    that suspension; else actor, the run that wrote the enqueue. quality is ok; cut when FIBER was not proven
    recorded between the enqueue and the run; ambiguous when a lost record or an equal TSC across rings may
    belong between them. holder_quality is ok (holder is the run on the target CPU, or None for an idle CPU),
    unknown (the target ring or the coverage does not show that time) or ambiguous (equal TSC or overlapping
    runs). waker_quality is ok, or unknown when the run that wrote the enqueue or the wake is not known
    (a run cut before it) or the wake events were not proven recorded during the suspension.
    """

    run: Run
    enqueue: Record
    target: int | None
    actor: Run | None
    waker: Run | None
    wake: Record | None
    switch_out: Record | None
    quality: str
    holder: Run | None = None
    holder_quality: str = "ok"
    waker_quality: str = "ok"


@dataclass(slots=True, eq=False)
class DispatchPass:
    """A handleReadyQueue pass closed by a DispatchPass record, with the local runs of its ring since the
    previous one. quality is ok when members match dispatched, left_open for the first pass of a ring that
    lost older records, cut when FIBER or SCHED was not proven recorded during it, mismatch otherwise.
    """

    record: Record
    epoch: RingEpoch
    dispatched: int
    members: list[Run]
    quality: str


@dataclass(slots=True, eq=False)
class Park:
    """A park of a scheduler thread: Park to Unpark in the same ring. quality is ok, right_open (the ring
    ends inside it) or cut (SCHED was not proven recorded, the ring changed owner, or another Park came
    first)."""

    record: Record
    epoch: RingEpoch
    last: Record
    end: Record | None = None
    quality: str = "open"


@dataclass(slots=True, eq=False)
class IoOp:
    """An IoEnqueue and the IoComplete of the same (future, processor) after it. quality is ok; right_open
    (no completion in the dump); ambiguous (a later IoEnqueue reused the key first, a lost record may belong
    between the enqueue and the completion, or the two have equal TSC values in different rings); cut (IO
    was not proven recorded between them)."""

    enqueue: Record
    future: int
    processor: int | None
    actor: Run | None
    complete: Record | None = None
    quality: str = "open"


@dataclass
class Facts:
    """The reconstruction of one dump. actor[eid] is the run during which record eid was written in its
    ring; actor_unknown holds the eids whose actor is unknown, not none: after a run was cut, and at the
    start of a ring that lost older records, until the next run starts. complete_from is the TSC from which
    no ring has lost records."""

    coverage: Coverage
    actor: list[Run | None]
    complete_from: int = 0
    actor_unknown: set[int] = field(default_factory=set)
    runs: list[Run] = field(default_factory=list)
    run_by_eid: dict[int, Run] = field(default_factory=dict)
    run_by_steal: dict[int, Run] = field(default_factory=dict)
    cancel_by_enqueue: dict[int, Record] = field(default_factory=dict)
    ready_waits: list[ReadyWait] = field(default_factory=list)
    passes: list[DispatchPass] = field(default_factory=list)
    parks: list[Park] = field(default_factory=list)
    io_ops: list[IoOp] = field(default_factory=list)
    io_unmatched: int = 0


def _get_processor(record: Record, name: str) -> int | None:
    value = record.get(name)
    return None if value == INVALID_PROCESSOR else value


def _close_open_run(run: Run | None) -> None:
    if run is not None and run.quality == "open":
        run.quality = "cut"


def _close_open_park(park: Park | None) -> None:
    if park is not None and park.quality == "open":
        park.quality = "cut"


def _walk_ring(
    facts: Facts, dump: Dump, lost_history: bool, records: list[Record]
) -> None:
    """Runs, actors, dispatch passes and parks of one ring, in slot order."""
    coverage = facts.coverage
    has_gaps = coverage.has_gaps
    actor = facts.actor
    current: Run | None = None
    steals: dict[int, Record] = {}
    cancels: dict[int, Record] = {}
    members: list[Run] = []
    pass_cut = False
    pass_left_open = False
    park: Park | None = None
    epoch: RingEpoch | None = None
    actor_known = not lost_history
    last_cycles = records[0].cycles if records else 0
    for record in records:
        if epoch is None or record.epoch != epoch.epoch_id:
            # A new owner: nothing open in the ring continues across the attach.
            if current is not None:
                actor_known = False
            _close_open_run(current)
            _close_open_park(park)
            current = None
            park = None
            steals.clear()
            cancels.clear()
            members = []
            pass_cut = False
            pass_left_open = epoch is None and lost_history
            epoch = dump.epochs[record.epoch]
        cycles = record.cycles
        if has_gaps:
            if coverage.has_gap("run", last_cycles, cycles):
                _close_open_run(current)
                current = None
                actor_known = False
                steals.clear()
                cancels.clear()
                pass_cut = True
            if coverage.has_gap("pass", last_cycles, cycles):
                # The DispatchPass of these runs may be lost: they belong to no visible pass.
                members = []
                pass_cut = True
            if coverage.has_gap("park", last_cycles, cycles):
                _close_open_park(park)
                park = None
            last_cycles = max(last_cycles, cycles)

        role = record.event.role
        if role == "FiberRun":
            _close_open_run(current)
            actor_known = True
            fiber = record.get("fiber")
            steal = steals.pop(fiber, None)
            victim: int | None = None
            if steal is not None:
                source = "steal"
                victim = _get_processor(steal, "victim")
            elif epoch.kind == "scheduler":
                source = "local"
            else:
                source = epoch.kind if epoch.quality == "ok" else "unknown"
            current = Run(record, fiber, epoch, source, victim, record, steal)
            facts.runs.append(current)
            facts.run_by_eid[record.eid] = current
            if steal is not None:
                facts.run_by_steal[steal.eid] = current
            if source == "local":
                members.append(current)
        actor[record.eid] = current
        if current is not None:
            current.last = record
        elif not actor_known:
            facts.actor_unknown.add(record.eid)
        if park is not None:
            park.last = record

        if role in ("FiberSwitchOut", "FiberStop"):
            if current is not None and current.fiber == record.get("fiber"):
                current.end = record
                current.quality = "ok"
                current = None
                actor_known = True
        elif role == "FiberSteal":
            steals[record.get("fiber")] = record
        elif role == "FiberSuspendCancel":
            cancels[record.get("fiber")] = record
        elif role == "FiberEnqueue":
            cancel = cancels.pop(record.get("fiber"), None)
            if cancel is not None:
                facts.cancel_by_enqueue[record.eid] = cancel
        elif role == "DispatchPass":
            dispatched = record.get("dispatched")
            if pass_cut:
                quality = "cut"
            elif len(members) == dispatched:
                quality = "ok"
            elif pass_left_open:
                quality = "left_open"
            else:
                quality = "mismatch"
            facts.passes.append(
                DispatchPass(record, epoch, dispatched, members, quality)
            )
            for member in members:
                member.pass_record = record
            members = []
            pass_cut = False
            pass_left_open = False
        elif role == "Park":
            _close_open_park(park)
            park = Park(record, epoch, record)
            facts.parks.append(park)
        elif role == "Unpark" and park is not None:
            park.end = record
            park.quality = "ok"
            park = None

    end_cycles = coverage.end
    if current is not None:
        cut = has_gaps and coverage.has_gap("run", current.last.cycles, end_cycles)
        current.quality = "cut" if cut else "right_open"
    if park is not None:
        cut = has_gaps and coverage.has_gap("park", park.last.cycles, end_cycles)
        park.quality = "cut" if cut else "right_open"


class _QueueLengths:
    """An estimate of each CPU's ready queue length from the enqueues and dequeues seen. It starts at zero
    only in a dump where no ring lost records; otherwise every length is unknown (None). Enqueue and run
    timestamps do not order exactly against the queue operations, so the length is an estimate; a dequeue
    from a queue counted empty, and a FIBER gap, make it unknown for good."""

    def __init__(self, known: bool) -> None:
        self.known = known
        self.lengths: dict[int, int | None] = {}

    def get(self, cpu: int) -> int | None:
        return self.lengths.get(cpu, 0 if self.known else None)

    def enqueue(self, cpu: int) -> None:
        length = self.get(cpu)
        if length is not None:
            self.lengths[cpu] = length + 1

    def dequeue(self, cpu: int) -> int | None:
        """The length before the dequeue, the dequeued fiber included."""
        length = self.get(cpu)
        if length is None or length < 1:
            self.lengths[cpu] = None
            return None
        self.lengths[cpu] = length - 1
        return length

    def forget(self) -> None:
        self.lengths.clear()
        self.known = False


def _is_tie(left: Record, right: Record) -> bool:
    """True when the order of two records of a pair is not proven: equal TSC values in different rings, or
    a later slot of the same ring first."""
    if left.buffer == right.buffer:
        return left.slot > right.slot
    return left.cycles == right.cycles


def _pair_across_rings(facts: Facts, dump: Dump) -> None:
    """Ready waits, IO operations and queue lengths, in (cycles, ring, slot) order."""
    coverage = facts.coverage
    has_gaps = coverage.has_gaps
    actor = facts.actor
    complete_from = facts.complete_from
    pending: dict[int, tuple[Record, Record | None, Record | None, str]] = {}
    wakes: dict[int, Record] = {}
    cancel_wakes: dict[int, Record] = {}
    switch_outs: dict[int, Record] = {}
    open_ios: dict[tuple[int, int], IoOp] = {}
    first_cycles = dump.records[0].cycles if dump.records else 0
    lengths = _QueueLengths(
        not complete_from and not coverage.has_gap("wait", first_cycles, first_cycles)
    )
    last_cycles = first_cycles
    for record in dump.records:
        role = record.event.role
        if not role:
            continue
        cycles = record.cycles
        if has_gaps:
            if coverage.has_gap("wait", last_cycles, cycles):
                lengths.forget()
            last_cycles = max(last_cycles, cycles)

        if role == "FiberEnqueue":
            fiber = record.get("fiber")
            # A wake during the suspend callback belongs to the suspension its FiberSuspendCancel ends;
            # an ordinary enqueue expires an earlier wake.
            cancel = facts.cancel_by_enqueue.get(record.eid)
            wake = cancel_wakes.pop(cancel.eid, None) if cancel is not None else None
            wakes.pop(fiber, None)
            if (
                wake is not None
                and has_gaps
                and coverage.has_gap("wake", wake.cycles, cycles)
            ):
                wake = None
            switch_out = switch_outs.pop(fiber, None)
            if (
                switch_out is not None
                and has_gaps
                and coverage.has_gap("wait", switch_out.cycles, cycles)
            ):
                switch_out = None
            if wake is not None:
                waker_known = wake.eid not in facts.actor_unknown
            elif cancel is not None:
                since = switch_out.cycles if switch_out is not None else cancel.cycles
                waker_known = not coverage.has_gap("wake", since, cancel.cycles)
            else:
                waker_known = record.eid not in facts.actor_unknown
            pending[fiber] = (
                record,
                wake,
                switch_out,
                "ok" if waker_known else "unknown",
            )
            target = _get_processor(record, "target")
            if target is not None:
                lengths.enqueue(target)
        elif role == "FiberWakeWhileSuspending":
            wakes[record.get("fiber")] = record
        elif role == "FiberSuspendCancel":
            wake = wakes.pop(record.get("fiber"), None)
            if wake is not None:
                cancel_wakes[record.eid] = wake
        elif role == "FiberSwitchOut":
            switch_outs[record.get("fiber")] = record
        elif role == "FiberSteal":
            victim = _get_processor(record, "victim")
            length = lengths.dequeue(victim) if victim is not None else None
            stolen = facts.run_by_steal.get(record.eid)
            if stolen is not None:
                stolen.queue_length = length
        elif role == "FiberRun":
            run = facts.run_by_eid[record.eid]
            entry = pending.pop(run.fiber, None)
            target = None
            if entry is not None:
                enqueue, wake, switch_out, waker_quality = entry
                target = _get_processor(enqueue, "target")
                enqueue_actor = actor[enqueue.eid]
                if has_gaps and coverage.has_gap("wait", enqueue.cycles, cycles):
                    quality = "cut"
                elif enqueue.cycles < complete_from or _is_tie(enqueue, record):
                    quality = "ambiguous"
                else:
                    quality = "ok"
                facts.ready_waits.append(
                    ReadyWait(
                        run,
                        enqueue,
                        target,
                        enqueue_actor,
                        actor[wake.eid] if wake is not None else enqueue_actor,
                        wake,
                        switch_out,
                        quality,
                        waker_quality=waker_quality,
                    )
                )
            processor = run.epoch.processor
            # Only a fiber whose enqueue to this CPU was counted leaves its local queue here.
            if run.source == "local" and processor is not None and target == processor:
                run.queue_length = lengths.dequeue(processor)
        elif role == "IoEnqueue":
            key = (record.get("future"), record.get("processor"))
            older = open_ios.get(key)
            if older is not None:
                older.quality = "ambiguous"
            op = IoOp(
                record, key[0], _get_processor(record, "processor"), actor[record.eid]
            )
            open_ios[key] = op
            facts.io_ops.append(op)
        elif role == "IoComplete":
            key = (record.get("future"), record.get("processor"))
            matched = open_ios.pop(key, None)
            if matched is None:
                facts.io_unmatched += 1
                continue
            matched.complete = record
            if has_gaps and coverage.has_gap("io", matched.enqueue.cycles, cycles):
                matched.quality = "cut"
            elif matched.enqueue.cycles < complete_from or _is_tie(
                matched.enqueue, record
            ):
                matched.quality = "ambiguous"
            else:
                matched.quality = "ok"
    for op in open_ios.values():
        cut = has_gaps and coverage.has_gap("io", op.enqueue.cycles, coverage.end)
        op.quality = "cut" if cut else "right_open"


class _CpuRuns:
    """The runs of one scheduler CPU in start order, and the cycles its ring covers."""

    def __init__(self, first_cycles: int, last_cycles: int) -> None:
        self.starts: list[int] = []
        self.runs: list[Run] = []
        self.first_cycles = first_cycles
        self.last_cycles = last_cycles


def _find_holder(cpu_runs: _CpuRuns, cycles: int) -> tuple[Run | None, str]:
    """The run executing on a CPU at cycles, from another ring's point of view, and the holder quality."""
    if cycles < cpu_runs.first_cycles or cycles > cpu_runs.last_cycles:
        return None, "unknown"
    index = bisect.bisect_right(cpu_runs.starts, cycles) - 1
    if index < 0:
        return None, "ok"
    run = cpu_runs.runs[index]
    if run.record.cycles == cycles:
        return None, "ambiguous"
    if index > 0:
        previous = cpu_runs.runs[index - 1]
        previous_end = (previous.end or previous.last).cycles
        if previous_end >= cycles:
            return None, "ambiguous"
    if run.end is not None:
        if run.end.cycles == cycles:
            return None, "ambiguous"
        return (run, "ok") if run.end.cycles > cycles else (None, "ok")
    if run.last.cycles == cycles:
        return None, "ambiguous"
    return (run, "ok") if run.last.cycles > cycles else (None, "unknown")


def _find_holders(facts: Facts, dump: Dump) -> None:
    """The run executing on the target CPU of each ready wait when the fiber was queued there. An enqueue
    in the target CPU's own ring has its actor as holder; another ring compares raw cycles, and leaves a
    tie, overlapping runs, or a time the target ring or the FIBER coverage does not show without holder.
    """
    by_cpu: dict[int, _CpuRuns] = {}
    ring_of_cpu: dict[int, int] = {}
    for epoch in dump.epochs:
        if epoch.kind == "scheduler" and epoch.processor is not None:
            ring_of_cpu[epoch.processor] = epoch.ring
    for cpu, ring in ring_of_cpu.items():
        records = dump.rings[ring]
        if records:
            lost = dump.buffers[ring].has_lost_history()
            by_cpu[cpu] = _CpuRuns(records[0].cycles if lost else 0, records[-1].cycles)
    for run in facts.runs:
        processor = run.epoch.processor
        if run.epoch.kind == "scheduler" and processor in by_cpu:
            by_cpu[processor].starts.append(run.record.cycles)
            by_cpu[processor].runs.append(run)
    coverage = facts.coverage
    for wait in facts.ready_waits:
        target = wait.target
        if target is None:
            continue
        enqueue = wait.enqueue
        if ring_of_cpu.get(target) == enqueue.buffer:
            wait.holder = wait.actor
            if enqueue.eid in facts.actor_unknown:
                wait.holder_quality = "unknown"
        elif target not in by_cpu or coverage.has_gap(
            "run", enqueue.cycles, enqueue.cycles
        ):
            wait.holder_quality = "unknown"
        else:
            wait.holder, wait.holder_quality = _find_holder(
                by_cpu[target], enqueue.cycles
            )


def _get_complete_from(dump: Dump) -> int:
    """The TSC from which no ring has lost records: the first retained record of each ring whose older
    slots were overwritten or cut; the end of the dump for such a ring with no record left.
    """
    complete_from = 0
    for buffer, records in zip(dump.buffers, dump.rings):
        if buffer.valid_from > 0:
            complete_from = max(
                complete_from, records[0].cycles if records else dump.end_cycles
            )
    return complete_from


def _mark_migrations(runs: list[Run]) -> None:
    last_cpu: dict[int, int | None] = {}
    for run in runs:
        if run.epoch.kind != "scheduler":
            continue
        if run.fiber in last_cpu and last_cpu[run.fiber] != run.epoch.processor:
            run.migrated = True
        last_cpu[run.fiber] = run.epoch.processor


def build_facts(dump: Dump) -> Facts:
    """Reconstruct the facts of dump."""
    facts = Facts(Coverage(dump), [None] * len(dump.records), _get_complete_from(dump))
    for buffer, records in zip(dump.buffers, dump.rings):
        _walk_ring(facts, dump, buffer.has_lost_history(), records)
    facts.runs.sort(key=lambda run: run.record.eid)
    facts.passes.sort(key=lambda item: item.record.eid)
    facts.parks.sort(key=lambda park: park.record.eid)
    _mark_migrations(facts.runs)
    _pair_across_rings(facts, dump)
    _find_holders(facts, dump)
    return facts


class Selection:
    """The --fiber, --cpu, --event, --begin and --end filters. A record is kept by its ring owner, its fiber
    arguments, its event name and its time; a fact by the owner and time of the record that starts it, by
    its fiber, and when any of its records matches --event."""

    def __init__(self, dump: Dump, params: TraceParams) -> None:
        self.epochs = dump.epochs
        self.origin = dump.records[0].ns if dump.records else 0
        self.fiber = parse_fiber(params.fiber) if params.fiber else None
        self.pattern = re.compile(params.event) if params.event else None
        self.cpu = params.cpu
        self.begin = params.begin
        self.end = params.end

    def keep_place(self, record: Record) -> bool:
        """The time and ring owner filters."""
        offset_us = (record.ns - self.origin) / 1000
        if self.begin and offset_us < self.begin:
            return False
        if self.end and offset_us > self.end:
            return False
        if self.cpu < 0:
            return True
        epoch = self.epochs[record.epoch]
        return epoch.kind == "scheduler" and epoch.processor == self.cpu

    def keep_record(self, record: Record) -> bool:
        if not self.keep_place(record):
            return False
        if self.pattern is not None and not self.pattern.search(record.event.name):
            return False
        if self.fiber is None:
            return True
        return any(
            arg.type == "fiber" and value == self.fiber
            for arg, value in zip(record.event.args, record.values)
        )

    def keep_fact(
        self,
        start: Record,
        records: list[Record | None],
        fibers: set[int] | None,
    ) -> bool:
        if not self.keep_place(start):
            return False
        if self.pattern is not None and not any(
            record is not None and self.pattern.search(record.event.name)
            for record in records
        ):
            return False
        return self.fiber is None or (fibers is not None and self.fiber in fibers)

    def keep_run(self, run: Run) -> bool:
        return self.keep_fact(run.record, [run.record, run.end], {run.fiber})

    def keep_wait(self, wait: ReadyWait) -> bool:
        return self.keep_fact(
            wait.run.record,
            [wait.enqueue, wait.run.record, wait.wake],
            {wait.run.fiber},
        )

    def keep_pass(self, item: DispatchPass) -> bool:
        records: list[Record | None] = [item.record]
        records += [member.record for member in item.members]
        return self.keep_fact(
            item.record, records, {member.fiber for member in item.members}
        )

    def keep_park(self, park: Park) -> bool:
        return self.keep_fact(park.record, [park.record, park.end], None)

    def keep_io(self, op: IoOp) -> bool:
        fibers = {op.actor.fiber} if op.actor is not None else set()
        return self.keep_fact(op.enqueue, [op.enqueue, op.complete], fibers)
