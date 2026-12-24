"""Readout of a silk trace dump (Tracer::dump): decode, text timeline, statistics, Perfetto export."""

import os
import re
import struct
import subprocess
import sys
from dataclasses import dataclass, field
from operator import attrgetter
from typing import TYPE_CHECKING, BinaryIO

from ci.commands.process import log

if TYPE_CHECKING:
    from ci.commands.trace_facts import Facts, Run, Selection

HEADER = struct.Struct("<8sII Q QQQ QQQ Q")
BUFFER_HEADER = struct.Struct("<QQQQ iHBB")
SLOT = 32
CONTINUATION_ID = 0xFFFF
THREAD_KINDS = ["none", "scheduler", "worker", "external"]
# Schema argument type ids in order; a cpu argument is a processor number, INVALID_PROCESSOR meaning none.
ARG_TYPES = ["uint", "int", "bool", "enum", "pointer", "fiber", "text", "cpu"]
INVALID_PROCESSOR = 1 << 10
# Entries of the change history (mask and switch lines) of a binary that wrote no snapshot line: a dump
# of it with this many may have lost older changes. A newer dump says so with a history-truncated line.
MASK_HISTORY_SIZE = 64
# The 16-bit unsigned arguments of silk's own events that are processor numbers in a dump without the cpu
# type; widths are not.
LEGACY_PROCESSOR_ARGS: dict[tuple[str, str], tuple[str, ...]] = {
    ("Trace", "ThreadAttach"): ("processor",),
    ("Scheduler", "FiberEnqueue"): ("home", "target"),
    ("Scheduler", "FiberRun"): ("queue",),
    ("Scheduler", "FiberSteal"): ("victim",),
    ("Scheduler", "IoEnqueue"): ("processor",),
    ("Scheduler", "IoSubmit"): ("processor",),
    ("Scheduler", "IoComplete"): ("processor",),
    ("Scheduler", "IoCancel"): ("processor",),
    ("Scheduler", "SleepExpire"): ("processor",),
    ("Scheduler", "Doorbell"): ("target",),
    ("Scheduler", "StealVisit"): ("victim",),
    ("Scheduler", "Sweep"): ("neighbor",),
    ("Scheduler", "Grow"): ("producer",),
    ("Scheduler", "GrowRefused"): ("producer",),
    ("Scheduler", "Shrink"): ("processor",),
}
# The id page of each of silk's own providers; an event of another page never gets a built-in role.
SILK_PAGES = {"Scheduler": 0x0, "Trace": 0xF}

# The arguments the readers use and their types, by provider and event. An event gets its role, the name
# the readers dispatch on, only when it comes from that provider and has these arguments with these types.
ROLE_ARGS: dict[tuple[str, str], dict[str, tuple[str, ...]]] = {
    ("Trace", "ThreadAttach"): {
        "threadId": ("int",),
        "processor": ("cpu", "uint"),
        "kind": ("enum",),
    },
    ("Scheduler", "FiberCreate"): {"fiber": ("fiber",)},
    ("Scheduler", "FiberName"): {"fiber": ("fiber",)},
    ("Scheduler", "FiberEnqueue"): {
        "fiber": ("fiber",),
        "target": ("cpu",),
        "kind": ("enum",),
    },
    ("Scheduler", "FiberWakeWhileSuspending"): {"fiber": ("fiber",)},
    ("Scheduler", "FiberRun"): {"fiber": ("fiber",)},
    ("Scheduler", "FiberSwitchOut"): {"fiber": ("fiber",), "callback": ("pointer",)},
    ("Scheduler", "FiberSuspendCancel"): {"fiber": ("fiber",)},
    ("Scheduler", "FiberSteal"): {"fiber": ("fiber",), "victim": ("cpu",)},
    ("Scheduler", "FiberStop"): {"fiber": ("fiber",), "result": ("int",)},
    ("Scheduler", "IoEnqueue"): {
        "future": ("pointer",),
        "processor": ("cpu",),
        "opcode": ("uint",),
        "fd": ("int",),
    },
    ("Scheduler", "IoComplete"): {
        "future": ("pointer",),
        "processor": ("cpu",),
        "result": ("int",),
    },
    ("Scheduler", "Park"): {"waitNs": ("uint",), "kind": ("enum",)},
    ("Scheduler", "Unpark"): {"outcome": ("enum",)},
    ("Scheduler", "DispatchPass"): {"dispatched": ("uint",)},
    ("Scheduler", "WindowVerdict"): {
        "width": ("uint",),
        "action": ("enum",),
        "target": ("cpu", "uint"),
    },
    ("Scheduler", "Grow"): {"from": ("uint",), "producer": ("cpu",), "door": ("enum",)},
    ("Scheduler", "Shrink"): {
        "from": ("uint",),
        "to": ("uint",),
        "processor": ("cpu",),
    },
}


@dataclass
class Arg:
    """One argument of an event: where it sits in the record and how to print it."""

    name: str
    type: str
    lane: int
    shift: int
    bits: int
    enum_names: list[str]


@dataclass
class Event:
    """Schema of one event id; role is the event name for the events of ROLE_ARGS, else empty."""

    id: int
    name: str
    provider: str
    group: str
    slots: int
    args: list[Arg]
    position: dict[str, int] = field(default_factory=dict)
    role: str = ""


@dataclass(slots=True, eq=False)
class Record:
    """One decoded record. buffer is the index of its ring, slot its write index there, eid its position in
    the (cycles, ring, slot) order of the dump, epoch the RingEpoch of the thread that wrote it.
    """

    ns: int
    cycles: int
    cpu: int
    buffer: int
    slot: int
    event: Event
    values: list[int]
    eid: int = 0
    epoch: int = 0

    def get(self, name: str) -> int:
        return self.values[self.event.position[name]]


@dataclass
class Buffer:
    """One ring of the dump: its header, the first valid slot, and the records the decoder dropped."""

    index: int
    kind: str
    thread_id: int
    processor: int
    capacity: int
    slots: int
    first_slot: int
    valid_from: int
    owner_start: int
    dropped_continuation: int = 0
    dropped_before_capture: int = 0

    def has_lost_history(self) -> bool:
        """True when older records of the ring are missing: overwritten, cut as torn, or before the capture."""
        return self.valid_from > 0 or self.dropped_before_capture > 0


@dataclass
class RingEpoch:
    """The slots of a ring that one thread owned: from its ThreadAttach record, or from the first valid slot.
    quality is ok when the owner is known, unknown for records of a previous owner whose attach is lost.
    """

    epoch_id: int
    ring: int
    first_slot: int
    kind: str
    thread_id: int | None
    processor: int | None
    quality: str
    attach_eid: int | None = None

    def get_label(self) -> str:
        if self.quality != "ok":
            return f"ring{self.ring}?"
        if self.kind == "scheduler":
            return f"cpu{self.processor}"
        return f"{self.kind}{self.thread_id or ''}"


