"""Scheduler facts of a decoded trace dump, reconstructed once for stats, perfetto and the SQLite index.

Ring-local facts (fiber runs and the record actors, dispatch passes, parks) come from each ring in slot
order. Cross-ring facts (ready waits with their waker and holder, IO operations, ready queue lengths) come
from all records in (cycles, ring, slot) order; raw cycles decide, records with equal cycles are taken as
one group, and a cross-ring tie is ambiguous. The change history of the dump bounds every fact: a fact that
spans a time a group or an event it needs was off, or a time the history does not cover, is cut, not
invented. A pair that starts before every ring retains its records is ambiguous: a lost record may have
come between. In a dump whose coverage is not known at all, a fact the records support is unproven.
"""

import bisect
import copy
import re
from dataclasses import dataclass, field

from ci.commands.trace import (
    INVALID_PROCESSOR,
    Dump,
    Record,
    RingEpoch,
    TraceParams,
    parse_fiber,
)

NEVER = 1 << 64

# What each kind of fact needs recorded: Scheduler groups and Scheduler events. run: a run and the actor of
# the records during it; wait: the pairing of an enqueue with the next run; wake: the waker of a wake during
# the suspend callback; steal: the source of a run and its pass membership.
REQUIREMENTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "run": (("FIBER",), ("FiberRun", "FiberSwitchOut", "FiberStop")),
    "wait": (("FIBER",), ("FiberRun", "FiberEnqueue")),
    "wake": (("FIBER",), ("FiberWakeWhileSuspending", "FiberSuspendCancel")),
    "steal": (("FIBER",), ("FiberSteal",)),
    "pass": (("SCHED",), ("DispatchPass",)),
    "park": (("SCHED",), ("Park", "Unpark")),
    "io": (("IO",), ("IoEnqueue", "IoComplete")),
    "verdict": (("WIDTH",), ("WindowVerdict",)),
}

# What one ring's part of a fact needs recorded on that ring, for the coverage around a change: the
# enqueue and the run of a ready wait, the wake and the cancel of a wake during the suspend callback, the
# enqueue and the completion of an IO. The other kinds of facts lie in one ring and need all of their
# REQUIREMENTS there.
LEG_REQUIREMENTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "enqueue": (("FIBER",), ("FiberEnqueue",)),
    "dequeue": (("FIBER",), ("FiberRun",)),
    "wake_leg": (("FIBER",), ("FiberWakeWhileSuspending",)),
    "cancel_leg": (("FIBER",), ("FiberSuspendCancel",)),
    "io_enqueue": (("IO",), ("IoEnqueue",)),
    "io_complete": (("IO",), ("IoComplete",)),
}

# The order of the records of one ring-crossing group with equal cycles: the start of a pair before its end,
# so the pair is found and marked ambiguous whatever the ring numbers.
TIE_ORDER = {
    "FiberWakeWhileSuspending": 0,
    "FiberSwitchOut": 0,
    "FiberEnqueue": 0,
    "IoEnqueue": 0,
    "FiberSuspendCancel": 1,
}
TIE_ORDER_LAST = 2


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


