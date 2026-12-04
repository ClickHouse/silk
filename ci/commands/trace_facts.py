"""Scheduler facts of a decoded trace dump, reconstructed once for stats, perfetto and the SQLite index.

Ring-local facts (fiber runs and the record actors, dispatch passes, parks) come from each ring in slot
order. Cross-ring facts (ready waits with their waker and holder, IO operations, ready queue lengths) come
from all records in (cycles, ring, slot) order. The group mask history of the dump bounds every fact: a fact
that spans a period with its group off is cut, not invented.
"""

import bisect
import re
from dataclasses import dataclass, field

from ci.commands.trace import (
    INVALID_PROCESSOR,
    MASK_HISTORY_SIZE,
    Buffer,
    Dump,
    Record,
    RingEpoch,
    TraceParams,
    parse_fiber,
)

# The Scheduler groups a fact depends on: FIBER for runs, actors and ready waits, SCHED for passes and
# parks, IO for IO operations.
FIBER, IO, SCHED = "FIBER", "IO", "SCHED"


class Coverage:
    """The periods each Scheduler group was off, from the mask history of the dump. A dump without mask
    lines counts as always on; one whose history may have lost older changes counts as off before it.
    """

    def __init__(self, dump: Dump) -> None:
        self.off: dict[str, tuple[list[int], list[int]]] = {}
        history = dump.mask_history
        for group in (FIBER, IO, SCHED):
            starts: list[int] = []
            ends: list[int] = []
            bit = dump.get_group_bit("Scheduler", group)
            if history and bit is not None:
                off_since: int | None = None
                if len(history) >= MASK_HISTORY_SIZE:
                    off_since = 0
                for cycles, mask in history:
                    enabled = bool(mask >> bit & 1)
                    if not enabled and off_since is None:
                        off_since = cycles
                    elif enabled and off_since is not None:
                        starts.append(off_since)
                        ends.append(cycles)
                        off_since = None
                if off_since is not None:
                    starts.append(off_since)
                    ends.append(1 << 64)
            self.off[group] = (starts, ends)
        self.has_gaps = any(starts for starts, _ in self.off.values())

    def has_gap(self, group: str, begin: int, end: int) -> bool:
        """True when group was off at some point of the cycles [begin, end]."""
        starts, ends = self.off[group]
        if not starts:
            return False
        index = bisect.bisect_right(starts, end) - 1
        return index >= 0 and ends[index] > begin


@dataclass(slots=True, eq=False)
class Run:
    """A run of a fiber: FiberRun to FiberSwitchOut or FiberStop in the same ring. quality is ok, right_open
    (the dump ends inside it) or cut (FIBER was off or the ring changed owner during it: its end is unknown);
    last is the last record of the ring written during it."""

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


