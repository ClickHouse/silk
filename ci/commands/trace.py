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
# Entries of the tracer's mask history: a dump with this many mask lines may have lost older changes.
MASK_HISTORY_SIZE = 64
# Silk's own providers: in a dump without the cpu type, their 16-bit unsigned arguments are processor numbers.
SILK_PROVIDERS = ("Scheduler", "Trace")

# The arguments the readers use, by provider and event. An event gets its role, the name the readers
# dispatch on, only when it comes from that provider and has these arguments.
ROLE_ARGS: dict[tuple[str, str], tuple[str, ...]] = {
    ("Trace", "ThreadAttach"): ("threadId", "processor", "kind"),
    ("Scheduler", "FiberCreate"): ("fiber", "entry"),
    ("Scheduler", "FiberName"): ("fiber",),
    ("Scheduler", "FiberEnqueue"): ("fiber", "target", "kind"),
    ("Scheduler", "FiberWakeWhileSuspending"): ("fiber",),
    ("Scheduler", "FiberRun"): ("fiber",),
    ("Scheduler", "FiberSwitchOut"): ("fiber", "callback"),
    ("Scheduler", "FiberSuspendCancel"): ("fiber",),
    ("Scheduler", "FiberSteal"): ("fiber", "victim"),
    ("Scheduler", "FiberStop"): ("fiber", "result"),
    ("Scheduler", "IoEnqueue"): ("future", "processor", "opcode", "fd"),
    ("Scheduler", "IoComplete"): ("future", "processor", "result"),
    ("Scheduler", "Park"): ("waitNs", "kind"),
    ("Scheduler", "Unpark"): ("outcome",),
    ("Scheduler", "DispatchPass"): ("dispatched",),
    ("Scheduler", "WindowVerdict"): ("width", "action"),
    ("Scheduler", "Grow"): ("from", "producer", "door"),
    ("Scheduler", "Shrink"): ("from", "to", "processor"),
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
    groups: dict[int, tuple[str, str]] = field(default_factory=dict)
    mask_history: list[tuple[int, int]] = field(default_factory=list)
    capture_cycles: int = 0
    unknown_records: int = 0

    def to_ns(self, cycles: int) -> int:
        """CLOCK_MONOTONIC nanoseconds of a TSC value."""
        return (
            self.anchor_ns
            + (cycles - self.anchor_cycles) * 1_000_000_000 // self.frequency
        )

    def get_group_bit(self, provider: str, name: str) -> int | None:
        for bit, (group_provider, group_name) in self.groups.items():
            if group_provider == provider and group_name == name:
                return bit
        return None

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
    arg_type = ARG_TYPES[type_id] if type_id < len(ARG_TYPES) else f"type{type_id}"
    if lane > 5 or not 0 < bits <= 64 or shift + bits > (32 if lane == 0 else 64):
        raise ValueError(f"argument {words[1]} does not fit its lane")
    enum_names = words[6].split(",") if len(words) > 6 else []
    return Arg(words[1], arg_type, lane, shift, bits, enum_names)


def _parse_schema(lines: list[str], dump: Dump) -> dict[int, Event]:
    """Decode the schema lines into events; mask and capture lines go to dump."""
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
        required = ROLE_ARGS.get((event.provider, event.name))
        if required is not None and all(name in event.position for name in required):
            event.role = event.name
        if has_cpu_type or event.provider not in SILK_PROVIDERS:
            continue
        for arg in event.args:
            if arg.type == "uint" and arg.bits == 16:
                arg.type = "cpu"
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


def _decode_ring(
    dump: Dump, buffer: Buffer, unpacked: list[tuple[int, ...]], unknown: Event
) -> list[Record]:
    """The records of one ring from its valid slots; drops a two-slot record whose second slot is not a
    continuation, and the records before the capture start."""
    records: list[Record] = []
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
            event = unknown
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
        if cycles < capture:
            buffer.dropped_before_capture += 1
            slot += event.slots
            continue
        records.append(
            Record(
                dump.to_ns(cycles),
                cycles,
                (word1 >> 16) & 0xFFFF,
                buffer.index,
                buffer.first_slot + slot,
                event,
                [_decode_value(lanes, arg) for arg in event.args],
            )
        )
        slot += event.slots
    return records


def _resolve_owners(dump: Dump) -> None:
    """Split each ring into RingEpoch by its ThreadAttach records and give each record its epoch. Records
    before the first attach belong to the header's owner only when it attached before the first valid slot.
    """
    for buffer, records in zip(dump.buffers, dump.rings):
        epoch: RingEpoch | None = None
        for record in records:
            if record.event.role == "ThreadAttach":
                kind_arg = record.event.args[record.event.position["kind"]]
                kind = record.get("kind")
                processor = record.get("processor")
                epoch = RingEpoch(
                    len(dump.epochs),
                    buffer.index,
                    record.slot,
                    (
                        kind_arg.enum_names[kind].lower()
                        if kind < len(kind_arg.enum_names)
                        else "none"
                    ),
                    record.get("threadId"),
                    None if processor == INVALID_PROCESSOR else processor,
                    "ok",
                    record.eid,
                )
                dump.epochs.append(epoch)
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
            anchor_address=header[10],
        )
        dump.events = _parse_schema(_read_schema_lines(stream, path), dump)

        ring_bytes = BUFFER_HEADER.size + 8
        if buffer_count * ring_bytes > file_size - stream.tell():
            raise ValueError(f"{path}: {buffer_count} rings do not fit the file")
        unknown = Event(-1, "Unknown", "", "", 1, [])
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
            buffer = Buffer(
                index,
                THREAD_KINDS[kind],
                thread_id,
                processor,
                capacity,
                slots,
                first,
                min(max(valid_from, first), first + slots),
                owner_start,
            )
            dump.buffers.append(buffer)
            dump.rings.append(_decode_ring(dump, buffer, unpacked, unknown))

    _resolve_owners(dump)
    # Stable sort: records with equal cycles keep ring order, then slot order.
    dump.records = [record for ring in dump.rings for record in ring]
    dump.records.sort(key=attrgetter("cycles"))
    for eid, record in enumerate(dump.records):
        record.eid = eid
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
        if role == "FiberCreate" and record.get("fiber") not in FIBER_NAMES:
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
    for line in result.stdout.splitlines():
        address, kind, name = (line.split(" ", 2) + ["", ""])[:3]
        if kind in ("T", "t", "W", "w") and address:
            symbols[int(address, 16)] = name
    anchor = next(
        (address for address, name in symbols.items() if name == ANCHOR_SYMBOL), None
    )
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


