"""Readout of a silk trace dump (Tracer::dump): decode, text timeline, statistics, Perfetto export."""

import heapq
import os
import subprocess
import re
import struct
import sys
from dataclasses import dataclass, field
from typing import BinaryIO, Iterator

from ci.commands.process import log

HEADER = struct.Struct("<8sII Q QQQ QQQ Q")
BUFFER_HEADER = struct.Struct("<QQQQ iHBB")
SLOT = 32
CONTINUATION_ID = 0xFFFF
THREAD_KINDS = ["none", "scheduler", "worker", "external"]
ARG_TYPES = ["uint", "int", "bool", "enum", "pointer", "fiber", "text"]
INVALID_PROCESSOR = 1 << 10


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
    """Schema of one event id."""

    id: int
    name: str
    provider: str
    group: str
    slots: int
    args: list[Arg]


@dataclass
class Record:
    """One decoded record; buffer is the index of the ring that holds it, slot its write position there."""

    ns: int
    cpu: int
    buffer: int
    event: Event
    values: list[int]
    slot: int = 0

    def get(self, name: str) -> int:
        for arg, value in zip(self.event.args, self.values):
            if arg.name == name:
                return value
        raise KeyError(name)


@dataclass
class Buffer:
    """One ring of the dump."""

    index: int
    kind: str
    thread_id: int
    processor: int
    capacity: int
    slots: int
    lost: int


@dataclass
class Dump:
    """A decoded trace dump, records merged in time order."""

    events: dict[int, Event]
    buffers: list[Buffer]
    records: list[Record] = field(default_factory=list)
    frequency: int = 0
    anchor_address: int = 0