@dataclass(slots=True, eq=False)
class ReadyWait:
    """A run with a known enqueue: the FiberEnqueue before it of the same fiber. waker is the run that
    caused the wake: the run of the FiberWakeWhileSuspending before the enqueue if any, else actor, the run
    that wrote the enqueue. quality is ok, or cut when FIBER was off between the enqueue and the run.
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


@dataclass(slots=True, eq=False)
class DispatchPass:
    """A handleReadyQueue pass closed by a DispatchPass record, with the local runs of its ring since the
    previous one. quality is ok when members match dispatched, left_open for the first pass of a ring that
    lost older records, cut when FIBER or SCHED was off during it, mismatch otherwise.
    """

    record: Record
    epoch: RingEpoch
    dispatched: int
    members: list[Run]
    quality: str


@dataclass(slots=True, eq=False)
class Park:
    """A park of a scheduler thread: Park to Unpark in the same ring. quality is ok, right_open (the ring
    ends inside it) or cut (SCHED was off, the ring changed owner, or another Park came first).
    """

    record: Record
    epoch: RingEpoch
    last: Record
    end: Record | None = None
    quality: str = "open"


@dataclass(slots=True, eq=False)
class IoOp:
    """An IoEnqueue and the IoComplete of the same (future, processor) after it. quality is ok, right_open
    (no completion in the dump), ambiguous (a later IoEnqueue reused the key first) or cut (IO was off
    between the enqueue and the completion)."""

    enqueue: Record
    future: int
    processor: int | None
    actor: Run | None
    complete: Record | None = None
    quality: str = "open"


@dataclass
class Facts:
    """The reconstruction of one dump. actor[eid] is the run during which record eid was written in its ring."""

    coverage: Coverage
    actor: list[Run | None]
    runs: list[Run] = field(default_factory=list)
    run_by_eid: dict[int, Run] = field(default_factory=dict)
    run_by_steal: dict[int, Run] = field(default_factory=dict)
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


def _walk_ring(facts: Facts, dump: Dump, buffer: Buffer, records: list[Record]) -> None:
    """Runs, actors, dispatch passes and parks of one ring, in slot order."""
    coverage = facts.coverage
    has_gaps = coverage.has_gaps
    actor = facts.actor
    current: Run | None = None
    steals: dict[int, Record] = {}
    members: list[Run] = []
    pass_cut = False
    pass_left_open = False
    park: Park | None = None
    epoch: RingEpoch | None = None
    last_cycles = records[0].cycles if records else 0
    for record in records:
        if epoch is None or record.epoch != epoch.epoch_id:
            # A new owner: nothing open in the ring continues across the attach.
            _close_open_run(current)
            _close_open_park(park)
            current = None
            park = None
            steals.clear()
            members = []
            pass_cut = False
            pass_left_open = epoch is None and buffer.has_lost_history()
            epoch = dump.epochs[record.epoch]
        cycles = record.cycles
        if has_gaps:
            if coverage.has_gap(FIBER, last_cycles, cycles):
                _close_open_run(current)
                current = None
                steals.clear()
                pass_cut = True
            if coverage.has_gap(SCHED, last_cycles, cycles):
                # The DispatchPass of these runs may be lost: they belong to no visible pass.
                members = []
                pass_cut = True
                _close_open_park(park)
                park = None
            last_cycles = max(last_cycles, cycles)

        role = record.event.role
        if role == "FiberRun":
            _close_open_run(current)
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
        if park is not None:
            park.last = record

        if role in ("FiberSwitchOut", "FiberStop"):
            if current is not None and current.fiber == record.get("fiber"):
                current.end = record
                current.quality = "ok"
                current = None
        elif role == "FiberSteal":
            steals[record.get("fiber")] = record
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

    end_cycles = dump.end_cycles
    if current is not None:
        cut = has_gaps and coverage.has_gap(FIBER, current.last.cycles, end_cycles)
        current.quality = "cut" if cut else "right_open"
    if park is not None:
        cut = has_gaps and coverage.has_gap(SCHED, park.last.cycles, end_cycles)
        park.quality = "cut" if cut else "right_open"


class _QueueLengths:
    """Ready queue length of each CPU from the enqueues and dequeues seen; unknown (None) until a baseline:
    the start of a dump that lost no record, or a park of the CPU's scheduler thread (its queue is empty).
    A dequeue from a queue counted empty, and a FIBER gap, make the length unknown again.
    """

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

    def set_empty(self, cpu: int) -> None:
        self.lengths[cpu] = 0

    def forget(self) -> None:
        self.lengths.clear()
        self.known = False


def _pair_across_rings(facts: Facts, dump: Dump) -> None:
    """Ready waits, IO operations and queue lengths, in (cycles, ring, slot) order."""
    coverage = facts.coverage
    has_gaps = coverage.has_gaps
    actor = facts.actor
    pending: dict[int, tuple[Record, Record | None, Record | None]] = {}
    wakes: dict[int, Record] = {}
    switch_outs: dict[int, Record] = {}
    open_ios: dict[tuple[int, int], IoOp] = {}
    complete = not any(buffer.has_lost_history() for buffer in dump.buffers)
    first_cycles = dump.records[0].cycles if dump.records else 0
    lengths = _QueueLengths(
        complete and not coverage.has_gap(FIBER, first_cycles, first_cycles)
    )
    last_cycles = first_cycles
    for record in dump.records:
        role = record.event.role
        if not role:
            continue
        cycles = record.cycles
        if has_gaps:
            if coverage.has_gap(FIBER, last_cycles, cycles):
                lengths.forget()
            last_cycles = max(last_cycles, cycles)

        if role == "FiberEnqueue":
            fiber = record.get("fiber")
            wake = wakes.pop(fiber, None)
            if (
                wake is not None
                and has_gaps
                and coverage.has_gap(FIBER, wake.cycles, cycles)
            ):
                wake = None
            switch_out = switch_outs.pop(fiber, None)
            if (
                switch_out is not None
                and has_gaps
                and coverage.has_gap(FIBER, switch_out.cycles, cycles)
            ):
                switch_out = None
            pending[fiber] = (record, wake, switch_out)
            target = _get_processor(record, "target")
            if target is not None:
                lengths.enqueue(target)
        elif role == "FiberWakeWhileSuspending":
            wakes[record.get("fiber")] = record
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
                enqueue, wake, switch_out = entry
                target = _get_processor(enqueue, "target")
                enqueue_actor = actor[enqueue.eid]
                cut = has_gaps and coverage.has_gap(FIBER, enqueue.cycles, cycles)
                facts.ready_waits.append(
                    ReadyWait(
                        run,
                        enqueue,
                        target,
                        enqueue_actor,
                        actor[wake.eid] if wake is not None else enqueue_actor,
                        wake,
                        switch_out,
                        "cut" if cut else "ok",
                    )
                )
            processor = run.epoch.processor
            # Only a fiber whose enqueue to this CPU was counted leaves its local queue here.
            if run.source == "local" and processor is not None and target == processor:
                run.queue_length = lengths.dequeue(processor)
        elif role == "Park":
            epoch = dump.epochs[record.epoch]
            if epoch.kind == "scheduler" and epoch.processor is not None:
                lengths.set_empty(epoch.processor)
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
            elif has_gaps and coverage.has_gap(IO, matched.enqueue.cycles, cycles):
                matched.quality = "cut"
                facts.io_unmatched += 1
            else:
                matched.complete = record
                matched.quality = "ok"
    for op in open_ios.values():
        cut = has_gaps and coverage.has_gap(IO, op.enqueue.cycles, dump.end_cycles)
        op.quality = "cut" if cut else "right_open"


def _find_holders(facts: Facts) -> None:
    """The run executing on the target CPU of each ready wait when the fiber was queued there. A run without
    an end holds its CPU only up to the last record of its ring written during it."""
    starts: dict[int, list[int]] = {}
    cpu_runs: dict[int, list[Run]] = {}
    for run in facts.runs:
        processor = run.epoch.processor
        if run.epoch.kind == "scheduler" and processor is not None:
            starts.setdefault(processor, []).append(run.record.ns)
            cpu_runs.setdefault(processor, []).append(run)
    for wait in facts.ready_waits:
        if wait.target is None or wait.target not in starts:
            continue
        ns = wait.enqueue.ns
        index = bisect.bisect_right(starts[wait.target], ns) - 1
        if index < 0:
            continue
        run = cpu_runs[wait.target][index]
        if run.end is not None:
            if run.end.ns > ns:
                wait.holder = run
        elif run.last.ns >= ns:
            wait.holder = run


def build_facts(dump: Dump) -> Facts:
    """Reconstruct the facts of dump."""
    facts = Facts(Coverage(dump), [None] * len(dump.records))
    for buffer, records in zip(dump.buffers, dump.rings):
        _walk_ring(facts, dump, buffer, records)
    facts.runs.sort(key=lambda run: run.record.eid)
    facts.passes.sort(key=lambda item: item.record.eid)
    facts.parks.sort(key=lambda park: park.record.eid)
    _pair_across_rings(facts, dump)
    _find_holders(facts)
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