def _count_migrations(runs: "list[Run]") -> int:
    """CPU changes between consecutive scheduler runs of the same fiber."""
    last_cpu: dict[int, int | None] = {}
    migrations = 0
    for run in runs:
        if run.epoch.kind != "scheduler":
            continue
        if run.fiber in last_cpu and last_cpu[run.fiber] != run.epoch.processor:
            migrations += 1
        last_cpu[run.fiber] = run.epoch.processor
    return migrations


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
    if facts.coverage.has_gaps:
        lines.append(
            "group mask changes: facts across a period with their group off are marked cut and not counted"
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
    ok_waits = [wait for wait in waits if wait.quality == "ok"]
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
        if op.quality == "ok" and op.complete is not None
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
    lines.append(
        f"fibers: {len({run.fiber for run in runs}):,} ran, {_count_migrations(runs):,} cpu changes, "
        f"{steals:,} steals"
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
            "ready queue length at dequeue (the dequeued fiber included; unknown before a CPU's first park or "
            "while a group was off):"
        )
        lines += _histogram(lengths, "length") if lengths else []
        lines.append(f"    length=unknown    {unknown_lengths:>12,}")

    qualities: dict[str, int] = {}
    for item in passes:
        qualities[item.quality] = qualities.get(item.quality, 0) + 1
    checked = qualities.get("ok", 0) + qualities.get("mismatch", 0)
    not_checked = (
        f"{qualities.get('left_open', 0):,} first passes of rings with lost history and "
        f"{qualities.get('cut', 0):,} passes cut by a group mask change not checked"
    )
    if checked:
        lines.append(
            f"runs matched to passes: {qualities.get('ok', 0):,} of {checked:,} passes ({not_checked})"
        )
    elif passes:
        lines.append(
            f"runs matched to passes: no complete pass to check ({not_checked})"
        )

    deep_passes: dict[int | None, list[tuple[int, int]]] = {}
    for item in passes:
        if item.dispatched > DEEP_PASS and item.quality == "ok":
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


class PerfettoWriter:
    """Writes TrackEvent packets of a Perfetto trace, hand-encoded; timestamps are CLOCK_MONOTONIC, and each
    track's timestamps never step back, so its slices nest."""

    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.first = True
        self.track_ns: dict[int, int] = {}

    def packet(self, body: bytes) -> None:
        body += _field_varint(10, SEQUENCE_ID) + _field_varint(58, CLOCK_MONOTONIC)
        if self.first:
            body += _field_varint(13, 1)
            self.first = False
        self.stream.write(_field_bytes(1, body))

    def clock_snapshot(self, ns: int) -> None:
        """Declare CLOCK_MONOTONIC the trace clock, so the timestamps need no conversion to BOOTTIME."""
        clock = _field_varint(1, CLOCK_MONOTONIC) + _field_varint(2, ns)
        snapshot = _field_bytes(1, clock) + _field_varint(2, CLOCK_MONOTONIC)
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
        ns = max(ns, self.track_ns.get(track, ns))
        self.track_ns[track] = ns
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


class _PerfettoExport:
    """Emits the records of a dump in eid order: runs and parks from the facts as slices on the track of
    the owning thread, fiber states on a track per fiber, flows from enqueue to run and from IO enqueue to
    completion, every other kept record as an instant."""

    def __init__(
        self, dump: Dump, facts: "Facts", selection: "Selection", writer: PerfettoWriter
    ) -> None:
        self.dump = dump
        self.writer = writer
        self.selection = selection
        self.fiber_tracks: dict[int, int] = {}
        self.fiber_open: set[int] = set()
        self.thread_open: dict[int, object] = {}
        self.kept: list[bool] = [
            selection.keep_record(record) for record in dump.records
        ]
        # Slice actions by eid, for the runs and parks of the selection: "begin" at the first record, "end"
        # at the last, or "last" after the instant of the last record written during a fact without an end.
        self.actions: dict[int, list[tuple[str, object]]] = {}
        self.slice_records: set[int] = set()
        for run in facts.runs:
            if selection.keep_run(run):
                self._add_slice(run.record, run.end, run.last, run)
        for park in facts.parks:
            if selection.keep_park(park):
                self._add_slice(park.record, park.end, park.last, park)
        # Flows: the enqueue eid of each drawn ready wait, the IO enqueue eid of each drawn completion.
        self.run_flow: dict[int, int] = {}
        self.enqueue_flow: dict[int, int] = {}
        for wait in facts.ready_waits:
            if (
                wait.quality == "ok"
                and self.kept[wait.enqueue.eid]
                and selection.keep_run(wait.run)
            ):
                self.enqueue_flow[wait.enqueue.eid] = wait.enqueue.eid * 2 + 1
                self.run_flow[wait.run.record.eid] = wait.enqueue.eid * 2 + 1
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

    def _add_slice(
        self, begin: Record, end: Record | None, last: Record, fact: object
    ) -> None:
        self.actions.setdefault(begin.eid, []).append(("begin", fact))
        self.slice_records.add(begin.eid)
        if end is not None:
            self.actions.setdefault(end.eid, []).append(("end", fact))
            self.slice_records.add(end.eid)
        else:
            self.actions.setdefault(last.eid, []).append(("last", fact))

    def get_fiber_track(self, fiber: int) -> int:
        if fiber not in self.fiber_tracks:
            uuid = 1 << 40 | len(self.fiber_tracks)
            self.writer.track(uuid, f"fiber {format_fiber(fiber)}", FIBERS_TRACK)
            self.fiber_tracks[fiber] = uuid
        return self.fiber_tracks[fiber]

    def set_fiber_state(
        self,
        fiber: int,
        ns: int,
        name: str | None,
        annotations: list[tuple[str, str]] | None = None,
    ) -> None:
        """End the open state slice of fiber; begin the state name unless it is None."""
        track = self.get_fiber_track(fiber)
        if fiber in self.fiber_open:
            self.writer.event(ns, track, SLICE_END)
            self.fiber_open.discard(fiber)
        if name is not None:
            self.writer.event(ns, track, SLICE_BEGIN, name, annotations)
            self.fiber_open.add(fiber)

    def apply(self, record: Record, action: str, fact: object) -> None:
        from ci.commands.trace_facts import Park, Run

        track = THREAD_TRACKS + record.epoch
        writer = self.writer
        if action != "begin":
            if self.thread_open.get(track) is fact:
                del self.thread_open[track]
                writer.event(record.ns, track, SLICE_END)
            if isinstance(fact, Run):
                if fact.end is not None and fact.end.event.role == "FiberSwitchOut":
                    self.set_fiber_state(
                        fact.fiber, record.ns, "suspended", _annotations(fact.end)
                    )
                else:
                    self.set_fiber_state(fact.fiber, record.ns, None)
                if fact.end is not None and fact.end.event.role == "FiberStop":
                    writer.event(
                        record.ns,
                        self.get_fiber_track(fact.fiber),
                        INSTANT,
                        "stop",
                        _annotations(fact.end),
                    )
            return
        if track in self.thread_open:
            writer.event(record.ns, track, SLICE_END)
        self.thread_open[track] = fact
        if isinstance(fact, Run):
            flow = self.run_flow.get(record.eid)
            writer.event(
                record.ns,
                track,
                SLICE_BEGIN,
                f"fiber {format_fiber(fact.fiber)}",
                _annotations(record) + [("quality", fact.quality)],
                terminating_flows=[flow] if flow else [],
            )
            self.set_fiber_state(
                fact.fiber,
                record.ns,
                f"running {self.dump.epochs[record.epoch].get_label()}",
            )
        elif isinstance(fact, Park):
            writer.event(
                record.ns,
                track,
                SLICE_BEGIN,
                "park",
                _annotations(record) + [("quality", fact.quality)],
            )

    def write(self) -> int:
        writer = self.writer
        if self.dump.records:
            writer.clock_snapshot(self.dump.records[0].ns)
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
        written = 0
        for record in self.dump.records:
            actions = self.actions.get(record.eid, [])
            for action, fact in sorted(actions, key=lambda item: item[0] != "end"):
                if action != "last":
                    self.apply(record, action, fact)
            self.write_record(record)
            for action, fact in actions:
                if action == "last":
                    self.apply(record, action, fact)
            written += self.kept[record.eid]
        return written

    def write_record(self, record: Record) -> None:
        """The instant of a kept record that no slice stands for, and the width counter."""
        writer = self.writer
        if not self.kept[record.eid]:
            return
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
            if role == "FiberEnqueue":
                self.set_fiber_state(
                    record.get("fiber"), record.ns, "ready", _annotations(record)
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