def _read_exactly(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("truncated trace dump")
    return data


def _parse_schema(lines: list[str]) -> dict[int, Event]:
    events: dict[int, Event] = {}
    provider = ""
    groups: dict[int, str] = {}
    event: Event | None = None
    for line in lines:
        words = line.split(" ")
        if words[0] == "provider":
            provider = words[1]
        elif words[0] == "group":
            groups[int(words[1])] = words[2]
        elif words[0] == "event":
            group_bit = int(words[3])
            event = Event(
                int(words[1]), words[2], provider, str(group_bit), int(words[4]), []
            )
            event.group = groups.get(group_bit, str(group_bit))
            events[event.id] = event
        elif words[0] == "arg" and event is not None:
            enum_names = words[6].split(",") if len(words) > 6 else []
            event.args.append(
                Arg(
                    words[1],
                    ARG_TYPES[int(words[2])],
                    int(words[3]),
                    int(words[4]),
                    int(words[5]),
                    enum_names,
                )
            )
    # Group names arrive after the events of earlier providers too; resolve the bit numbers left over.
    for event in events.values():
        if event.group.isdigit():
            event.group = groups.get(int(event.group), event.group)
    return events


def _decode_value(lanes: tuple[int, ...], arg: Arg) -> int:
    value = lanes[arg.lane] >> arg.shift
    if arg.bits < 64:
        value &= (1 << arg.bits) - 1
    if arg.type == "int" and value >= 1 << (arg.bits - 1):
        value -= 1 << arg.bits
    return value


def read_dump(path: str) -> Dump:
    """Decode a dump file; records of every ring merged by timestamp."""
    with open(path, "rb") as stream:
        header = HEADER.unpack(_read_exactly(stream, HEADER.size))
        magic, version, buffer_count, frequency = (
            header[0],
            header[1],
            header[2],
            int(header[3]),
        )
        if magic != b"SILKTRC\0" or version != 1:
            raise ValueError(f"{path}: not a silk trace dump (version 1)")
        if not frequency:
            raise ValueError(f"{path}: the dump has no TSC frequency")
        anchor_cycles: int = header[4]
        anchor_ns: int = header[5]
        anchor_address: int = header[10]

        lines: list[str] = []
        while True:
            line = stream.readline().decode("ascii").rstrip("\n")
            if line == "end":
                break
            lines.append(line)
        events = _parse_schema(lines)

        def to_ns(cycles: int) -> int:
            return anchor_ns + (cycles - anchor_cycles) * 1_000_000_000 // frequency

        dump = Dump(events, [], frequency=frequency, anchor_address=anchor_address)
        unknown = Event(-1, "Unknown", "", "", 1, [])
        for index in range(buffer_count):
            first, slots, capacity, owner_start, thread_id, processor, kind, _ = (
                BUFFER_HEADER.unpack(_read_exactly(stream, BUFFER_HEADER.size))
            )
            words = _read_exactly(stream, slots * SLOT)
            (valid_from,) = struct.unpack("<Q", _read_exactly(stream, 8))
            dump.buffers.append(
                Buffer(
                    index,
                    THREAD_KINDS[kind],
                    thread_id,
                    processor,
                    capacity,
                    slots,
                    max(0, first),
                )
            )
            unpacked = list(struct.iter_unpack("<QQQQ", words))
            slot = valid_from - first
            while slot < slots:
                cycles, word1, word2, word3 = unpacked[slot]
                event_id = word1 & 0xFFFF
                if event_id == CONTINUATION_ID:
                    slot += 1
                    continue
                event = events.get(event_id, unknown)
                if slot + event.slots > slots:
                    break
                lanes: tuple[int, ...] = (word1 >> 32, word2, word3, 0, 0, 0)
                if event.slots == 2:
                    next_word0, _, next_word2, next_word3 = unpacked[slot + 1]
                    lanes = (
                        word1 >> 32,
                        word2,
                        word3,
                        next_word0,
                        next_word2,
                        next_word3,
                    )
                values = [_decode_value(lanes, arg) for arg in event.args]
                dump.records.append(
                    Record(
                        to_ns(cycles),
                        (word1 >> 16) & 0xFFFF,
                        index,
                        event,
                        values,
                        first + slot,
                    )
                )
                slot += event.slots
    # Merge the rings by time but keep each ring in write order: timestamps may step back inside a ring (a
    # probe reuses a TSC read earlier on its path), and the ring-local state machines need write order.
    rings: dict[int, list[Record]] = {}
    for record in dump.records:
        rings.setdefault(record.buffer, []).append(record)
    dump.records = list(heapq.merge(*rings.values(), key=lambda record: record.ns))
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
        if record.event.provider != "Scheduler":
            continue
        if record.event.name == "FiberCreate" and record.values[0] not in FIBER_NAMES:
            entry = POINTER_NAMES.get(record.get("entry"), "").split("(")[0]
            if entry:
                FIBER_NAMES[record.values[0]] = "::".join(entry.split("::")[-2:])
        elif record.event.name == "FiberName":
            FIBER_NAMES[record.values[0]] = dict(
                display_args(record.event, record.values)
            )["name"]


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
    if arg.type == "uint" and arg.bits == 16 and value == INVALID_PROCESSOR:
        return "-"
    return str(value)


def format_record(record: Record, origin_ns: int, buffers: list[Buffer]) -> str:
    buffer = buffers[record.buffer]
    thread = (
        f"cpu{buffer.processor}"
        if buffer.kind == "scheduler"
        else f"{buffer.kind}{buffer.thread_id}"
    )
    args = " ".join(
        f"{name}={value}" for name, value in display_args(record.event, record.values)
    )
    return f"{(record.ns - origin_ns) / 1000:14.3f} us  {thread:<16} @{record.cpu:<3} {record.event.name:<18} {args}"


def _fiber_of(record: Record) -> int | None:
    args = record.event.args
    if args and args[0].type == "fiber":
        return record.values[0]
    return None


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


def _select(dump: Dump, params: TraceParams) -> Iterator[Record]:
    if not dump.records:
        return
    origin = dump.records[0].ns
    fiber = parse_fiber(params.fiber) if params.fiber else None
    pattern = re.compile(params.event) if params.event else None
    for record in dump.records:
        offset_us = (record.ns - origin) / 1000
        if params.begin and offset_us < params.begin:
            continue
        if params.end and offset_us > params.end:
            break
        if fiber is not None and fiber not in [
            value
            for arg, value in zip(record.event.args, record.values)
            if arg.type == "fiber"
        ]:
            continue
        buffer = dump.buffers[record.buffer]
        if params.cpu >= 0 and not (
            buffer.kind == "scheduler" and buffer.processor == params.cpu
        ):
            continue
        if pattern and not pattern.search(record.event.name):
            continue
        yield record


def cmd_trace_show(path: str, params: TraceParams) -> None:
    """Print the records of a dump as a timeline."""
    dump = read_dump(path)
    load_symbols(dump, params.binary)
    load_fiber_names(dump)
    if not dump.records:
        log.warning("%s: no records", path)
        return
    origin = dump.records[0].ns
    out = sys.stdout
    for record in _select(dump, params):
        out.write(format_record(record, origin, dump.buffers) + "\n")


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


def compute_stats(dump: Dump, records: list[Record]) -> list[str]:
    """The standard analyses of a trace, as report lines."""
    lines: list[str] = []
    if not records:
        return ["no records"]
    span_ns = max(1, records[-1].ns - records[0].ns)
    lines.append(
        f"span {span_ns / 1e6:.3f} ms, {len(records):,} records, {len(records) * 1e9 / span_ns:,.0f}/s"
    )

    counts: dict[str, int] = {}
    for record in records:
        counts[record.event.name] = counts.get(record.event.name, 0) + 1
    lines.append("events:")
    for name, count in sorted(counts.items(), key=lambda item: -item[1]):
        lines.append(f"    {name:<20} {count:>12,} {count * 1e9 / span_ns:>14,.0f}/s")

    ready: list[int] = []
    slice_ns: list[int] = []
    suspended: list[int] = []
    enqueue_at: dict[int, int] = {}
    run_at: dict[int, int] = {}
    switch_at: dict[int, int] = {}
    last_cpu: dict[int, int] = {}
    stolen: set[int] = set()
    migrations = 0
    steals = 0
    occupancy: dict[int, int] = {}
    depth_at_dequeue: dict[int, int] = {}
    dispatch_pass: dict[int, int] = {}
    io_submit: dict[int, int] = {}
    io_latency: list[int] = []
    width_events: list[str] = []
    verdicts: dict[str, int] = {}
    # Fibers run by the current dispatch pass of each scheduler ring, and the passes deeper than DEEP_PASS.
    pass_fibers: dict[int, list[int]] = {}
    deep_passes: dict[int, list[tuple[int, int]]] = {}
    passes_checked = 0
    membership_mismatches = 0
    # The first pass of a wrapped ring lost its first runs to the overwrite, so it is not checked.
    passes_skipped = 0
    rings_with_pass: set[int] = set()
    for record in records:
        name = record.event.name
        fiber = _fiber_of(record)
        buffer = dump.buffers[record.buffer]
        if name == "FiberEnqueue" and fiber is not None:
            enqueue_at[fiber] = record.ns
            if fiber in switch_at:
                suspended.append(record.ns - switch_at.pop(fiber))
            target = record.get("target")
            if target != INVALID_PROCESSOR:
                occupancy[target] = occupancy.get(target, 0) + 1
        elif name == "FiberSteal" and fiber is not None:
            steals += 1
            stolen.add(fiber)
            victim = record.get("victim")
            depth = occupancy.get(victim, 0)
            depth_at_dequeue[depth] = depth_at_dequeue.get(depth, 0) + 1
            occupancy[victim] = max(0, depth - 1)
        elif name == "FiberRun" and fiber is not None:
            if fiber in enqueue_at:
                ready.append(record.ns - enqueue_at.pop(fiber))
            run_at[fiber] = record.ns
            if buffer.kind == "scheduler":
                # A stolen run belongs to the steal loop: not to a dispatch pass, not to this queue.
                if fiber in stolen:
                    stolen.discard(fiber)
                else:
                    pass_fibers.setdefault(record.buffer, []).append(fiber)
                    depth = occupancy.get(buffer.processor, 0)
                    depth_at_dequeue[depth] = depth_at_dequeue.get(depth, 0) + 1
                    occupancy[buffer.processor] = max(0, depth - 1)
                if fiber in last_cpu and last_cpu[fiber] != buffer.processor:
                    migrations += 1
                last_cpu[fiber] = buffer.processor
        elif name in ("FiberSwitchOut", "FiberStop") and fiber is not None:
            if fiber in run_at:
                slice_ns.append(record.ns - run_at.pop(fiber))
            if name == "FiberSwitchOut":
                switch_at[fiber] = record.ns
        elif name == "DispatchPass":
            dispatched = record.get("dispatched")
            dispatch_pass[dispatched] = dispatch_pass.get(dispatched, 0) + 1
            ran = pass_fibers.pop(record.buffer, [])
            wrapped_start = (
                record.buffer not in rings_with_pass and buffer.slots == buffer.capacity
            )
            rings_with_pass.add(record.buffer)
            if buffer.kind == "scheduler" and wrapped_start:
                passes_skipped += 1
            elif buffer.kind == "scheduler":
                passes_checked += 1
                if len(ran) != dispatched:
                    membership_mismatches += 1
            if dispatched > DEEP_PASS and buffer.kind == "scheduler":
                deep_passes.setdefault(buffer.processor, []).append(
                    (dispatched, len(set(ran)))
                )
        elif name == "IoEnqueue":
            io_submit[record.get("future")] = record.ns
        elif name == "IoComplete":
            submitted = io_submit.pop(record.get("future"), None)
            if submitted is not None:
                io_latency.append(record.ns - submitted)
        elif name == "WindowVerdict":
            action = format_value(record.event.args[7], record.get("action"))
            verdicts[action] = verdicts.get(action, 0) + 1
        elif name in ("Grow", "Shrink"):
            args = " ".join(
                f"{arg.name}={format_value(arg, value)}"
                for arg, value in zip(record.event.args, record.values)
            )
            width_events.append(
                f"    {(record.ns - records[0].ns) / 1e6:10.3f} ms {name:<7} {args}"
            )

    lines.append("latency:")
    lines.append(f"    ready-to-run   {_percentiles(ready)}")
    lines.append(f"    run slice      {_percentiles(slice_ns)}")
    lines.append(f"    suspended      {_percentiles(suspended)}")
    lines.append(f"    io             {_percentiles(io_latency)}")
    lines.append(
        f"fibers: {len(last_cpu):,} ran, {migrations:,} cpu changes, {steals:,} steals"
    )
    if dispatch_pass:
        lines.append("dispatch pass depth (fibers run by one handleReadyQueue pass):")
        lines += _histogram(dispatch_pass, "depth")
    if depth_at_dequeue:
        lines.append("ready queue length at dequeue (the dequeued fiber included):")
        lines += _histogram(depth_at_dequeue, "length")
    if passes_checked or passes_skipped:
        lines.append(
            f"runs matched to passes: {passes_checked - membership_mismatches:,} of {passes_checked:,} passes "
            f"({passes_skipped} first passes of wrapped rings not checked)"
        )
    if deep_passes:
        all_deep = [count for passes in deep_passes.values() for _, count in passes]
        lines.append(
            f"dispatch passes deeper than {DEEP_PASS} (each adds dispatched - 2 to the window backlog vote): "
            f"{len(all_deep):,}, {sum(count == 2 for count in all_deep):,} of them ran exactly two fibers"
        )
        for cpu, passes in sorted(deep_passes.items(), key=lambda item: -len(item[1])):
            depths = [depth for depth, _ in passes]
            fibers = [count for _, count in passes]
            lines.append(
                f"    cpu{cpu:<4} passes={len(passes):<7,} depth avg={sum(depths) / len(depths):6.1f} "
                f"max={max(depths):<4} distinct fibers per pass avg={sum(fibers) / len(fibers):5.1f} "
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
    dump = read_dump(path)
    load_symbols(dump, params.binary)
    load_fiber_names(dump)
    for buffer in dump.buffers:
        if buffer.slots == buffer.capacity and buffer.kind != "none":
            log.info(
                "ring %d (%s %d) wrapped: only its last %d slots remain",
                buffer.index,
                buffer.kind,
                buffer.processor if buffer.kind == "scheduler" else buffer.thread_id,
                buffer.capacity,
            )
    for line in compute_stats(dump, list(_select(dump, params))):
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


class PerfettoWriter:
    """Writes TrackEvent packets of a Perfetto trace, hand-encoded."""

    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.first = True

    def packet(self, body: bytes) -> None:
        body += _field_varint(10, SEQUENCE_ID)
        if self.first:
            body += _field_varint(13, 1)
            self.first = False
        self.stream.write(_field_bytes(1, body))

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


def cmd_trace_perfetto(path: str, params: TraceParams) -> None:
    """Convert a dump to a Perfetto trace: a track per thread and per fiber, flows enqueue -> run and IO."""
    dump = read_dump(path)
    load_symbols(dump, params.binary)
    load_fiber_names(dump)
    output = params.output or os.path.splitext(path)[0] + ".pftrace"
    records = list(_select(dump, params))
    with open(output, "wb") as stream:
        writer = PerfettoWriter(stream)
        root = 1
        writer.track(root, "silk")
        fibers_root = 2
        writer.track(fibers_root, "fibers", root)
        width_track = 3
        writer.track(width_track, "width", root, counter=True)

        thread_tracks: dict[int, int] = {}
        for buffer in dump.buffers:
            if buffer.slots == 0:
                continue
            uuid = 1000 + buffer.index
            label = (
                f"cpu{buffer.processor}"
                if buffer.kind == "scheduler"
                else f"{buffer.kind} {buffer.thread_id}"
            )
            writer.track(uuid, label, root)
            thread_tracks[buffer.index] = uuid

        fiber_tracks: dict[int, int] = {}
        open_thread_slice: dict[int, str] = {}
        open_fiber_slice: dict[int, bool] = {}
        flow_ids = 0
        pending_flow: dict[int, int] = {}
        io_flow: dict[int, int] = {}

        def fiber_track(fiber: int) -> int:
            if fiber not in fiber_tracks:
                uuid = 1 << 40 | len(fiber_tracks)
                writer.track(uuid, f"fiber {format_fiber(fiber)}", fibers_root)
                fiber_tracks[fiber] = uuid
            return fiber_tracks[fiber]

        def end_fiber_slice(fiber: int, ns: int) -> None:
            if open_fiber_slice.pop(fiber, False):
                writer.event(ns, fiber_track(fiber), SLICE_END)

        for record in records:
            track = thread_tracks[record.buffer]
            name = record.event.name
            fiber = _fiber_of(record)
            if name == "FiberRun" and fiber is not None:
                flows = [pending_flow.pop(fiber)] if fiber in pending_flow else []
                writer.event(
                    record.ns,
                    track,
                    SLICE_BEGIN,
                    f"fiber {format_fiber(fiber)}",
                    _annotations(record),
                    terminating_flows=flows,
                )
                open_thread_slice[record.buffer] = "fiber"
                end_fiber_slice(fiber, record.ns)
                buffer = dump.buffers[record.buffer]
                where = (
                    f"cpu{buffer.processor}"
                    if buffer.kind == "scheduler"
                    else buffer.kind
                )
                writer.event(
                    record.ns, fiber_track(fiber), SLICE_BEGIN, f"running {where}"
                )
                open_fiber_slice[fiber] = True
            elif name in ("FiberSwitchOut", "FiberStop") and fiber is not None:
                if open_thread_slice.pop(record.buffer, None) == "fiber":
                    writer.event(record.ns, track, SLICE_END)
                end_fiber_slice(fiber, record.ns)
                if name == "FiberSwitchOut":
                    writer.event(
                        record.ns,
                        fiber_track(fiber),
                        SLICE_BEGIN,
                        "suspended",
                        _annotations(record),
                    )
                    open_fiber_slice[fiber] = True
                else:
                    writer.event(
                        record.ns,
                        fiber_track(fiber),
                        INSTANT,
                        "stop",
                        _annotations(record),
                    )
            elif name == "FiberEnqueue" and fiber is not None:
                flow_ids += 1
                pending_flow[fiber] = flow_ids
                writer.event(
                    record.ns,
                    track,
                    INSTANT,
                    name,
                    _annotations(record),
                    flows=[flow_ids],
                )
                end_fiber_slice(fiber, record.ns)
                writer.event(
                    record.ns,
                    fiber_track(fiber),
                    SLICE_BEGIN,
                    "ready",
                    _annotations(record),
                )
                open_fiber_slice[fiber] = True
            elif name == "Park":
                writer.event(
                    record.ns, track, SLICE_BEGIN, "park", _annotations(record)
                )
                open_thread_slice[record.buffer] = "park"
            elif name == "Unpark":
                if open_thread_slice.pop(record.buffer, None) == "park":
                    writer.event(
                        record.ns, track, SLICE_END, annotations=_annotations(record)
                    )
            elif name == "IoEnqueue":
                flow_ids += 1
                io_flow[record.get("future")] = flow_ids
                writer.event(
                    record.ns,
                    track,
                    INSTANT,
                    name,
                    _annotations(record),
                    flows=[flow_ids],
                )
            elif name == "IoComplete":
                flow = io_flow.pop(record.get("future"), None)
                writer.event(
                    record.ns,
                    track,
                    INSTANT,
                    name,
                    _annotations(record),
                    terminating_flows=[flow] if flow else [],
                )
            else:
                writer.event(record.ns, track, INSTANT, name, _annotations(record))

            if name == "WindowVerdict":
                writer.event(
                    record.ns, width_track, COUNTER, counter=record.get("width")
                )
            elif name == "Grow":
                writer.event(
                    record.ns, width_track, COUNTER, counter=record.get("from") + 1
                )
            elif name == "Shrink":
                writer.event(record.ns, width_track, COUNTER, counter=record.get("to"))
    log.info(
        "wrote %s: %d records, %d fiber tracks", output, len(records), len(fiber_tracks)
    )