@dataclass
class Dump:
    """A decoded trace dump. records are in (cycles, ring, slot) order, rings[i] holds ring i in slot order."""

    events: dict[int, Event]
    buffers: list[Buffer]
    records: list[Record] = field(default_factory=list)
    rings: list[list[Record]] = field(default_factory=list)
    epochs: list[RingEpoch] = field(default_factory=list)
    frequency: int = 0
    anchor_address: int = 0
    anchor_cycles: int = 0
    anchor_ns: int = 0
    end_cycles: int = 0
    dump_anchor_cycles: int = 0
    dump_anchor_ns: int = 0
    groups: dict[int, tuple[str, str]] = field(default_factory=dict)
    mask_history: list[tuple[int, int]] = field(default_factory=list)
    event_switches: list[tuple[int, int, bool]] = field(default_factory=list)
    # The TSC by which every thread saw each mask_history and event_switches entry; 0 when not proven.
    mask_published: list[int] = field(default_factory=list)
    switch_published: list[int] = field(default_factory=list)
    disabled_events: set[int] = field(default_factory=set)
    disabled_overflow: bool = False
    anchor_realtime_ns: int = 0
    history_entries: int = 0
    history_truncated: bool = False
    missing_buffers: int = 0
    snapshot_cycles: int = 0
    capture_cycles: int = 0
    unknown_events: dict[int, Event] = field(default_factory=dict)
    unknown_records: int = 0

    def to_ns(self, cycles: int) -> int:
        """CLOCK_MONOTONIC nanoseconds of a TSC value: interpolated between the initialize and dump anchors
        when the dump has both, else from the initialize anchor and the TSC frequency.
        """
        cycles_span = self.dump_anchor_cycles - self.anchor_cycles
        ns_span = self.dump_anchor_ns - self.anchor_ns
        if cycles_span > 0 and ns_span > 0:
            return (
                self.anchor_ns + (cycles - self.anchor_cycles) * ns_span // cycles_span
            )
        return (
            self.anchor_ns
            + (cycles - self.anchor_cycles) * 1_000_000_000 // self.frequency
        )

    def get_group_bit(self, provider: str, name: str) -> int | None:
        for bit, (group_provider, group_name) in self.groups.items():
            if group_provider == provider and group_name == name:
                return bit
        return None

    def is_history_truncated(self) -> bool:
        """True when the change history may have lost older entries: the dump says so, or, for a binary
        that wrote no snapshot line, it holds as many entries as such a binary keeps."""
        if self.snapshot_cycles:
            return self.history_truncated
        return self.history_entries >= MASK_HISTORY_SIZE

    def count_dropped_continuation(self) -> int:
        return sum(buffer.dropped_continuation for buffer in self.buffers)

    def count_dropped_before_capture(self) -> int:
        return sum(buffer.dropped_before_capture for buffer in self.buffers)