def _is_inside(intervals: tuple[list[int], list[int]], cycles: int) -> bool:
    starts, ends = intervals
    index = bisect.bisect_right(starts, cycles) - 1
    return index >= 0 and ends[index] > cycles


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
    or the time after the snapshot, the configuration horizon. end is that horizon, else the end of the dump;
    a fact still open at the end of the observation is right_open only when no record is past the horizon.
    known is False when the dump proves nothing about the events: no change history, no snapshot (a binary
    or a gdb save without event switch history), or more disabled events than the dump lists; then every
    group and event counts as on, and the facts the records support are unproven."""

    def __init__(self, dump: Dump) -> None:
        self.known = (
            dump.history_entries > 0
            and dump.snapshot_cycles > 0
            and not dump.disabled_overflow
        )
        shared: list[tuple[int, int]] = []
        entries = [cycles for cycles, _ in dump.mask_history]
        entries += [cycles for cycles, _, _ in dump.event_switches]
        if dump.is_history_truncated() and entries:
            shared.append((0, min(entries)))
        if dump.snapshot_cycles:
            shared.append((dump.snapshot_cycles + 1, NEVER))
        self.end = dump.snapshot_cycles or dump.end_cycles
        # The newest record: past the configuration horizon, the dump observed time it cannot vouch for.
        self.observation_end = dump.records[-1].cycles if dump.records else 0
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
        requirement_keys = {
            requirement: set(groups)
            | {str(event_ids[name]) for name in events if name in event_ids}
            for requirement, (groups, events) in (
                REQUIREMENTS | LEG_REQUIREMENTS
            ).items()
        }
        self.ring_off = _get_ring_off(dump, requirement_keys)
        # Per relationship, where any ring that writes its records may have dropped one.
        self.any_off: dict[str, tuple[list[int], list[int]]] = {}
        if self.ring_off:
            self.any_off = {
                "wait": _get_any_ring_off(
                    dump,
                    self.ring_off,
                    {"FiberEnqueue": "enqueue", "FiberRun": "dequeue"},
                ),
                "io": _get_any_ring_off(
                    dump,
                    self.ring_off,
                    {"IoEnqueue": "io_enqueue", "IoComplete": "io_complete"},
                ),
            }
        self.has_gaps = bool(self.ring_off) or any(
            starts for starts, _ in self.off.values()
        )

    def has_gap(
        self,
        requirement: str,
        begin: int,
        end: int,
        legs: tuple[tuple[int, str], ...] = (),
    ) -> bool:
        """True when requirement is not proven recorded at some point of the cycles between begin and end, in
        either order (a ring's TSC can step back), for every ring, or when a leg (a ring and the requirement
        of that ring's part of the fact) is not."""
        if begin > end:
            begin, end = end, begin
        if _overlaps(self.off[requirement], begin, end):
            return True
        return any(
            _overlaps(self.ring_off[leg], begin, end)
            for leg in legs
            if leg in self.ring_off
        )

    def has_any_ring_gap(self, relationship: str, begin: int, end: int) -> bool:
        """True when a ring that writes the records of relationship (wait or io) may have dropped one
        between begin and end, in either order."""
        intervals = self.any_off.get(relationship)
        if intervals is None:
            return False
        if begin > end:
            begin, end = end, begin
        return _overlaps(intervals, begin, end)

    def has_gap_until_end(
        self, requirement: str, cycles: int, legs: tuple[tuple[int, str], ...] = ()
    ) -> bool:
        """True when requirement is not proven recorded from cycles to the end of the observation: up to the
        configuration horizon, at cycles itself when it is past the horizon, and through any records after
        the horizon, which the history does not cover."""
        if self.observation_end > self.end:
            return True
        return self.has_gap(requirement, cycles, max(cycles, self.end), legs)

    def get_gap_start(
        self,
        requirement: str,
        begin: int,
        end: int,
        legs: tuple[tuple[int, str], ...] = (),
    ) -> int | None:
        """The first cycles between begin and end, in either order, at which requirement is not proven
        recorded for every ring, or a leg on its ring, or None."""
        if begin > end:
            begin, end = end, begin
        candidates = [
            _get_overlap_start(intervals, begin, end)
            for intervals in [self.off[requirement]]
            + [self.ring_off[leg] for leg in legs if leg in self.ring_off]
        ]
        found = [start for start in candidates if start is not None]
        return min(found) if found else None


def _overlaps(intervals: tuple[list[int], list[int]], begin: int, end: int) -> bool:
    """True when one of the [start, end) intervals meets [begin, end]."""
    starts, ends = intervals
    if not starts:
        return False
    index = bisect.bisect_right(starts, end) - 1
    return index >= 0 and ends[index] > begin


def _get_overlap_start(
    intervals: tuple[list[int], list[int]], begin: int, end: int
) -> int | None:
    """The first cycles of [begin, end] inside one of the [start, end) intervals, or None."""
    starts, ends = intervals
    index = bisect.bisect_right(starts, begin) - 1
    if index >= 0 and ends[index] > begin:
        return begin
    if index + 1 < len(starts) and starts[index + 1] <= end:
        return starts[index + 1]
    return None


def _get_transitions(
    dump: Dump,
) -> list[tuple[int, str, bool, frozenset[str], int]]:
    """The changes of the history as (cycles, key, enabled, proof, published): key is a Scheduler group name
    for a group mask change and the event id, as text, for a switch; proof is the keys whose record after an
    ON change shows that the ring's thread sees the new configuration (all groups share one mask word, so a
    record of any group the same change turned on is proof for each of them); published is the TSC by which
    every thread saw the change, 0 when not proven. The first mask line is the mask at initialize, or the
    baseline of a truncated history, and is no change."""
    transitions: list[tuple[int, str, bool, frozenset[str], int]] = []
    names = {
        bit: name
        for bit, (provider, name) in dump.groups.items()
        if provider == "Scheduler"
    }
    previous: int | None = None
    for index, (cycles, mask) in enumerate(dump.mask_history):
        published = (
            dump.mask_published[index] if index < len(dump.mask_published) else 0
        )
        if previous is not None:
            turned_on = frozenset(
                name
                for bit, name in names.items()
                if not previous >> bit & 1 and mask >> bit & 1
            )
            for bit, name in names.items():
                was, now = previous >> bit & 1, mask >> bit & 1
                if was != now:
                    transitions.append((cycles, name, bool(now), turned_on, published))
        previous = mask
    for index, (cycles, event_id, enabled) in enumerate(dump.event_switches):
        published = (
            dump.switch_published[index] if index < len(dump.switch_published) else 0
        )
        key = str(event_id)
        transitions.append((cycles, key, enabled, frozenset((key,)), published))
    return transitions


def _get_ring_off(
    dump: Dump, requirement_keys: dict[str, set[str]]
) -> dict[tuple[int, str], tuple[list[int], list[int]]]:
    """The per-ring intervals of each requirement around its changes. A probe does not synchronize with the
    change itself. A change published at P (every thread saw it by then) leaves [C, P] unknown on every ring,
    and before an OFF change [C - the ring's largest backward TSC step, C], since a probe with an earlier TSC
    may already see it. An unpublished change falls back to proof in the ring: after an ON change at C the
    ring counts as covered only from its first record at or after C that shows the new configuration (a
    record of the group or event, or of another group the change turned on); before an OFF change, the same
    backward-step allowance."""
    transitions = _get_transitions(dump)
    if not transitions:
        return {}
    keys = {key for _, key, _, _, published in transitions if not published}
    keys |= {
        key
        for _, _, _, proof, published in transitions
        if not published
        for key in proof
    }
    ring_off: dict[tuple[int, str], tuple[list[int], list[int]]] = {}
    for ring, records in enumerate(dump.rings):
        # The sorted cycles of the records of each group and event an unpublished change needs as proof.
        cycles_of: dict[str, list[int]] = {key: [] for key in keys}
        if keys:
            for record in records:
                if record.event.provider != "Scheduler":
                    continue
                for key in (record.event.group, str(record.event.id)):
                    if key in cycles_of:
                        cycles_of[key].append(record.cycles)
            for key_cycles in cycles_of.values():
                key_cycles.sort()
        allowance = _get_backward_step(records)
        intervals_of: dict[str, list[tuple[int, int]]] = {}
        for cycles, key, enabled, proof, published in transitions:
            if published:
                start = cycles if enabled else max(0, cycles - allowance)
                interval = (start, max(published, cycles) + 1)
            elif enabled:
                first = NEVER
                for proof_key in proof:
                    found = cycles_of[proof_key]
                    index = bisect.bisect_left(found, cycles)
                    if index < len(found):
                        first = min(first, found[index])
                interval = (cycles, first)
            else:
                interval = (max(0, cycles - allowance), cycles + 1)
            intervals_of.setdefault(key, []).append(interval)
        for requirement, requirement_key_set in requirement_keys.items():
            intervals = [
                interval
                for key in requirement_key_set
                for interval in intervals_of.get(key, [])
            ]
            if intervals:
                ring_off[(ring, requirement)] = _merge_intervals(intervals)
    return ring_off


# The pair records a thread of each kind can write. A scheduler thread writes them all; a worker runs
# thread-mode fibers, so it runs, enqueues and issues IO (counted for completions too, conservatively); an
# external thread enqueues and wakes fibers and, through its proxy fiber, issues IO, but runs no fiber and
# drains no completion.
KIND_ROLES: dict[str, tuple[str, ...]] = {
    "scheduler": ("FiberEnqueue", "FiberRun", "IoEnqueue", "IoComplete"),
    "worker": ("FiberEnqueue", "FiberRun", "IoEnqueue", "IoComplete"),
    "external": ("FiberEnqueue", "IoEnqueue"),
}


def _get_ring_roles(dump: Dump, ring: int) -> set[str]:
    """The pair records the owners of a ring can write, by their kinds; every pair record for an owner whose
    kind is not known, and none for a ring that holds no record."""
    kinds = {epoch.kind for epoch in dump.epochs if epoch.ring == ring}
    known = all(epoch.quality == "ok" for epoch in dump.epochs if epoch.ring == ring)
    buffer = dump.buffers[ring]
    if not dump.rings[ring] and buffer.slots == 0:
        return set()
    if not known or not kinds:
        kinds.add(buffer.kind if buffer.kind in KIND_ROLES else "scheduler")
    return {
        role for kind in kinds for role in KIND_ROLES.get(kind, KIND_ROLES["scheduler"])
    }


def _get_any_ring_off(
    dump: Dump,
    ring_off: dict[tuple[int, str], tuple[list[int], list[int]]],
    legs: dict[str, str],
) -> tuple[list[int], list[int]]:
    """The union over the rings of their unknown intervals for each leg (by the role of its records) whose
    records the ring's owners can write, by their thread kinds (KIND_ROLES): there the ring may have dropped
    an intervening record of a pair whose ends lie on other rings."""
    intervals: list[tuple[int, int]] = []
    for ring in range(len(dump.rings)):
        roles = _get_ring_roles(dump, ring)
        for role, leg in legs.items():
            if role in roles:
                starts, ends = ring_off.get((ring, leg), ([], []))
                intervals += zip(starts, ends)
    return _merge_intervals(intervals)


@dataclass(slots=True, eq=False)
class Run:
    """A run of a fiber: FiberRun to FiberSwitchOut or FiberStop in the same ring. quality is ok, unproven,
    right_open (the dump ends inside it) or cut (a run event or FIBER was not proven recorded, or the ring
    changed owner, during it: its end is unknown); last is the last record of the ring written during it.
    source is local, steal, the kind of a non-scheduler owner, or unknown when the owner is unknown or a
    steal would not have been recorded. migrated is True when the previous scheduler run of the fiber in the
    dump ran on another CPU."""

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
    caused the wake: for an enqueue right after a FiberSuspendCancel in its ring, the run of the
    FiberWakeWhileSuspending of that suspension; else actor, the run that wrote the enqueue. quality is ok,
    unproven, cut (FiberEnqueue, FiberRun or FIBER was not proven recorded between the enqueue and the run)
    or ambiguous (a lost record or an equal TSC across rings may belong between them). holder_quality is none for a shared-queue enqueue (no target CPU), ok
    (holder is the run on the target CPU, or None for an idle CPU), unknown (the target ring, its actor, or
    the coverage does not show that time) or ambiguous (equal TSC or overlapping runs). waker_quality is ok,
    or unknown when the run that wrote the enqueue or the wake is not known, the wake of a cancelled
    suspension is missing, or the wake events were not proven recorded during the suspension.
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
    previous one. quality is ok or unproven when members match dispatched, left_open for the first pass of a
    ring that lost older records, cut when a run, steal or pass event or group was not proven recorded during
    it, mismatch otherwise."""

    record: Record
    epoch: RingEpoch
    dispatched: int
    members: list[Run]
    quality: str


@dataclass(slots=True, eq=False)
class Park:
    """A park of a scheduler thread: Park to Unpark in the same ring. quality is ok, unproven, right_open
    (the ring ends inside it) or cut (Park, Unpark or SCHED was not proven recorded, the ring changed owner,
    or another Park came first)."""

    record: Record
    epoch: RingEpoch
    last: Record
    end: Record | None = None
    quality: str = "open"


@dataclass(slots=True, eq=False)
class IoOp:
    """An IoEnqueue and the IoComplete of the same (future, processor) after it. quality is ok; unproven;
    right_open (no completion in the dump); ambiguous (a later IoEnqueue reused the key first, a lost record
    may belong after the enqueue, or the enqueue and the completion have equal TSC values in different
    rings); cut (IoEnqueue, IoComplete or IO was not proven recorded between them)."""

    enqueue: Record
    future: int
    processor: int | None
    actor: Run | None
    complete: Record | None = None
    quality: str = "open"


@dataclass(slots=True, eq=False)
class OpenEnqueue:
    """A FiberEnqueue no run of the fiber followed in the dump: the fiber was still queued. switch_out is
    the FiberSwitchOut of the fiber before it. quality is right_open (queued to the end of the observation),
    unproven (the same, in a dump whose coverage is not known), cut (FiberEnqueue, FiberRun or FIBER was not
    proven recorded after it) or ambiguous (a ring may have lost the run). A PROXY enqueue wakes a thread,
    not a scheduler queue, and is not one."""

    enqueue: Record
    switch_out: Record | None
    quality: str


@dataclass
class Facts:
    """The reconstruction of one dump. actor[eid] is the run during which record eid was written in its
    ring; actor_unknown holds the eids whose actor is unknown, not none, and unknown_actor the cycles of
    each ring where it is: after a run was cut, and at the start of a ring that lost older records, until
    the next run starts or the unseen run ends. complete_from is the TSC up to which a ring may have lost
    records, per kind of pair: complete_from for ready waits and wakes, io_complete_from for IO.
    open_enqueues are the enqueues no run followed in the dump."""

    coverage: Coverage
    actor: list[Run | None]
    complete_from: int = 0
    io_complete_from: int = 0
    actor_unknown: set[int] = field(default_factory=set)
    unknown_actor: dict[int, tuple[list[int], list[int]]] = field(default_factory=dict)
    runs: list[Run] = field(default_factory=list)
    run_by_eid: dict[int, Run] = field(default_factory=dict)
    run_by_steal: dict[int, Run] = field(default_factory=dict)
    cancel_by_enqueue: dict[int, Record] = field(default_factory=dict)
    ready_waits: list[ReadyWait] = field(default_factory=list)
    open_enqueues: list[OpenEnqueue] = field(default_factory=list)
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


class _RingWalk:
    """The ring-local state of _walk_ring."""

    def __init__(self, facts: Facts, lost_history: bool) -> None:
        self.facts = facts
        self.current: Run | None = None
        self.steals: dict[int, Record] = {}
        self.cancels: dict[int, Record] = {}
        self.members: list[Run] = []
        self.pass_cut = False
        self.pass_left_open = False
        self.park: Park | None = None
        self.actor_known = not lost_history
        # The FiberSteal of the next run may be lost: at the start of a ring that lost older records, and
        # after a gap in the run or steal coverage.
        self.steal_unknown = lost_history
        self.unknown_since = 0
        self.unknown_intervals: list[tuple[int, int]] = []

    def lose_actor(self, cycles: int) -> None:
        """The run of the ring from cycles on is not known."""
        if self.current is not None:
            _close_open_run(self.current)
            self.current = None
        if self.actor_known:
            self.actor_known = False
            self.unknown_since = cycles

    def know_actor(self, cycles: int) -> None:
        if not self.actor_known:
            self.unknown_intervals.append((self.unknown_since, cycles))
            self.actor_known = True


def _walk_ring(
    facts: Facts, dump: Dump, ring: int, lost_history: bool, records: list[Record]
) -> None:
    """Runs, actors, dispatch passes and parks of one ring, in slot order."""
    coverage = facts.coverage
    has_gaps = coverage.has_gaps
    actor = facts.actor
    walk = _RingWalk(facts, lost_history)

    def own(requirement: str) -> tuple[tuple[int, str], ...]:
        return ((ring, requirement),)

    epoch: RingEpoch | None = None
    last_cycles = records[0].cycles if records else 0
    previous_cycles = last_cycles
    for record in records:
        cycles = record.cycles
        if epoch is None or record.epoch != epoch.epoch_id:
            # A new owner: nothing open in the ring continues across the attach.
            if walk.current is not None:
                walk.lose_actor(cycles)
            _close_open_park(walk.park)
            walk.park = None
            walk.steals.clear()
            walk.cancels.clear()
            walk.members = []
            walk.pass_cut = False
            walk.pass_left_open = epoch is None and lost_history
            epoch = dump.epochs[record.epoch]
        if has_gaps:
            if coverage.has_gap("run", last_cycles, cycles, own("run")):
                gap = coverage.get_gap_start("run", last_cycles, cycles, own("run"))
                walk.lose_actor(gap if gap is not None else cycles)
                walk.steal_unknown = True
                walk.steals.clear()
                walk.cancels.clear()
                walk.pass_cut = True
            if coverage.has_gap("wake", last_cycles, cycles, own("wake")):
                walk.cancels.clear()
            if coverage.has_gap("steal", last_cycles, cycles, own("steal")):
                walk.steal_unknown = True
                walk.steals.clear()
            if coverage.has_gap("pass", last_cycles, cycles, own("pass")):
                # The DispatchPass of these runs may be lost: they belong to no visible pass.
                walk.members = []
                walk.pass_cut = True
            if coverage.has_gap("park", last_cycles, cycles, own("park")):
                _close_open_park(walk.park)
                walk.park = None
            last_cycles = max(last_cycles, cycles)

        role = record.event.role
        if role == "FiberRun":
            _close_open_run(walk.current)
            walk.know_actor(cycles)
            fiber = record.get("fiber")
            walk.cancels.pop(fiber, None)
            steal = walk.steals.pop(fiber, None)
            victim: int | None = None
            if steal is not None:
                source = "steal"
                victim = _get_processor(steal, "victim")
            elif epoch.quality != "ok":
                source = "unknown"
            elif epoch.kind != "scheduler":
                source = epoch.kind
            elif has_gaps and coverage.has_gap(
                "steal", previous_cycles, cycles, own("steal")
            ):
                # A steal right before this run would not have been recorded.
                source = "unknown"
                walk.pass_cut = True
            elif walk.steal_unknown:
                # Its FiberSteal may be among the records lost before this one; the pass it would belong to
                # is then not complete, unless it is the first pass of a ring that lost older records.
                source = "unknown"
                if not walk.pass_left_open:
                    walk.pass_cut = True
            else:
                source = "local"
            walk.steal_unknown = False
            walk.current = Run(record, fiber, epoch, source, victim, record, steal)
            facts.runs.append(walk.current)
            facts.run_by_eid[record.eid] = walk.current
            if steal is not None:
                facts.run_by_steal[steal.eid] = walk.current
            if source == "local":
                walk.members.append(walk.current)
        current = walk.current
        actor[record.eid] = current
        if current is not None:
            current.last = record
        elif not walk.actor_known:
            facts.actor_unknown.add(record.eid)
        if walk.park is not None:
            walk.park.last = record
        previous_cycles = cycles

        if role in ("FiberSwitchOut", "FiberStop"):
            fiber = record.get("fiber")
            walk.cancels.pop(fiber, None)
            if current is not None and current.fiber == fiber:
                current.end = record
                current.quality = "ok"
                walk.current = None
            elif current is None:
                # The end of a run the ring did not show: the thread is idle after it.
                walk.know_actor(cycles)
        elif role == "FiberSteal":
            walk.steals[record.get("fiber")] = record
        elif role == "FiberSuspendCancel":
            walk.cancels[record.get("fiber")] = record
        elif role == "FiberEnqueue":
            cancel = walk.cancels.pop(record.get("fiber"), None)
            if cancel is not None:
                facts.cancel_by_enqueue[record.eid] = cancel
        elif role == "DispatchPass":
            _add_pass(facts, walk, record, epoch)
        elif role == "Park":
            _close_open_park(walk.park)
            walk.park = Park(record, epoch, record)
            facts.parks.append(walk.park)
        elif role == "Unpark" and walk.park is not None:
            walk.park.end = record
            walk.park.quality = "ok"
            walk.park = None

    if walk.current is not None:
        cut = coverage.has_gap_until_end("run", walk.current.last.cycles, own("run"))
        walk.current.quality = "cut" if cut else "right_open"
    if walk.park is not None:
        cut = coverage.has_gap_until_end("park", walk.park.last.cycles, own("park"))
        walk.park.quality = "cut" if cut else "right_open"
    if not walk.actor_known:
        walk.unknown_intervals.append((walk.unknown_since, NEVER))
    facts.unknown_actor[ring] = _merge_intervals(walk.unknown_intervals)


def _add_pass(facts: Facts, walk: _RingWalk, record: Record, epoch: RingEpoch) -> None:
    dispatched = record.get("dispatched")
    if walk.pass_cut:
        quality = "cut"
    elif len(walk.members) == dispatched:
        quality = "ok"
    elif walk.pass_left_open:
        quality = "left_open"
    else:
        quality = "mismatch"
    facts.passes.append(DispatchPass(record, epoch, dispatched, walk.members, quality))
    for member in walk.members:
        member.pass_record = record
    walk.members = []
    walk.pass_cut = False
    walk.pass_left_open = False


class _QueueLengths:
    """An estimate of each CPU's ready queue length from the enqueues and dequeues seen. It starts at zero
    only in a dump with known coverage where no ring lost records, before the capture start included;
    otherwise every length is unknown (None). Enqueue and run timestamps do not order exactly against the
    queue operations, so the length is an estimate; a dequeue from a queue counted empty, and a gap in the
    wait or steal coverage, make it unknown for good."""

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


def _order_tie_group(group: list[Record]) -> list[Record]:
    """The records of one group with equal cycles: each ring in slot order, and across rings the ring that
    still holds the start of a pair (TIE_ORDER) first, so a start behind other records of its ring still
    comes before the end of its pair."""
    rings: dict[int, list[Record]] = {}
    for record in group:
        rings.setdefault(record.buffer, []).append(record)
    heads = {ring: 0 for ring in rings}
    ordered: list[Record] = []

    def get_priority(ring: int) -> tuple[int, int]:
        remaining = rings[ring][heads[ring] :]
        priority = min(
            TIE_ORDER.get(record.event.role, TIE_ORDER_LAST) for record in remaining
        )
        return priority, ring

    while len(ordered) < len(group):
        ring = min(
            (ring for ring, index in heads.items() if index < len(rings[ring])),
            key=get_priority,
        )
        ordered.append(rings[ring][heads[ring]])
        heads[ring] += 1
    return ordered


class _Pairing:
    """The cross-ring state of _pair_across_rings."""

    def __init__(self, facts: Facts, dump: Dump) -> None:
        self.facts = facts
        self.coverage = facts.coverage
        self.pending: dict[int, tuple[Record, Record | None, Record | None, str]] = {}
        self.wakes: dict[int, Record] = {}
        self.open_cancels: dict[int, tuple[Record, Record | None]] = {}
        self.switch_outs: dict[int, Record] = {}
        self.open_ios: dict[tuple[int, int], IoOp] = {}
        self.missing_buffers = dump.missing_buffers
        lost = any(buffer.has_lost_history() for buffer in dump.buffers)
        first_cycles = dump.records[0].cycles if dump.records else 0
        self.lengths = _QueueLengths(
            self.coverage.known
            and not lost
            and not self.coverage.has_gap("wait", first_cycles, first_cycles)
            and not self.coverage.has_gap("steal", first_cycles, first_cycles)
        )

    def is_retained(self, record: Record) -> bool:
        """True when no ring that holds fiber records may have lost one after this one."""
        return record.cycles > self.facts.complete_from

    def is_io_retained(self, record: Record) -> bool:
        """True when no ring that holds IO records may have lost one after this one."""
        return record.cycles > self.facts.io_complete_from

    def get_waker_quality(
        self,
        enqueue: Record,
        cancel: Record | None,
        episode: tuple[Record, Record | None] | None,
        switch_out: Record | None,
    ) -> tuple[Record | None, str]:
        """The wake of an enqueue and the waker quality."""
        coverage = self.coverage
        facts = self.facts
        if cancel is not None:
            if episode is None or episode[0] is not cancel or episode[1] is None:
                return None, "unknown"
            wake = episode[1]
            if (
                wake.eid in facts.actor_unknown
                or not self.is_retained(wake)
                or _is_tie(wake, cancel)
                or coverage.has_gap(
                    "wake",
                    wake.cycles,
                    enqueue.cycles,
                    ((wake.buffer, "wake_leg"), (enqueue.buffer, "cancel_leg")),
                )
            ):
                return wake, "unknown"
            return wake, "ok"
        if enqueue.eid in facts.actor_unknown:
            return None, "unknown"
        if facts.actor[enqueue.eid] is None:
            # A deferred enqueue whose cancel or wake was not recorded would look like this one, and so
            # would one caused by a thread that found no free ring.
            since = switch_out.cycles if switch_out is not None else enqueue.cycles
            if coverage.has_gap(
                "wake", since, enqueue.cycles, ((enqueue.buffer, "cancel_leg"),)
            ):
                return None, "unknown"
            if self.missing_buffers:
                return None, "unknown"
        return None, "ok"

    def take(self, record: Record) -> None:
        role = record.event.role
        if role == "FiberEnqueue":
            self.take_enqueue(record)
        elif role == "FiberWakeWhileSuspending":
            self.wakes[record.get("fiber")] = record
        elif role == "FiberSuspendCancel":
            fiber = record.get("fiber")
            self.open_cancels[fiber] = (record, self.wakes.pop(fiber, None))
        elif role == "FiberSwitchOut":
            fiber = record.get("fiber")
            self.switch_outs[fiber] = record
            self.open_cancels.pop(fiber, None)
        elif role == "FiberSteal":
            victim = _get_processor(record, "victim")
            length = self.lengths.dequeue(victim) if victim is not None else None
            stolen = self.facts.run_by_steal.get(record.eid)
            if stolen is not None:
                stolen.queue_length = length
        elif role == "FiberRun":
            self.take_run(record)
        elif role == "IoEnqueue":
            key = (record.get("future"), record.get("processor"))
            older = self.open_ios.get(key)
            if older is not None:
                older.quality = "ambiguous"
            op = IoOp(
                record,
                key[0],
                _get_processor(record, "processor"),
                self.facts.actor[record.eid],
            )
            self.open_ios[key] = op
            self.facts.io_ops.append(op)
        elif role == "IoComplete":
            self.take_complete(record)

    def take_enqueue(self, record: Record) -> None:
        coverage = self.coverage
        fiber = record.get("fiber")
        cancel = self.facts.cancel_by_enqueue.get(record.eid)
        episode = self.open_cancels.pop(fiber, None)
        self.wakes.pop(fiber, None)
        switch_out = self.switch_outs.pop(fiber, None)
        rings: tuple[tuple[int, str], ...] = ()
        if switch_out is not None:
            rings = ((switch_out.buffer, "run"), (record.buffer, "enqueue"))
        if switch_out is not None and (
            coverage.has_gap("run", switch_out.cycles, record.cycles, rings)
            or coverage.has_gap("wait", switch_out.cycles, record.cycles, rings)
            or not self.is_retained(switch_out)
        ):
            switch_out = None
        wake, waker_quality = self.get_waker_quality(
            record, cancel, episode, switch_out
        )
        if _is_proxy(record):
            # The fiber runs on the thread it woke: no FiberRun follows.
            self.pending.pop(fiber, None)
            return
        self.pending[fiber] = (record, wake, switch_out, waker_quality)
        target = _get_processor(record, "target")
        if target is not None:
            self.lengths.enqueue(target)

    def take_run(self, record: Record) -> None:
        facts = self.facts
        actor = facts.actor
        run = facts.run_by_eid[record.eid]
        self.open_cancels.pop(run.fiber, None)
        self.wakes.pop(run.fiber, None)
        entry = self.pending.pop(run.fiber, None)
        target = None
        if entry is not None:
            enqueue, wake, switch_out, waker_quality = entry
            target = _get_processor(enqueue, "target")
            enqueue_actor = actor[enqueue.eid]
            if self.coverage.has_gap(
                "wait",
                enqueue.cycles,
                record.cycles,
                ((enqueue.buffer, "enqueue"), (record.buffer, "dequeue")),
            ):
                quality = "cut"
            elif (
                not self.is_retained(enqueue)
                or self.missing_buffers
                or _is_tie(enqueue, record)
                or self.coverage.has_any_ring_gap("wait", enqueue.cycles, record.cycles)
            ):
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
            run.queue_length = self.lengths.dequeue(processor)
        elif run.source == "unknown" and processor is not None:
            self.lengths.lengths[processor] = None

    def take_complete(self, record: Record) -> None:
        key = (record.get("future"), record.get("processor"))
        matched = self.open_ios.pop(key, None)
        if matched is None:
            self.facts.io_unmatched += 1
            return
        matched.complete = record
        if self.coverage.has_gap(
            "io",
            matched.enqueue.cycles,
            record.cycles,
            ((matched.enqueue.buffer, "io_enqueue"), (record.buffer, "io_complete")),
        ):
            matched.quality = "cut"
        elif (
            not self.is_io_retained(matched.enqueue)
            or self.missing_buffers
            or _is_tie(matched.enqueue, record)
            or self.coverage.has_any_ring_gap(
                "io", matched.enqueue.cycles, record.cycles
            )
        ):
            matched.quality = "ambiguous"
        else:
            matched.quality = "ok"


def _pair_across_rings(facts: Facts, dump: Dump) -> None:
    """Ready waits, IO operations and queue lengths, in (cycles, ring, slot) order."""
    coverage = facts.coverage
    pairing = _Pairing(facts, dump)
    last_cycles = dump.records[0].cycles if dump.records else 0
    has_gaps = coverage.has_gaps
    # Records with equal cycles in several rings are taken as one group; the others one by one.
    group: list[Record] = []
    for record in dump.records:
        if not record.event.role:
            continue
        cycles = record.cycles
        if group and group[0].cycles != cycles:
            _take_group(pairing, group)
            group = []
        if not group and has_gaps:
            if coverage.has_gap("wait", last_cycles, cycles) or coverage.has_gap(
                "steal", last_cycles, cycles
            ):
                pairing.lengths.forget()
            last_cycles = max(last_cycles, cycles)
        group.append(record)
    _take_group(pairing, group)
    for op in pairing.open_ios.values():
        if coverage.has_gap_until_end(
            "io", op.enqueue.cycles, ((op.enqueue.buffer, "io_enqueue"),)
        ):
            op.quality = "cut"
        elif (
            not pairing.is_io_retained(op.enqueue)
            or pairing.missing_buffers
            or coverage.has_any_ring_gap("io", op.enqueue.cycles, coverage.end)
        ):
            op.quality = "ambiguous"
        else:
            op.quality = "right_open"
    for enqueue, _, switch_out, _ in pairing.pending.values():
        if coverage.has_gap_until_end(
            "wait", enqueue.cycles, ((enqueue.buffer, "enqueue"),)
        ):
            quality = "cut"
        elif (
            not pairing.is_retained(enqueue)
            or pairing.missing_buffers
            or coverage.has_any_ring_gap("wait", enqueue.cycles, coverage.end)
        ):
            quality = "ambiguous"
        else:
            quality = "right_open"
        facts.open_enqueues.append(OpenEnqueue(enqueue, switch_out, quality))


def _take_group(pairing: _Pairing, group: list[Record]) -> None:
    if len(group) > 1 and any(record.buffer != group[0].buffer for record in group):
        group = _order_tie_group(group)
    for record in group:
        pairing.take(record)


def _is_proxy(enqueue: Record) -> bool:
    """True for a PROXY enqueue, which wakes the thread a fiber runs on instead of queueing the fiber."""
    kind = enqueue.get("kind")
    names = enqueue.event.args[enqueue.event.position["kind"]].enum_names
    return kind < len(names) and names[kind] == "PROXY"


class _CpuRuns:
    """The runs of one scheduler CPU in start order, the cycles its ring covers, and where its actor is
    unknown."""

    def __init__(
        self,
        first_cycles: int,
        last_cycles: int,
        unknown_actor: tuple[list[int], list[int]],
    ) -> None:
        self.starts: list[int] = []
        self.runs: list[Run] = []
        self.first_cycles = first_cycles
        self.last_cycles = last_cycles
        self.unknown_actor = unknown_actor


def _find_holder(cpu_runs: _CpuRuns, cycles: int) -> tuple[Run | None, str]:
    """The run executing on a CPU at cycles, from another ring's point of view, and the holder quality."""
    if cycles < cpu_runs.first_cycles or cycles > cpu_runs.last_cycles:
        return None, "unknown"
    if _is_inside(cpu_runs.unknown_actor, cycles):
        return None, "unknown"
    if cycles in cpu_runs.unknown_actor[1]:
        # The TSC where the ring's actor became known again: the order against the enqueue is not proven.
        return None, "ambiguous"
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
    tie, overlapping runs, or a time the target ring, its actor or the run coverage does not show without
    holder."""
    by_cpu: dict[int, _CpuRuns] = {}
    ring_of_cpu: dict[int, int] = {}
    for epoch in dump.epochs:
        if epoch.kind == "scheduler" and epoch.processor is not None:
            ring_of_cpu[epoch.processor] = epoch.ring
    for cpu, ring in ring_of_cpu.items():
        records = dump.rings[ring]
        if records:
            # Slot order is not TSC order: the ring covers up to its newest TSC, and a wrapped ring from
            # its first TSC plus its largest backward step, as for the lost-history bound.
            lost = dump.buffers[ring].has_lost_history()
            by_cpu[cpu] = _CpuRuns(
                records[0].cycles + _get_backward_step(records) if lost else 0,
                max(record.cycles for record in records),
                facts.unknown_actor.get(ring, ([], [])),
            )
    for run in facts.runs:
        processor = run.epoch.processor
        if run.epoch.kind == "scheduler" and processor in by_cpu:
            by_cpu[processor].starts.append(run.record.cycles)
            by_cpu[processor].runs.append(run)
    coverage = facts.coverage
    for wait in facts.ready_waits:
        target = wait.target
        if target is None:
            # A shared-queue enqueue: no CPU the fiber waited behind.
            wait.holder_quality = "none"
            continue
        enqueue = wait.enqueue
        if ring_of_cpu.get(target) == enqueue.buffer:
            wait.holder = wait.actor
            if enqueue.eid in facts.actor_unknown:
                wait.holder_quality = "unknown"
        elif target not in by_cpu or coverage.has_gap(
            "run", enqueue.cycles, enqueue.cycles, ((ring_of_cpu[target], "run"),)
        ):
            wait.holder_quality = "unknown"
        else:
            wait.holder, wait.holder_quality = _find_holder(
                by_cpu[target], enqueue.cycles
            )


def _get_complete_from(dump: Dump) -> int:
    """The TSC up to which a wrapped ring may have lost records. The surviving suffix does not tell which
    events the overwritten prefix held, so every wrapped ring counts for every kind of pair. Its first
    retained record may carry an earlier TSC than the overwritten ones (a probe reuses an earlier TSC read),
    so its bound is that record's TSC plus the largest backward TSC step of that ring; the end of the dump for
    a wrapped ring with no record left."""
    complete_from = 0
    for buffer, records in zip(dump.buffers, dump.rings):
        if buffer.valid_from == 0:
            continue
        if not records:
            complete_from = max(complete_from, dump.end_cycles)
            continue
        complete_from = max(
            complete_from, records[0].cycles + _get_backward_step(records)
        )
    return complete_from


def _get_backward_step(records: list[Record]) -> int:
    """The largest step back in TSC between a record and the newest before it in a ring."""
    backward = 0
    newest = 0
    for record in records:
        if record.cycles < newest:
            backward = max(backward, newest - record.cycles)
        else:
            newest = record.cycles
    return backward


def _mark_migrations(runs: list[Run]) -> None:
    last_cpu: dict[int, int | None] = {}
    for run in runs:
        if run.epoch.kind != "scheduler":
            continue
        if run.fiber in last_cpu and last_cpu[run.fiber] != run.epoch.processor:
            run.migrated = True
        last_cpu[run.fiber] = run.epoch.processor


def _mark_unproven(facts: Facts) -> None:
    """In a dump whose coverage is not known, a fact the records support is unproven, not ok."""
    items: list[Run | ReadyWait | DispatchPass | Park | IoOp] = []
    items += facts.runs
    items += facts.ready_waits
    items += facts.passes
    items += facts.parks
    items += facts.io_ops
    for item in items:
        if item.quality == "ok":
            item.quality = "unproven"
    for wait in facts.ready_waits:
        if wait.waker_quality == "ok":
            wait.waker_quality = "unproven"
        if wait.holder_quality == "ok":
            wait.holder_quality = "unproven"
    for open_enqueue in facts.open_enqueues:
        if open_enqueue.quality == "right_open":
            open_enqueue.quality = "unproven"


def build_facts(dump: Dump) -> Facts:
    """Reconstruct the facts of dump."""
    facts = Facts(
        Coverage(dump),
        [None] * len(dump.records),
        _get_complete_from(dump),
        _get_complete_from(dump),
    )
    for buffer, records in zip(dump.buffers, dump.rings):
        _walk_ring(facts, dump, buffer.index, buffer.has_lost_history(), records)
    facts.runs.sort(key=lambda run: run.record.eid)
    facts.passes.sort(key=lambda item: item.record.eid)
    facts.parks.sort(key=lambda park: park.record.eid)
    _mark_migrations(facts.runs)
    _pair_across_rings(facts, dump)
    _find_holders(facts, dump)
    if not facts.coverage.known:
        _mark_unproven(facts)
    return facts


def is_supported(quality: str) -> bool:
    """True for a fact the records support: ok, or unproven in a dump whose coverage is not known."""
    return quality in ("ok", "unproven")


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

    def get_untimed(self) -> "Selection":
        """The same filters without --begin and --end, for facts that are clipped to the window instead."""
        untimed = copy.copy(self)
        untimed.begin = 0.0
        untimed.end = 0.0
        return untimed

    def get_window_ns(self) -> tuple[int, int]:
        """The --begin / --end window in nanoseconds; the end is NEVER without --end."""
        begin = self.origin + int(self.begin * 1000)
        end = self.origin + int(self.end * 1000) if self.end else NEVER
        return begin, end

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