def _read_exactly(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("truncated trace dump")
    return data


def _parse_arg(words: list[str]) -> Arg:
    type_id, lane, shift, bits = (int(word) for word in words[2:6])
    if type_id < 0:
        raise ValueError(f"argument {words[1]} has a negative type")
    arg_type = ARG_TYPES[type_id] if type_id < len(ARG_TYPES) else f"type{type_id}"
    lane_bits = 32 if lane == 0 else 64
    if (
        not 0 <= lane <= 5
        or shift < 0
        or not 0 < bits <= 64
        or shift + bits > lane_bits
    ):
        raise ValueError(f"argument {words[1]} does not fit its lane")
    enum_names = words[6].split(",") if len(words) > 6 else []
    return Arg(words[1], arg_type, lane, shift, bits, enum_names)


def _parse_schema(lines: list[str], dump: Dump) -> dict[int, Event]:
    """Decode the schema lines into events; disabled, mask, switch, snapshot and capture lines go to dump."""
    events: dict[int, Event] = {}
    provider = ""
    event: Event | None = None
    for line in lines:
        words = line.split(" ")
        try:
            if words[0] == "provider":
                provider = words[1]
            elif words[0] == "group":
                dump.groups[int(words[1])] = (provider, words[2])
            elif words[0] == "event":
                group_bit = int(words[3])
                event = Event(
                    int(words[1]), words[2], provider, str(group_bit), int(words[4]), []
                )
                if event.slots not in (1, 2):
                    raise ValueError(f"{event.slots} slots")
                events[event.id] = event
            elif words[0] == "arg" and event is not None:
                event.args.append(_parse_arg(words))
            elif words[0] == "mask":
                dump.mask_history.append((int(words[1]), int(words[2])))
                dump.mask_published.append(int(words[3]) if len(words) > 3 else 0)
                dump.history_entries += 1
            elif words[0] == "switch":
                dump.event_switches.append(
                    (int(words[1]), int(words[2]), words[3] != "0")
                )
                dump.switch_published.append(int(words[4]) if len(words) > 4 else 0)
                dump.history_entries += 1
            elif words[0] == "disabled":
                dump.disabled_events.add(int(words[1]))
            elif words[0] == "disabled-overflow":
                dump.disabled_overflow = True
            elif words[0] == "history-truncated":
                dump.history_truncated = True
            elif words[0] == "missing-buffers":
                dump.missing_buffers = int(words[1])
            elif words[0] == "snapshot":
                dump.snapshot_cycles = int(words[1])
            elif words[0] == "capture":
                dump.capture_cycles = int(words[1])
        except (IndexError, ValueError) as error:
            raise ValueError(f"bad schema line {line!r}: {error}") from None

    has_cpu_type = any(
        arg.type == "cpu" for item in events.values() for arg in item.args
    )
    for event in events.values():
        group_bit = int(event.group)
        event.group = dump.groups.get(group_bit, ("", event.group))[1]
        event.position = {arg.name: index for index, arg in enumerate(event.args)}
        if SILK_PAGES.get(event.provider) != event.id >> 12:
            continue
        legacy = LEGACY_PROCESSOR_ARGS.get((event.provider, event.name), ())
        for arg in event.args:
            if (
                not has_cpu_type
                and arg.type == "uint"
                and arg.bits == 16
                and arg.name in legacy
            ):
                arg.type = "cpu"
        required = ROLE_ARGS.get((event.provider, event.name))
        if required is not None and all(
            name in event.position and event.args[event.position[name]].type in types
            for name, types in required.items()
        ):
            event.role = event.name
    return events


def _decode_value(lanes: tuple[int, ...], arg: Arg) -> int:
    value = lanes[arg.lane] >> arg.shift
    if arg.bits < 64:
        value &= (1 << arg.bits) - 1
    if arg.type == "int" and value >= 1 << (arg.bits - 1):
        value -= 1 << arg.bits
    return value


def _read_schema_lines(stream: BinaryIO, path: str) -> list[str]:
    lines: list[str] = []
    for raw in iter(stream.readline, b""):
        line = raw.decode("ascii").rstrip("\n")
        if line == "end":
            return lines
        lines.append(line)
    raise ValueError(f"{path}: the schema has no end line (truncated dump)")


def _get_unknown_event(dump: Dump, event_id: int) -> Event:
    """A one-slot event without arguments for an id missing from the schema; it keeps the id."""
    event = dump.unknown_events.get(event_id)
    if event is None:
        event = Event(event_id, f"unknown({event_id})", "", "", 1, [])
        dump.unknown_events[event_id] = event
    return event


def _decode_ring(
    dump: Dump, buffer: Buffer, unpacked: list[tuple[int, ...]]
) -> tuple[list[Record], list[Record]]:
    """The records of one ring from its valid slots, and the ThreadAttach records before the capture start,
    which still tell the owner. Drops a two-slot record whose second slot is not a continuation, and the
    records before the capture start."""
    records: list[Record] = []
    attaches: list[Record] = []
    events = dump.events
    capture = dump.capture_cycles
    slot = buffer.valid_from - buffer.first_slot
    while slot < buffer.slots:
        cycles, word1, word2, word3 = unpacked[slot]
        event_id = word1 & 0xFFFF
        if event_id == CONTINUATION_ID:
            slot += 1
            continue
        event = events.get(event_id)
        if event is None:
            dump.unknown_records += 1
            event = _get_unknown_event(dump, event_id)
        lanes: tuple[int, ...] = (word1 >> 32, word2, word3, 0, 0, 0)
        if event.slots == 2:
            if (
                slot + 1 >= buffer.slots
                or unpacked[slot + 1][1] & 0xFFFF != CONTINUATION_ID
            ):
                buffer.dropped_continuation += 1
                slot += 1
                continue
            next_word0, _, next_word2, next_word3 = unpacked[slot + 1]
            lanes = (word1 >> 32, word2, word3, next_word0, next_word2, next_word3)
        record = Record(
            dump.to_ns(cycles),
            cycles,
            (word1 >> 16) & 0xFFFF,
            buffer.index,
            buffer.first_slot + slot,
            event,
            [_decode_value(lanes, arg) for arg in event.args],
        )
        slot += event.slots
        if cycles >= capture:
            records.append(record)
            continue
        buffer.dropped_before_capture += 1
        if event.role == "ThreadAttach":
            attaches.append(record)
    return records, attaches


def _add_attach_epoch(dump: Dump, attach: Record, attach_eid: int | None) -> RingEpoch:
    kind_arg = attach.event.args[attach.event.position["kind"]]
    kind = attach.get("kind")
    processor = attach.get("processor")
    epoch = RingEpoch(
        len(dump.epochs),
        attach.buffer,
        attach.slot,
        (
            kind_arg.enum_names[kind].lower()
            if kind < len(kind_arg.enum_names)
            else "none"
        ),
        attach.get("threadId"),
        None if processor == INVALID_PROCESSOR else processor,
        "ok",
        attach_eid,
    )
    dump.epochs.append(epoch)
    return epoch


def _resolve_owners(dump: Dump, pre_capture_attaches: list[list[Record]]) -> None:
    """Split each ring into RingEpoch by its ThreadAttach records, those before the capture start included,
    and give each record its epoch. Records before the first attach belong to the header's owner only when
    it attached before the first valid slot."""
    for buffer, records, attaches in zip(
        dump.buffers, dump.rings, pre_capture_attaches
    ):
        epoch: RingEpoch | None = None
        next_attach = 0
        for record in records:
            while (
                next_attach < len(attaches) and attaches[next_attach].slot < record.slot
            ):
                epoch = _add_attach_epoch(dump, attaches[next_attach], None)
                next_attach += 1
            if record.event.role == "ThreadAttach":
                epoch = _add_attach_epoch(dump, record, record.eid)
            elif epoch is None:
                header_owner = (
                    buffer.owner_start <= buffer.valid_from and buffer.kind != "none"
                )
                epoch = RingEpoch(
                    len(dump.epochs),
                    buffer.index,
                    buffer.valid_from,
                    buffer.kind if header_owner else "none",
                    buffer.thread_id if header_owner else None,
                    (
                        buffer.processor
                        if header_owner and buffer.kind == "scheduler"
                        else None
                    ),
                    "ok" if header_owner else "unknown",
                )
                dump.epochs.append(epoch)
            record.epoch = epoch.epoch_id


def read_dump(path: str) -> Dump:
    """Decode a dump file: every ring in slot order, and all records in (cycles, ring, slot) order."""
    with open(path, "rb") as stream:
        file_size = os.fstat(stream.fileno()).st_size
        header = HEADER.unpack(_read_exactly(stream, HEADER.size))
        magic, version, buffer_count, frequency = header[0:4]
        if magic != b"SILKTRC\0" or version != 1:
            raise ValueError(f"{path}: not a silk trace dump (version 1)")
        if not frequency:
            raise ValueError(f"{path}: the dump has no TSC frequency")
        dump = Dump(
            {},
            [],
            frequency=frequency,
            anchor_cycles=header[4],
            anchor_ns=header[5],
            anchor_realtime_ns=header[6],
            dump_anchor_cycles=header[7],
            dump_anchor_ns=header[8],
            anchor_address=header[10],
        )
        dump.events = _parse_schema(_read_schema_lines(stream, path), dump)

        ring_bytes = BUFFER_HEADER.size + 8
        if buffer_count * ring_bytes > file_size - stream.tell():
            raise ValueError(f"{path}: {buffer_count} rings do not fit the file")
        pre_capture_attaches: list[list[Record]] = []
        for index in range(buffer_count):
            first, slots, capacity, owner_start, thread_id, processor, kind, _ = (
                BUFFER_HEADER.unpack(_read_exactly(stream, BUFFER_HEADER.size))
            )
            if (
                kind >= len(THREAD_KINDS)
                or not capacity
                or capacity & (capacity - 1)
                or slots > capacity
            ):
                raise ValueError(f"{path}: ring {index} has a bad header")
            if slots * SLOT + 8 > file_size - stream.tell():
                raise ValueError(f"{path}: ring {index} is truncated")
            unpacked = list(
                struct.iter_unpack("<QQQQ", _read_exactly(stream, slots * SLOT))
            )
            (valid_from,) = struct.unpack("<Q", _read_exactly(stream, 8))
            if valid_from < first:
                raise ValueError(
                    f"{path}: ring {index} is valid from {valid_from}, before its first slot {first}"
                )
            buffer = Buffer(
                index,
                THREAD_KINDS[kind],
                thread_id,
                processor,
                capacity,
                slots,
                first,
                min(valid_from, first + slots),
                owner_start,
            )
            dump.buffers.append(buffer)
            records, attaches = _decode_ring(dump, buffer, unpacked)
            dump.rings.append(records)
            pre_capture_attaches.append(attaches)

    # Stable sort: records with equal cycles keep ring order, then slot order.
    dump.records = [record for ring in dump.rings for record in ring]
    dump.records.sort(key=attrgetter("cycles"))
    for eid, record in enumerate(dump.records):
        record.eid = eid
    _resolve_owners(dump, pre_capture_attaches)
    last_cycles = dump.records[-1].cycles if dump.records else 0
    dump_cycles = header[7]
    dump.end_cycles = max(last_cycles, dump_cycles)
    return dump


def fiber_label(value: int) -> str:
    """The cpu:counter[/cCATEGORY] label of a FiberId."""
    counter = value & ((1 << 46) - 1)
    cpu = (value >> 46) & 0x3FF
    category = value >> 56
    return f"{cpu}:{counter}" + (f"/c{category}" if category else "")


# Fiber names of the loaded dump, filled by load_fiber_names: the last FiberName, else the entry function.
FIBER_NAMES: dict[int, str] = {}


def format_fiber(value: int) -> str:
    name = FIBER_NAMES.get(value)
    return fiber_label(value) + (f"({name})" if name else "")


def decode_text(value: int) -> str:
    """The characters of a TraceText argument."""
    return value.to_bytes(8, "little").rstrip(b"\0").decode("ascii", "replace")


def display_args(event: Event, values: list[int]) -> list[tuple[str, str]]:
    """Name and formatted value of each argument; text parts base0, base1, ... are joined into base."""
    result: list[tuple[str, str]] = []
    for arg, value in zip(event.args, values):
        if arg.type == "text":
            base = arg.name.rstrip("0123456789")
            if result and result[-1][0] == base and arg.name != base + "0":
                result[-1] = (base, result[-1][1] + decode_text(value))
            else:
                result.append((base, decode_text(value)))
            continue
        result.append((arg.name, format_value(arg, value)))
    return result


def load_fiber_names(dump: Dump) -> None:
    """Name the fibers of dump: the last FiberName of a fiber, else its entry function (needs load_symbols)."""
    FIBER_NAMES.clear()
    for record in dump.records:
        role = record.event.role
        if (
            role == "FiberCreate"
            and "entry" in record.event.position
            and record.get("fiber") not in FIBER_NAMES
        ):
            entry = POINTER_NAMES.get(record.get("entry"), "").split("(")[0]
            if entry:
                FIBER_NAMES[record.get("fiber")] = "::".join(entry.split("::")[-2:])
        elif role == "FiberName":
            name = dict(display_args(record.event, record.values)).get("name")
            if name is not None:
                FIBER_NAMES[record.get("fiber")] = name


def parse_fiber(text: str) -> int:
    match = re.fullmatch(r"(\d+):(\d+)(?:/c(\d+))?", text)
    if not match:
        raise ValueError(f"fiber id {text!r} is not cpu:counter[/cCATEGORY]")
    return int(match[2]) | int(match[1]) << 46 | int(match[3] or 0) << 56


def format_value(arg: Arg, value: int) -> str:
    if arg.type == "fiber":
        return format_fiber(value)
    if arg.type == "pointer":
        name = POINTER_NAMES.get(value)
        return name.split("(")[0] if name else hex(value)
    if arg.type == "enum":
        return arg.enum_names[value] if value < len(arg.enum_names) else str(value)
    if arg.type == "bool":
        return "true" if value else "false"
    if arg.type == "cpu" and value == INVALID_PROCESSOR:
        return "-"
    return str(value)


def format_record(record: Record, origin_ns: int, dump: Dump) -> str:
    thread = dump.epochs[record.epoch].get_label()
    args = " ".join(
        f"{name}={value}" for name, value in display_args(record.event, record.values)
    )
    return f"{(record.ns - origin_ns) / 1000:14.3f} us  {thread:<16} @{record.cpu:<3} {record.event.name:<18} {args}"


# A pass this deep adds more excess dispatches than the width controller's grow threshold of 16 per window.
DEEP_PASS = 18


@dataclass
class TraceParams:
    """Filters of the trace readout commands."""

    fiber: str = ""
    cpu: int = -1
    event: str = ""
    begin: float = 0.0
    end: float = 0.0
    output: str = ""
    binary: str = ""
    limit: int = 200
    show_sql: bool = False


ANCHOR_SYMBOL = "silk::Tracer::dump(int, silk::Error*)"


def load_symbols(dump: Dump, binary: str) -> None:
    """Name the pointer arguments that are function addresses of binary, the executable that wrote the dump."""
    if not binary:
        return
    result = subprocess.run(
        ["nm", "-C", "--defined-only", binary],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        log.error("could not read the symbols of %s: %s", binary, result.stderr.strip())
        sys.exit(1)
    symbols: dict[int, str] = {}
    # Matched while reading: another symbol at the same address (an alias, identical code folding) may
    # replace the anchor's name in symbols.
    anchor: int | None = None
    for line in result.stdout.splitlines():
        address, kind, name = (line.split(" ", 2) + ["", ""])[:3]
        if kind in ("T", "t", "W", "w") and address:
            symbols.setdefault(int(address, 16), name)
            if name == ANCHOR_SYMBOL:
                anchor = int(address, 16)
    if anchor is None or not dump.anchor_address:
        log.warning(
            "%s has no %s or the dump has no anchor; pointers stay raw",
            binary,
            ANCHOR_SYMBOL,
        )
        return
    slide = dump.anchor_address - anchor
    POINTER_NAMES.clear()
    POINTER_NAMES.update({address + slide: name for address, name in symbols.items()})


# Run-time function addresses of the dumping executable, filled by load_symbols.
POINTER_NAMES: dict[int, str] = {}


def check_output_path(dump_path: str, output: str) -> None:
    """Exit with an error when output names the input dump."""
    same = os.path.realpath(output) == os.path.realpath(dump_path)
    if not same and os.path.exists(output):
        same = os.path.samefile(output, dump_path)
    if same:
        log.error("the output %s is the input dump; choose another --output", output)
        sys.exit(1)


def _log_dropped(dump: Dump, path: str) -> None:
    dropped = dump.count_dropped_continuation()
    if dropped:
        log.warning(
            "%s: dropped %d two-slot records whose second slot is not a continuation",
            path,
            dropped,
        )
    if dump.unknown_records:
        log.warning(
            "%s: %d records have an event id missing from the schema",
            path,
            dump.unknown_records,
        )


def cmd_trace_show(path: str, params: TraceParams) -> None:
    """Print the records of a dump as a timeline."""
    from ci.commands.trace_facts import Selection

    dump = read_dump(path)
    _log_dropped(dump, path)
    load_symbols(dump, params.binary)
    load_fiber_names(dump)
    if not dump.records:
        log.warning("%s: no records", path)
        return
    origin = dump.records[0].ns
    selection = Selection(dump, params)
    out = sys.stdout
    for record in dump.records:
        if selection.keep_record(record):
            out.write(format_record(record, origin, dump) + "\n")


#
# Statistics.
#


def _percentiles(values: list[int]) -> str:
    if not values:
        return "-"
    values.sort()

    def at(fraction: float) -> int:
        return values[min(len(values) - 1, int(fraction * len(values)))]

    def fmt(ns: int) -> str:
        if ns >= 1_000_000:
            return f"{ns / 1_000_000:.2f}ms"
        if ns >= 1_000:
            return f"{ns / 1_000:.1f}us"
        return f"{ns}ns"

    return (
        f"n={len(values):<9,} p50={fmt(at(0.5)):>9} p90={fmt(at(0.9)):>9} "
        f"p99={fmt(at(0.99)):>9} max={fmt(values[-1]):>9}"
    )


def _histogram(counts: dict[int, int], label: str) -> list[str]:
    total = sum(counts.values())
    lines = []
    buckets: dict[str, int] = {}
    for value, count in sorted(counts.items()):
        if value <= 4:
            key = str(value)
        else:
            low = 1 << (value.bit_length() - 1)
            key = f"{max(low, 5)}-{2 * low - 1}"
        buckets[key] = buckets.get(key, 0) + count
    for key, count in buckets.items():
        lines.append(f"    {label}={key:<10} {count:>12,} {100 * count / total:6.2f}%")
    return lines


def compute_stats(dump: Dump, facts: "Facts", selection: "Selection") -> list[str]:
    """The standard analyses of a trace, as report lines; facts come from the whole dump, then the filters
    of selection apply to them and to the records."""
    records = [record for record in dump.records if selection.keep_record(record)]
    if not records:
        return ["no records"]
    lines: list[str] = []
    span_ns = max(1, records[-1].ns - records[0].ns)
    lines.append(
        f"span {span_ns / 1e6:.3f} ms, {len(records):,} records, {len(records) * 1e9 / span_ns:,.0f}/s"
    )
    dropped = dump.count_dropped_continuation()
    before_capture = dump.count_dropped_before_capture()
    if dropped or before_capture or dump.unknown_records:
        lines.append(
            f"dropped: {dropped:,} two-slot records with a bad second slot, {before_capture:,} records before "
            f"the capture start, {dump.unknown_records:,} records of unknown event ids"
        )
    coverage = facts.coverage
    if not coverage.known:
        lines.append(
            "coverage unknown: the dump has no change history, no snapshot, or more disabled events than it lists; "
            "the facts assume every group and event stayed on and count as unproven"
        )
    elif coverage.has_gaps:
        lines.append(
            "coverage: facts across a group-off period, an event switch change, or a time the history does "
            "not cover are cut and not counted"
        )
    if dump.missing_buffers:
        lines.append(
            f"warning: {dump.missing_buffers:,} threads found no free trace ring, so their events are not in the "
            "dump: any of them may have run, enqueued or issued IO for a fiber unseen, so every ready wait and IO "
            "pair is ambiguous and not counted; raise traceExternalBuffers or reserve more rings"
        )
    for bound, pairs in (
        (facts.complete_from, "ready waits"),
        (facts.io_complete_from, "IO operations"),
    ):
        if bound:
            lines.append(
                f"lost history: a ring may have lost records before {(dump.to_ns(bound) - records[0].ns) / 1e6:.3f} "
                f"ms; {pairs} that start before are ambiguous and not counted"
            )

    counts: dict[str, int] = {}
    verdicts: dict[str, int] = {}
    width_events: list[str] = []
    for record in records:
        name = record.event.name
        counts[name] = counts.get(name, 0) + 1
        role = record.event.role
        if role == "WindowVerdict":
            action_arg = record.event.args[record.event.position["action"]]
            action = format_value(action_arg, record.get("action"))
            verdicts[action] = verdicts.get(action, 0) + 1
        elif role in ("Grow", "Shrink"):
            args = " ".join(
                f"{arg.name}={format_value(arg, value)}"
                for arg, value in zip(record.event.args, record.values)
            )
            width_events.append(
                f"    {(record.ns - records[0].ns) / 1e6:10.3f} ms {name:<7} {args}"
            )
    lines.append("events:")
    for name, count in sorted(counts.items(), key=lambda item: -item[1]):
        lines.append(f"    {name:<20} {count:>12,} {count * 1e9 / span_ns:>14,.0f}/s")

    runs = [run for run in facts.runs if selection.keep_run(run)]
    waits = [wait for wait in facts.ready_waits if selection.keep_wait(wait)]
    passes = [item for item in facts.passes if selection.keep_pass(item)]
    io_ops = [op for op in facts.io_ops if selection.keep_io(op)]
    from ci.commands.trace_facts import is_supported

    ok_waits = [wait for wait in waits if is_supported(wait.quality)]
    ready = [wait.run.record.ns - wait.enqueue.ns for wait in ok_waits]
    suspended = [
        wait.enqueue.ns - wait.switch_out.ns
        for wait in ok_waits
        if wait.switch_out is not None
    ]
    slice_ns = [run.end.ns - run.record.ns for run in runs if run.end is not None]
    io_latency = [
        op.complete.ns - op.enqueue.ns
        for op in io_ops
        if is_supported(op.quality) and op.complete is not None
    ]
    lines.append("latency:")
    lines.append(f"    ready-to-run   {_percentiles(ready)}")
    lines.append(f"    run slice      {_percentiles(slice_ns)}")
    lines.append(f"    suspended      {_percentiles(suspended)}")
    lines.append(f"    io             {_percentiles(io_latency)}")
    if io_ops or facts.io_unmatched:
        io_qualities: dict[str, int] = {}
        for op in io_ops:
            io_qualities[op.quality] = io_qualities.get(op.quality, 0) + 1
        lines.append(
            "io operations: "
            + ", ".join(
                f"{quality}={count:,}"
                for quality, count in sorted(io_qualities.items())
            )
            + f"; {facts.io_unmatched:,} completions without an open operation (whole dump)"
        )
    steals = sum(run.source == "steal" for run in runs)
    migrations = sum(run.migrated for run in runs)
    lines.append(
        f"fibers: {len({run.fiber for run in runs}):,} ran, {migrations:,} runs on another CPU than the "
        f"fiber's previous run, {steals:,} steals"
    )

    depths: dict[int, int] = {}
    for item in passes:
        depths[item.dispatched] = depths.get(item.dispatched, 0) + 1
    if depths:
        lines.append("dispatch pass depth (fibers run by one handleReadyQueue pass):")
        lines += _histogram(depths, "depth")
    lengths: dict[int, int] = {}
    unknown_lengths = 0
    for run in runs:
        if run.source not in ("local", "steal"):
            continue
        if run.queue_length is None:
            unknown_lengths += 1
        else:
            lengths[run.queue_length] = lengths.get(run.queue_length, 0) + 1
    if lengths or unknown_lengths:
        lines.append(
            "ready queue length at dequeue, an estimate from the enqueues and dequeues seen (the dequeued "
            "fiber included; unknown in a dump where a ring lost records, after a FIBER gap, and after a "
            "dequeue from a queue counted empty):"
        )
        lines += _histogram(lengths, "length") if lengths else []
        lines.append(f"    length=unknown    {unknown_lengths:>12,}")

    qualities: dict[str, int] = {}
    for item in passes:
        qualities[item.quality] = qualities.get(item.quality, 0) + 1
    supported = qualities.get("ok", 0) + qualities.get("unproven", 0)
    checked = supported + qualities.get("mismatch", 0)
    not_checked = (
        f"{qualities.get('left_open', 0):,} first passes of rings with lost history and "
        f"{qualities.get('cut', 0):,} passes cut by a group mask change not checked"
    )
    if checked:
        lines.append(
            f"runs matched to passes: {supported:,} of {checked:,} passes ({not_checked})"
        )
    elif passes:
        lines.append(
            f"runs matched to passes: no complete pass to check ({not_checked})"
        )

    deep_passes: dict[int | None, list[tuple[int, int]]] = {}
    for item in passes:
        if item.dispatched > DEEP_PASS and is_supported(item.quality):
            deep_passes.setdefault(item.epoch.processor, []).append(
                (item.dispatched, len({member.fiber for member in item.members}))
            )
    if deep_passes:
        all_deep = [count for items in deep_passes.values() for _, count in items]
        lines.append(
            f"complete dispatch passes deeper than {DEEP_PASS} (each adds dispatched - 2 to the window backlog "
            f"vote): {len(all_deep):,}, {sum(count == 2 for count in all_deep):,} of them ran exactly two fibers"
        )
        for cpu, items in sorted(deep_passes.items(), key=lambda item: -len(item[1])):
            pass_depths = [depth for depth, _ in items]
            fibers = [count for _, count in items]
            lines.append(
                f"    cpu{cpu!s:<4} passes={len(items):<7,} depth avg={sum(pass_depths) / len(pass_depths):6.1f} "
                f"max={max(pass_depths):<4} distinct fibers per pass avg={sum(fibers) / len(fibers):5.1f} "
                f"max={max(fibers)}"
            )
    if verdicts:
        lines.append(
            "window verdicts: "
            + ", ".join(
                f"{action}={count:,}" for action, count in sorted(verdicts.items())
            )
        )
    if width_events:
        lines.append(f"width changes ({len(width_events)}):")
        lines += width_events[:200]
        if len(width_events) > 200:
            lines.append(f"    ... {len(width_events) - 200} more")
    return lines


def cmd_trace_stats(path: str, params: TraceParams) -> None:
    """Print the standard analyses of a dump."""
    from ci.commands.trace_facts import Selection, build_facts

    dump = read_dump(path)
    _log_dropped(dump, path)
    load_symbols(dump, params.binary)
    load_fiber_names(dump)
    for buffer in dump.buffers:
        if buffer.valid_from > 0:
            log.info(
                "ring %d (%s %d) lost its slots before %d: only its last %d slots remain",
                buffer.index,
                buffer.kind,
                buffer.processor if buffer.kind == "scheduler" else buffer.thread_id,
                buffer.valid_from,
                buffer.first_slot + buffer.slots - buffer.valid_from,
            )
    facts = build_facts(dump)
    for line in compute_stats(dump, facts, Selection(dump, params)):
        print(line)


#
# Perfetto.
#


def _varint(value: int) -> bytes:
    out = bytearray()
    value &= (1 << 64) - 1
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field_varint(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _field_bytes(number: int, data: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def _field_fixed64(number: int, value: int) -> bytes:
    return _varint(number << 3 | 1) + struct.pack("<Q", value & ((1 << 64) - 1))


def _field_string(number: int, text: str) -> bytes:
    return _field_bytes(number, text.encode())


SLICE_BEGIN, SLICE_END, INSTANT, COUNTER = 1, 2, 3, 4


SEQUENCE_ID = 1
# BuiltinClock MONOTONIC: the readout converts cycles to CLOCK_MONOTONIC nanoseconds.
CLOCK_MONOTONIC = 3
CLOCK_REALTIME = 1


class PerfettoWriter:
    """Writes TrackEvent packets of a Perfetto trace, hand-encoded; timestamps are CLOCK_MONOTONIC."""

    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.first = True

    def packet(self, body: bytes) -> None:
        body += _field_varint(10, SEQUENCE_ID) + _field_varint(58, CLOCK_MONOTONIC)
        if self.first:
            body += _field_varint(13, 1)
            self.first = False
        self.stream.write(_field_bytes(1, body))

    def clock_snapshot(self, ns: int, realtime_ns: int | None) -> None:
        """Declare CLOCK_MONOTONIC the trace clock, so the timestamps need no conversion to BOOTTIME, and map
        it to CLOCK_REALTIME when the dump has a realtime anchor."""
        clock = _field_varint(1, CLOCK_MONOTONIC) + _field_varint(2, ns)
        snapshot = _field_bytes(1, clock)
        if realtime_ns is not None:
            realtime = _field_varint(1, CLOCK_REALTIME) + _field_varint(2, realtime_ns)
            snapshot += _field_bytes(1, realtime)
        snapshot += _field_varint(2, CLOCK_MONOTONIC)
        self.packet(_field_varint(8, ns) + _field_bytes(6, snapshot))

    def track(
        self, uuid: int, name: str, parent: int = 0, counter: bool = False
    ) -> None:
        descriptor = _field_varint(1, uuid) + _field_string(2, name)
        if parent:
            descriptor += _field_varint(5, parent)
        if counter:
            descriptor += _field_bytes(8, b"")
        self.packet(_field_bytes(60, descriptor))

    def event(
        self,
        ns: int,
        track: int,
        kind: int,
        name: str = "",
        annotations: list[tuple[str, str]] | None = None,
        flows: list[int] | None = None,
        terminating_flows: list[int] | None = None,
        counter: int | None = None,
    ) -> None:
        body = _field_varint(9, kind) + _field_varint(11, track)
        if name:
            body += _field_string(23, name)
        for key, value in annotations or []:
            body += _field_bytes(4, _field_string(10, key) + _field_string(6, value))
        for flow in flows or []:
            body += _field_fixed64(47, flow)
        for flow in terminating_flows or []:
            body += _field_fixed64(48, flow)
        if counter is not None:
            body += _field_varint(30, counter)
        self.packet(_field_varint(8, ns) + _field_bytes(11, body))


def _annotations(record: Record) -> list[tuple[str, str]]:
    return display_args(record.event, record.values)


# The order of a clipped slice end: after every instant at the same timestamp.
NEVER_ORDER = 1 << 64
# A track event: timestamp, order at the timestamp, sequence, track, type, name, arguments, terminating flows.
_TrackEvent = tuple[
    int, int, int, int, int, str, list[tuple[str, str]] | None, list[int]
]


@dataclass
class _Slice:
    """One slice of a track from start_ns to end_ns: its name and arguments, the arguments of its end
    record, the flow its start terminates, and the order of its start and end against the instants of a
    thread track at the same timestamp (twice the slot of the record, odd after it)."""

    start_ns: int
    end_ns: int
    name: str
    annotations: list[tuple[str, str]]
    end_annotations: list[tuple[str, str]] | None = None
    flow: int | None = None
    start_order: int = 0
    end_order: int = 0


def _get_fiber_states(
    dump: Dump, facts: "Facts", selection: "Selection"
) -> dict[int, list[_Slice]]:
    """The state slices of the fibers, not clipped to the time window: running for each run the untimed
    selection keeps; after its switch-out, suspended up to a proven enqueue, or not running when the next
    state is not proven; ready for each ready wait the untimed selection keeps, and for an enqueue no run
    followed, up to the end of the coverage. A state ends at the first time its coverage is not proven; an
    ambiguous wait draws no state, and a PROXY enqueue is only an instant."""
    from ci.commands.trace_facts import is_supported

    coverage = facts.coverage
    untimed = selection.get_untimed()

    def get_end_ns(requirement: str, start: Record, end_cycles: int, leg: str) -> int:
        """The end of a state from start: end_cycles, or the first gap of requirement, or of leg on the
        ring of start."""
        end_cycles = max(end_cycles, start.cycles)
        gap = coverage.get_gap_start(
            requirement, start.cycles, end_cycles, ((start.buffer, leg),)
        )
        return dump.to_ns(gap if gap is not None else end_cycles)

    states: dict[int, list[_Slice]] = {}
    runs_of_fiber: dict[int, list["Run"]] = {}
    for run in facts.runs:
        runs_of_fiber.setdefault(run.fiber, []).append(run)
    enqueue_after: dict[int, Record] = {
        wait.switch_out.eid: wait.enqueue
        for wait in facts.ready_waits
        if wait.switch_out is not None
        and (is_supported(wait.quality) or wait.quality == "cut")
    }
    for open_enqueue in facts.open_enqueues:
        if open_enqueue.switch_out is not None and open_enqueue.quality != "ambiguous":
            enqueue_after[open_enqueue.switch_out.eid] = open_enqueue.enqueue
    for fiber, runs in runs_of_fiber.items():
        for index, run in enumerate(runs):
            if not untimed.keep_run(run):
                continue
            label = dump.epochs[run.epoch.epoch_id].get_label()
            end = run.end if run.end is not None else run.last
            states.setdefault(fiber, []).append(
                _Slice(
                    run.record.ns,
                    end.ns,
                    f"running {label}",
                    [("quality", run.quality)],
                )
            )
            if run.end is None or run.end.event.role != "FiberSwitchOut":
                continue
            enqueue = enqueue_after.get(run.end.eid)
            if enqueue is not None:
                states[fiber].append(
                    _Slice(run.end.ns, enqueue.ns, "suspended", _annotations(run.end))
                )
                continue
            following = (
                runs[index + 1].record.cycles if index + 1 < len(runs) else coverage.end
            )
            states[fiber].append(
                _Slice(
                    run.end.ns,
                    get_end_ns("run", run.end, following, "run"),
                    "not running",
                    _annotations(run.end),
                )
            )
    for wait in facts.ready_waits:
        if wait.quality == "ambiguous" or not untimed.keep_wait(wait):
            continue
        end_ns = wait.run.record.ns
        if wait.quality == "cut":
            end_ns = get_end_ns("wait", wait.enqueue, wait.run.record.cycles, "enqueue")
        states.setdefault(wait.run.fiber, []).append(
            _Slice(wait.enqueue.ns, end_ns, "ready", _annotations(wait.enqueue))
        )
    for open_enqueue in facts.open_enqueues:
        enqueue = open_enqueue.enqueue
        if open_enqueue.quality == "ambiguous" or not untimed.keep_record(enqueue):
            continue
        states.setdefault(enqueue.get("fiber"), []).append(
            _Slice(
                enqueue.ns,
                get_end_ns("wait", enqueue, coverage.end, "enqueue"),
                "ready",
                _annotations(enqueue) + [("quality", open_enqueue.quality)],
            )
        )
    return states


class _PerfettoExport:
    """Writes the kept records of a dump as instants on the track of the thread that owned their ring slot,
    with flows from enqueue to run and from IO enqueue to completion; the runs and parks of the selection as
    slices on those tracks, and the fiber states on a track per fiber. Slices come from the facts of the whole
    dump and are clipped to the --begin / --end window."""

    def __init__(
        self, dump: Dump, facts: "Facts", selection: "Selection", writer: PerfettoWriter
    ) -> None:
        self.dump = dump
        self.facts = facts
        self.writer = writer
        self.selection = selection
        self.window = selection.get_window_ns()
        self.fiber_tracks: dict[int, int] = {}
        self.kept: list[bool] = [
            selection.keep_record(record) for record in dump.records
        ]
        untimed = selection.get_untimed()
        begin_ns, end_ns = self.window
        self.runs = [run for run in facts.runs if untimed.keep_run(run)]
        self.parks = [park for park in facts.parks if untimed.keep_park(park)]
        self.slice_records: set[int] = set()
        for begin, end in [(run.record, run.end) for run in self.runs] + [
            (park.record, park.end) for park in self.parks
        ]:
            self.slice_records.add(begin.eid)
            if end is not None:
                self.slice_records.add(end.eid)
        # Flows: an ok ready wait whose enqueue is kept and whose run starts in the window; an ok IO whose
        # two records are kept.
        self.run_flow: dict[int, int] = {}
        self.enqueue_flow: dict[int, int] = {}
        drawn = {run.record.eid for run in self.runs}
        for wait in facts.ready_waits:
            run_record = wait.run.record
            if (
                wait.quality == "ok"
                and self.kept[wait.enqueue.eid]
                and run_record.eid in drawn
                and begin_ns <= run_record.ns <= end_ns
            ):
                self.enqueue_flow[wait.enqueue.eid] = wait.enqueue.eid * 2 + 1
                self.run_flow[run_record.eid] = wait.enqueue.eid * 2 + 1
        self.io_flow: dict[int, int] = {}
        for op in facts.io_ops:
            if (
                op.quality == "ok"
                and op.complete is not None
                and self.kept[op.enqueue.eid]
                and self.kept[op.complete.eid]
            ):
                self.io_flow[op.enqueue.eid] = op.enqueue.eid * 2 + 2
                self.io_flow[op.complete.eid] = op.enqueue.eid * 2 + 2

    def get_fiber_track(self, fiber: int) -> int:
        if fiber not in self.fiber_tracks:
            uuid = 1 << 40 | len(self.fiber_tracks)
            self.writer.track(uuid, f"fiber {format_fiber(fiber)}", FIBERS_TRACK)
            self.fiber_tracks[fiber] = uuid
        return self.fiber_tracks[fiber]

    def get_thread_slices(self) -> dict[int, list[_Slice]]:
        """The run and park slices of each thread track."""
        slices: dict[int, list[_Slice]] = {}
        facts: list[tuple[Record, Record | None, Record, _Slice]] = []
        for run in self.runs:
            facts.append(
                (
                    run.record,
                    run.end,
                    run.last,
                    _Slice(
                        0,
                        0,
                        f"fiber {format_fiber(run.fiber)}",
                        _annotations(run.record) + [("quality", run.quality)],
                        _annotations(run.end) if run.end is not None else None,
                        self.run_flow.get(run.record.eid),
                    ),
                )
            )
        for park in self.parks:
            facts.append(
                (
                    park.record,
                    park.end,
                    park.last,
                    _Slice(
                        0,
                        0,
                        "park",
                        _annotations(park.record) + [("quality", park.quality)],
                        _annotations(park.end) if park.end is not None else None,
                    ),
                )
            )
        for begin, end, last, item in facts:
            item.start_ns = begin.ns
            item.start_order = begin.slot * 2
            if end is not None:
                item.end_ns = end.ns
                item.end_order = end.slot * 2
            else:
                item.end_ns = last.ns
                item.end_order = last.slot * 2 + 1
            slices.setdefault(THREAD_TRACKS + begin.epoch, []).append(item)
        return slices

    def get_slice_events(self, track: int, slices: list[_Slice]) -> list[_TrackEvent]:
        """The begin and end events of the slices of one track, clipped to the window and to the end of the
        previous slice; a clipped start loses its flow and a clipped end its end arguments.
        """
        begin_ns, end_ns = self.window
        events: list[_TrackEvent] = []
        last_end = begin_ns
        last_order = -1
        for item in sorted(slices, key=lambda item: (item.start_ns, item.start_order)):
            start, start_order = item.start_ns, item.start_order
            if (start, start_order) < (last_end, last_order):
                start, start_order = last_end, last_order
            end, end_order = item.end_ns, item.end_order
            if end > end_ns:
                end, end_order = end_ns, NEVER_ORDER
            if (end, end_order) < (start, start_order):
                continue
            flows = [item.flow] if item.flow and start == item.start_ns else []
            events.append(
                (
                    start,
                    start_order,
                    len(events),
                    track,
                    SLICE_BEGIN,
                    item.name,
                    item.annotations,
                    flows,
                )
            )
            end_annotations = item.end_annotations if end == item.end_ns else None
            events.append(
                (end, end_order, len(events), track, SLICE_END, "", end_annotations, [])
            )
            last_end, last_order = end, end_order
        return events

    def write_event(self, event: _TrackEvent) -> None:
        ns, _, _, track, kind, name, annotations, flows = event
        self.writer.event(ns, track, kind, name, annotations, terminating_flows=flows)

    def write(self) -> int:
        writer = self.writer
        if self.dump.records:
            first_ns = self.dump.records[0].ns
            realtime_ns = None
            if self.dump.anchor_realtime_ns:
                realtime_ns = (
                    first_ns - self.dump.anchor_ns + self.dump.anchor_realtime_ns
                )
            writer.clock_snapshot(first_ns, realtime_ns)
        writer.track(ROOT_TRACK, "silk")
        writer.track(FIBERS_TRACK, "fibers", ROOT_TRACK)
        writer.track(WIDTH_TRACK, "width", ROOT_TRACK, counter=True)
        used_epochs = {record.epoch for record in self.dump.records}
        for epoch in self.dump.epochs:
            if epoch.epoch_id in used_epochs:
                writer.track(
                    THREAD_TRACKS + epoch.epoch_id,
                    f"{epoch.get_label()} (ring {epoch.ring})",
                    ROOT_TRACK,
                )
        # Thread tracks: the slice events of each track merged with its own instants by timestamp, then
        # slot; slots of different rings are not compared.
        slice_events: dict[int, list[_TrackEvent]] = {}
        for track, slices in self.get_thread_slices().items():
            events = self.get_slice_events(track, slices)
            events.sort(key=lambda event: (event[0], event[1], event[2]))
            slice_events[track] = events
        next_slice = {track: 0 for track in slice_events}
        written = 0
        for record in self.dump.records:
            if not self.kept[record.eid]:
                continue
            track = THREAD_TRACKS + record.epoch
            events = slice_events.get(track, [])
            key = (record.ns, record.slot * 2)
            while (
                next_slice.get(track, 0) < len(events)
                and events[next_slice[track]][:2] <= key
            ):
                self.write_event(events[next_slice[track]])
                next_slice[track] += 1
            self.write_record(record)
            written += 1
        for track, events in slice_events.items():
            for event in events[next_slice[track] :]:
                self.write_event(event)
        # Fiber tracks, one after the other, each in time order; a stop is an instant.
        stops: dict[int, list[Record]] = {}
        for run in self.runs:
            end = run.end
            if end is not None and end.event.role == "FiberStop" and self.kept[end.eid]:
                stops.setdefault(run.fiber, []).append(end)
        states = _get_fiber_states(self.dump, self.facts, self.selection)
        for fiber in sorted(set(states) | set(stops)):
            track = self.get_fiber_track(fiber)
            events = self.get_slice_events(track, states.get(fiber, []))
            for stop in stops.get(fiber, []):
                events.append(
                    (
                        stop.ns,
                        NEVER_ORDER,
                        len(events),
                        track,
                        INSTANT,
                        "stop",
                        _annotations(stop),
                        [],
                    )
                )
            for event in sorted(
                events, key=lambda event: (event[0], event[1], event[2])
            ):
                self.write_event(event)
        return written

    def write_record(self, record: Record) -> None:
        """The instant of a kept record that no slice stands for, and the width counter."""
        writer = self.writer
        role = record.event.role
        if record.eid not in self.slice_records:
            flow = self.enqueue_flow.get(record.eid) or self.io_flow.get(record.eid)
            starts = role in ("FiberEnqueue", "IoEnqueue")
            writer.event(
                record.ns,
                THREAD_TRACKS + record.epoch,
                INSTANT,
                record.event.name,
                _annotations(record),
                flows=[flow] if flow and starts else [],
                terminating_flows=[flow] if flow and not starts else [],
            )
        if role == "WindowVerdict":
            writer.event(record.ns, WIDTH_TRACK, COUNTER, counter=record.get("width"))
        elif role == "Grow":
            writer.event(
                record.ns, WIDTH_TRACK, COUNTER, counter=record.get("from") + 1
            )
        elif role == "Shrink":
            writer.event(record.ns, WIDTH_TRACK, COUNTER, counter=record.get("to"))


ROOT_TRACK, FIBERS_TRACK, WIDTH_TRACK = 1, 2, 3
# Track uuid of ring epoch i: THREAD_TRACKS + i.
THREAD_TRACKS = 1000
NEVER_NS = 1 << 64


def cmd_trace_perfetto(path: str, params: TraceParams) -> None:
    """Convert a dump to a Perfetto trace: a track per thread and per fiber, flows enqueue -> run and IO."""
    from ci.commands.trace_facts import Selection, build_facts

    output = params.output or os.path.splitext(path)[0] + ".pftrace"
    check_output_path(path, output)
    dump = read_dump(path)
    _log_dropped(dump, path)
    load_symbols(dump, params.binary)
    load_fiber_names(dump)
    facts = build_facts(dump)
    with open(output, "wb") as stream:
        export = _PerfettoExport(
            dump, facts, Selection(dump, params), PerfettoWriter(stream)
        )
        written = export.write()
    log.info(
        "wrote %s: %d records, %d fiber tracks",
        output,
        written,
        len(export.fiber_tracks),
    )
