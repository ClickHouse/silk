"""ctest trace-readout-py: check the decoder, the facts, stats, Perfetto and the SQLite index.

Usage, from the source root:
    trace_readout_test.py SIMULATOR CONFIG WORKDIR    a synthetic dump, then a short traced simulator run
    trace_readout_test.py --synthetic-only [WORKDIR]  the synthetic dump only (default WORKDIR build/tmp/trace-readout)
"""

import os
import sqlite3
import struct
import subprocess
import sys

sys.path.insert(0, os.getcwd())

from ci.commands.trace import (  # noqa: E402
    PerfettoWriter,
    Dump,
    Record,
    TraceParams,
    compute_stats,
    format_fiber,
    format_value,
    load_fiber_names,
    load_symbols,
    read_dump,
    _PerfettoExport,
)
from ci.commands.trace_facts import Facts, Selection, build_facts  # noqa: E402
from ci.commands.trace_index import build_index  # noqa: E402


def check(condition: bool, message: str) -> None:
    print(("PASS: " if condition else "FAIL: ") + message)
    if not condition:
        sys.exit(1)


#
# A synthetic dump in the Tracer::dump format.
#

UINT, INT, BOOL, ENUM, POINTER, FIBER, TEXT, CPU = range(8)
INVALID_PROCESSOR = 1024
ALL_GROUPS = (1 << 64) - 1
FIBER_GROUP_BIT = 0
KINDS = "NONE,SCHEDULER,WORKER,EXTERNAL"

# Provider, id base, groups, events: (name, group bit, slot count, args (name, type, lane, shift, bits, enum names)).
SCHEMA: list[
    tuple[
        str,
        int,
        list[tuple[int, str]],
        list[tuple[str, int, int, list[tuple[str, int, int, int, int, str]]]],
    ]
] = [
    (
        "Scheduler",
        0,
        [(0, "FIBER"), (1, "IO"), (2, "SYNC"), (3, "SCHED"), (4, "WIDTH")],
        [
            (
                "FiberCreate",
                0,
                1,
                [("fiber", FIBER, 1, 0, 64, ""), ("entry", POINTER, 2, 0, 64, "")],
            ),
            (
                "FiberName",
                0,
                2,
                [("fiber", FIBER, 1, 0, 64, "")]
                + [(f"name{i}", TEXT, 2 + i, 0, 64, "") for i in range(4)],
            ),
            (
                "FiberEnqueue",
                0,
                1,
                [
                    ("fiber", FIBER, 1, 0, 64, ""),
                    ("home", CPU, 0, 0, 16, ""),
                    ("target", CPU, 0, 16, 16, ""),
                    (
                        "kind",
                        ENUM,
                        2,
                        0,
                        8,
                        "HOME,MIGRATE,SHARED_QUEUE_FULL,SHARED_THREAD_MODE,PROXY",
                    ),
                ],
            ),
            ("FiberWakeWhileSuspending", 0, 1, [("fiber", FIBER, 1, 0, 64, "")]),
            (
                "FiberRun",
                0,
                1,
                [("fiber", FIBER, 1, 0, 64, ""), ("queue", CPU, 0, 0, 16, "")],
            ),
            (
                "FiberSwitchOut",
                0,
                1,
                [("fiber", FIBER, 1, 0, 64, ""), ("callback", POINTER, 2, 0, 64, "")],
            ),
            ("FiberSuspendCancel", 0, 1, [("fiber", FIBER, 1, 0, 64, "")]),
            (
                "FiberSteal",
                0,
                1,
                [("fiber", FIBER, 1, 0, 64, ""), ("victim", CPU, 0, 0, 16, "")],
            ),
            (
                "FiberStop",
                0,
                1,
                [("fiber", FIBER, 1, 0, 64, ""), ("result", INT, 0, 0, 32, "")],
            ),
            (
                "IoEnqueue",
                1,
                1,
                [
                    ("future", POINTER, 1, 0, 64, ""),
                    ("processor", CPU, 0, 0, 16, ""),
                    ("opcode", UINT, 0, 16, 8, ""),
                    ("fd", INT, 2, 0, 32, ""),
                ],
            ),
            (
                "IoComplete",
                1,
                1,
                [
                    ("future", POINTER, 1, 0, 64, ""),
                    ("processor", CPU, 0, 0, 16, ""),
                    ("result", INT, 2, 0, 32, ""),
                ],
            ),
            (
                "Park",
                3,
                1,
                [
                    ("waitNs", UINT, 1, 0, 64, ""),
                    ("prefixIndex", UINT, 0, 0, 16, ""),
                    ("width", UINT, 0, 16, 16, ""),
                    ("kind", ENUM, 2, 0, 8, "TIMED,STANDBY,INDEFINITE"),
                ],
            ),
            ("Unpark", 3, 1, [("outcome", ENUM, 0, 0, 8, "WOKEN,EXPIRED")]),
            ("DispatchPass", 3, 1, [("dispatched", UINT, 0, 0, 32, "")]),
            (
                "WindowVerdict",
                4,
                2,
                [
                    ("prefixIndex", UINT, 0, 0, 16, ""),
                    ("width", UINT, 0, 16, 16, ""),
                    ("reward", UINT, 1, 0, 64, ""),
                    ("waste", UINT, 2, 0, 64, ""),
                    ("backlog", UINT, 3, 0, 64, ""),
                    ("peakDispatched", UINT, 4, 0, 32, ""),
                    ("lowWindows", UINT, 4, 32, 32, ""),
                    ("action", ENUM, 5, 0, 8, "NONE,GROW,SHRINK"),
                    ("target", CPU, 5, 8, 16, ""),
                ],
            ),
            (
                "Grow",
                4,
                1,
                [
                    ("from", UINT, 0, 0, 16, ""),
                    ("producer", CPU, 0, 16, 16, ""),
                    ("door", ENUM, 1, 0, 8, "VOTE,BACKLOG,STANDBY"),
                ],
            ),
            (
                "Shrink",
                4,
                1,
                [
                    ("from", UINT, 0, 0, 16, ""),
                    ("to", UINT, 0, 16, 16, ""),
                    ("processor", CPU, 1, 0, 16, ""),
                ],
            ),
        ],
    ),
    (
        "Trace",
        0xF000,
        [(31, "TRACE")],
        [
            (
                "ThreadAttach",
                31,
                1,
                [
                    ("threadId", INT, 0, 0, 32, ""),
                    ("processor", CPU, 1, 0, 16, ""),
                    ("kind", ENUM, 1, 16, 8, KINDS),
                ],
            )
        ],
    ),
    # An application event named like a scheduler event, without its arguments, and a plain 16-bit number.
    (
        "App",
        0x1000,
        [(32, "REQUEST")],
        [
            (
                "IoComplete",
                32,
                1,
                [("bytes", UINT, 0, 0, 16, ""), ("owner", FIBER, 1, 0, 64, "")],
            )
        ],
    ),
]

# Id, slot count and arguments of each (provider, event) of SCHEMA.
EVENTS: dict[
    tuple[str, str], tuple[int, int, list[tuple[str, int, int, int, int, str]]]
] = {
    (provider, name): (base + offset, slot_count, args)
    for provider, base, _, events in SCHEMA
    for offset, (name, _, slot_count, args) in enumerate(events)
}


def make_fiber(cpu: int, counter: int, category: int = 0) -> int:
    return counter | cpu << 46 | category << 56


def encode_text(text: str) -> int:
    return int.from_bytes(text.encode().ljust(8, b"\0"), "little")


def encode(
    cycles: int, cpu: int, name: str, values: list[int], provider: str = "Scheduler"
) -> list[bytes]:
    """The slots of one record."""
    event_id, slot_count, args = EVENTS[(provider, name)]
    lanes = [0] * 6
    for (_, _, lane, shift, bits, _), value in zip(args, values):
        lanes[lane] |= (value & ((1 << bits) - 1)) << shift
    word1 = lanes[0] << 32 | cpu << 16 | event_id
    slots = [struct.pack("<QQQQ", cycles, word1, lanes[1], lanes[2])]
    if slot_count == 2:
        slots.append(struct.pack("<QQQQ", lanes[3], 0xFFFF, lanes[4], lanes[5]))
    return slots


def write_dump(
    path: str,
    rings: list[tuple[tuple[int, int, int, int, int, int, int], list[bytes]]],
    schema_lines: list[str],
    cpu_type: bool = True,
) -> None:
    """rings: ((first slot, capacity, owner start, thread id, processor, kind, valid from), slots)."""
    lines = []
    for provider, base, groups, events in SCHEMA:
        lines.append(f"provider {provider} {base} {len(events)}")
        lines += [f"group {bit} {name}" for bit, name in groups]
        for offset, (name, group, slot_count, args) in enumerate(events):
            lines.append(
                f"event {base + offset} {name} {group} {slot_count} {len(args)}"
            )
            for arg_name, arg_type, lane, shift, bits, enum_names in args:
                type_id = UINT if arg_type == CPU and not cpu_type else arg_type
                line = f"arg {arg_name} {type_id} {lane} {shift} {bits}"
                lines.append(line + (f" {enum_names}" if enum_names else ""))
    lines += schema_lines + ["end"]
    with open(path, "wb") as out:
        out.write(b"SILKTRC\0" + struct.pack("<IIQ", 1, len(rings), 1_000_000_000))
        out.write(struct.pack("<QQQ QQQ Q", 0, 0, 0, 3000, 3000, 0, 0))
        out.write(("\n".join(lines) + "\n").encode())
        for (
            first,
            capacity,
            owner_start,
            thread_id,
            processor,
            kind,
            valid_from,
        ), slots in rings:
            out.write(
                struct.pack(
                    "<QQQQiHBB",
                    first,
                    len(slots),
                    capacity,
                    owner_start,
                    thread_id,
                    processor,
                    kind,
                    0,
                )
            )
            out.write(b"".join(slots))
            out.write(struct.pack("<Q", valid_from))


A, B, C, D, E, H, K = (make_fiber(0, counter) for counter in range(1, 8))
Q, R, S, U, V, W = (make_fiber(1, counter) for counter in range(1, 7))
Y, Z = make_fiber(2, 1), make_fiber(2, 2, category=3)
FUTURE, OTHER_FUTURE, CALLBACK = 0x7000, 0x7100, 0x1234
SCHEDULER, EXTERNAL = 1, 3


def build_synthetic_rings() -> (
    list[tuple[tuple[int, int, int, int, int, int, int], list[bytes]]]
):
    """Five rings; the expectations of check_synthetic refer to their slots."""
    ring0 = [
        encode(1000, 0, "ThreadAttach", [100, 0, SCHEDULER], "Trace"),
        encode(1100, 0, "FiberRun", [A, 0]),
        encode(1150, 0, "FiberEnqueue", [B, 1, 1, 0]),
        encode(1160, 0, "IoEnqueue", [FUTURE, 0, 1, 5]),
        encode(1200, 0, "FiberSwitchOut", [A, CALLBACK]),
        encode(1210, 0, "DispatchPass", [1]),
        encode(1272, 0, "FiberRun", [E, 0]),
        encode(1275, 0, "FiberWakeWhileSuspending", [D]),
        encode(1280, 0, "FiberSwitchOut", [E, CALLBACK]),
        encode(1285, 0, "DispatchPass", [1]),
        encode(1300, 0, "IoEnqueue", [FUTURE, 0, 2, 6]),
        encode(1310, 0, "IoEnqueue", [FUTURE, 0, 3, 7]),
        encode(1320, 0, "Park", [0, 0, 2, 2]),
        encode(1330, 0, "Unpark", [0]),
        encode(1900, 0, "Park", [500, 0, 2, 0]),
    ]
    ring1 = [
        encode(1000, 1, "ThreadAttach", [101, 1, SCHEDULER], "Trace"),
        encode(1120, 1, "FiberRun", [C, 1]),
        encode(1170, 1, "FiberSwitchOut", [C, CALLBACK]),
        encode(1180, 1, "FiberRun", [B, 1]),
        encode(1190, 1, "FiberSwitchOut", [B, CALLBACK]),
        encode(1195, 1, "DispatchPass", [2]),
        encode(1250, 1, "IoComplete", [FUTURE, 0, 7]),
        encode(1260, 1, "FiberRun", [D, 1]),
        encode(1270, 1, "FiberSwitchOut", [D, CALLBACK]),
        encode(1290, 1, "FiberSuspendCancel", [D]),
        encode(1291, 1, "FiberEnqueue", [D, 1, 1, 0]),
        encode(1295, 1, "FiberRun", [D, 1]),
        encode(1296, 1, "FiberSwitchOut", [D, CALLBACK]),
        encode(1297, 1, "DispatchPass", [2]),
        encode(1400, 1, "IoComplete", [FUTURE, 0, 9]),
        encode(1405, 1, "IoEnqueue", [FUTURE, 1, 4, 8]),
        encode(1410, 1, "IoComplete", [OTHER_FUTURE, 0, 0]),
        encode(1420, 1, "IoComplete", [1024, D], "App"),
        encode(1450, 1, "FiberRun", [H, 1]),
        encode(1460, 1, "IoComplete", [5, H], "App"),
        encode(1550, 1, "IoComplete", [6, H], "App"),
        encode(1710, 1, "FiberRun", [K, 1]),
        encode(1720, 1, "FiberSwitchOut", [K, CALLBACK]),
        encode(1722, 1, "FiberRun", [Z, 1]),
        encode(1724, 1, "FiberSwitchOut", [Z, CALLBACK]),
        encode(1726, 1, "FiberRun", [Y, 1]),
        encode(1728, 1, "FiberSwitchOut", [Y, CALLBACK]),
        encode(1730, 1, "DispatchPass", [4]),
    ]
    ring2 = [
        encode(1000, 2, "ThreadAttach", [102, 2, SCHEDULER], "Trace"),
        encode(1950, 2, "FiberRun", [R, 2]),
        encode(2000, 2, "IoComplete", [1, R], "App"),
    ]
    bad_name = encode(1820, 3, "FiberName", [W, encode_text("broken")])[:1]
    ring3 = [
        encode(1000, 3, "ThreadAttach", [200, INVALID_PROCESSOR, EXTERNAL], "Trace"),
        encode(1001, 3, "FiberCreate", [A, 0x4000]),
        encode(1002, 3, "FiberName", [A, encode_text("alpha")]),
        encode(1455, 3, "FiberEnqueue", [Z, INVALID_PROCESSOR, 1, 1]),
        encode(1480, 3, "FiberEnqueue", [Y, INVALID_PROCESSOR, 1, 1]),
        encode(1800, 3, "ThreadAttach", [201, INVALID_PROCESSOR, EXTERNAL], "Trace"),
        encode(1810, 3, "FiberCreate", [W, 0x4100]),
        bad_name,
        encode(1830, 3, "FiberCreate", [V, 0x4200]),
        encode(1990, 3, "FiberEnqueue", [S, INVALID_PROCESSOR, 2, 1]),
        encode(2100, 3, "FiberEnqueue", [Q, INVALID_PROCESSOR, 2, 1]),
    ]
    # A wrapped ring: its first valid slot is a continuation, the previous owner's attach is lost.
    ring4 = [
        [struct.pack("<QQQQ", 0, 0xFFFF, 0, 0)],
        encode(900, 4, "FiberCreate", [U, 0x4300]),
        encode(1006, 4, "IoComplete", [2, U], "App"),
        encode(2190, 4, "ThreadAttach", [300, INVALID_PROCESSOR, EXTERNAL], "Trace"),
        encode(2200, 4, "FiberRun", [Q, INVALID_PROCESSOR]),
        encode(2210, 4, "FiberSwitchOut", [Q, CALLBACK]),
        encode(2220, 4, "FiberRun", [S, INVALID_PROCESSOR]),
        encode(2230, 4, "FiberSwitchOut", [S, CALLBACK]),
    ]

    def flatten(records: list[list[bytes]]) -> list[bytes]:
        return [slot for record in records for slot in record]

    slots0, slots1, slots2, slots3, slots4 = (
        flatten(ring) for ring in (ring0, ring1, ring2, ring3, ring4)
    )
    return [
        ((0, 64, 0, 100, 0, SCHEDULER, 0), slots0),
        ((0, 64, 0, 101, 1, SCHEDULER, 0), slots1),
        ((0, 64, 0, 102, 2, SCHEDULER, 0), slots2),
        ((0, 64, 6, 201, INVALID_PROCESSOR, EXTERNAL, 0), slots3),
        ((21, 8, 24, 300, INVALID_PROCESSOR, EXTERNAL, 21), slots4),
    ]


SYNTHETIC_SCHEMA_LINES = [
    f"mask 0 {ALL_GROUPS}",
    f"mask 1500 {ALL_GROUPS & ~(1 << FIBER_GROUP_BIT)}",
    f"mask 1700 {ALL_GROUPS}",
    "capture 950",
]


def find(dump: Dump, ring: int, slot: int) -> Record:
    return next(record for record in dump.rings[ring] if record.slot == slot)


def check_synthetic_decode(dump: Dump) -> None:
    check(
        dump.count_dropped_continuation() == 1,
        "a two-slot record with a bad second slot is dropped and counted",
    )
    check(
        [record.event.name for record in dump.rings[3][6:9]]
        == ["FiberCreate", "FiberCreate", "FiberEnqueue"],
        "decoding resumes at the slot after a dropped record",
    )
    check(
        dump.count_dropped_before_capture() == 1,
        "a record before the capture start is dropped",
    )
    check(
        len(dump.rings[4]) == 6,
        "a continuation slot at the start of a wrapped ring is skipped",
    )
    labels = [dump.epochs[record.epoch].get_label() for record in dump.rings[3]]
    check(
        labels == ["external200"] * 5 + ["external201"] * 5,
        f"a ring owned by two threads in turn splits at the second ThreadAttach ({labels})",
    )
    labels = [dump.epochs[record.epoch].get_label() for record in dump.rings[4]]
    check(
        labels == ["ring4?"] + ["external300"] * 5,
        f"records of an owner whose attach is lost have an unknown owner ({labels})",
    )
    eids = [record.eid for record in dump.records]
    cycles = [record.cycles for record in dump.records]
    check(
        eids == list(range(len(eids))) and cycles == sorted(cycles),
        "records are in time order",
    )
    enqueue = find(dump, 3, 4)
    target_arg = enqueue.event.args[enqueue.event.position["home"]]
    check(
        format_value(target_arg, enqueue.get("home")) == "-",
        "a cpu argument 1024 prints as none",
    )
    app = find(dump, 1, 17)
    bytes_arg = app.event.args[0]
    check(
        format_value(bytes_arg, app.get("bytes")) == "1024",
        "an application uint16_t 1024 prints as a number",
    )
    check(
        app.event.role == "",
        "an application event named IoComplete gets no scheduler role",
    )
    load_fiber_names(dump)
    check(format_fiber(A) == "0:1(alpha)", "a FiberName names the fiber")


def check_synthetic_facts(dump: Dump, facts: Facts) -> None:
    runs = {(run.record.buffer, run.record.slot): run for run in facts.runs}
    run_a, run_c, run_b, run_e = runs[(0, 1)], runs[(1, 1)], runs[(1, 3)], runs[(0, 6)]
    run_d1, run_d2, run_h, run_k = (
        runs[(1, 7)],
        runs[(1, 11)],
        runs[(1, 18)],
        runs[(1, 21)],
    )
    run_z, run_y, run_r = runs[(1, 23)], runs[(1, 25)], runs[(2, 1)]
    run_q, run_s = runs[(4, 25)], runs[(4, 27)]
    actor = facts.actor
    check(
        actor[find(dump, 0, 2).eid] is run_a,
        "an enqueue inside a run has that run as actor",
    )
    check(
        actor[find(dump, 1, 19).eid] is run_h,
        "an application event inside a run has that run as actor",
    )
    check(actor[find(dump, 1, 20).eid] is None, "no actor after FIBER was turned off")
    check(
        run_h.quality == "cut" and run_h.end is None,
        "a run across a FIBER-off period is cut",
    )
    check(
        run_r.quality == "right_open" and run_r.last.slot == 2,
        "a run the ring ends inside is right_open",
    )
    check(
        run_q.source == "external" and run_q.quality == "ok",
        "a run on an external ring",
    )

    waits = {wait.run.record.eid: wait for wait in facts.ready_waits}
    wait_b = waits[run_b.record.eid]
    check(
        wait_b.waker is run_a
        and wait_b.actor is run_a
        and wait_b.holder is run_c
        and wait_b.quality == "ok",
        "ready wait across rings: the enqueuing run wakes, the target CPU's run holds",
    )
    wait_d = waits[run_d2.record.eid]
    check(
        wait_d.waker is run_e
        and wait_d.actor is None
        and wait_d.wake is find(dump, 0, 7)
        and wait_d.holder is None,
        "a wake during the suspend callback names the waking run as waker",
    )
    wait_z, wait_y = waits[run_z.record.eid], waits[run_y.record.eid]
    check(wait_z.holder is run_h, "a cut run holds its CPU up to its last record")
    check(wait_y.holder is None, "a cut run does not hold its CPU past its last record")
    check(
        wait_z.quality == "cut" and wait_y.quality == "cut",
        "a ready wait across a FIBER-off period is cut",
    )
    check(
        waits[run_s.record.eid].holder is run_r,
        "a right-open run holds its CPU up to the ring's last record",
    )
    check(
        waits[run_q.record.eid].holder is None,
        "a right-open run does not hold its CPU past the ring's end",
    )

    passes = {(item.record.buffer, item.record.slot): item for item in facts.passes}
    check(
        [
            (key, item.quality, [member.fiber for member in item.members])
            for key, item in sorted(passes.items())
        ]
        == [
            ((0, 5), "ok", [A]),
            ((0, 9), "ok", [E]),
            ((1, 5), "ok", [C, B]),
            ((1, 13), "ok", [D, D]),
            ((1, 27), "cut", [H, K, Z, Y]),
        ],
        "dispatch passes have exactly their local runs; a pass across a FIBER-off period is cut",
    )
    check(
        run_a.pass_record is find(dump, 0, 5) and run_q.pass_record is None,
        "runs know their pass",
    )
    check(
        run_d1.pass_record is run_d2.pass_record is find(dump, 1, 13),
        "both runs of a pass share it",
    )
    check(
        run_k.pass_record is find(dump, 1, 27),
        "a run after the FIBER-off period joins the visible pass",
    )

    parks = [
        (park.record.slot, park.quality, park.end is not None) for park in facts.parks
    ]
    check(
        parks == [(12, "ok", True), (14, "right_open", False)],
        f"parks, the last one open ({parks})",
    )

    ios = [
        (op.enqueue.buffer, op.enqueue.slot, op.quality, op.complete)
        for op in facts.io_ops
    ]
    check(
        ios
        == [
            (0, 3, "ok", find(dump, 1, 6)),
            (0, 10, "ambiguous", None),
            (0, 11, "ok", find(dump, 1, 14)),
            (1, 15, "right_open", None),
        ],
        "IO pairs by (future, processor); a reused key closes the older enqueue as ambiguous",
    )
    check(facts.io_ops[0].actor is run_a, "an IO names the run that issued it")
    check(facts.io_unmatched == 1, "a completion without an open operation is counted")


def check_synthetic_readers(dump: Dump, facts: Facts, workdir: str) -> None:
    stats = compute_stats(dump, facts, Selection(dump, TraceParams()))
    check(
        any(line.startswith("runs matched to passes: 4 of 4 passes") for line in stats),
        "stats checks the complete passes and skips the cut one",
    )
    filtered = compute_stats(
        dump, facts, Selection(dump, TraceParams(event="DispatchPass"))
    )
    check(
        any(
            line.startswith("runs matched to passes: 4 of 4 passes")
            for line in filtered
        ),
        "a filter applies after the reconstruction",
    )
    cpu_filtered = compute_stats(dump, facts, Selection(dump, TraceParams(cpu=1)))
    check(
        any(
            line.startswith("runs matched to passes: 2 of 2 passes")
            for line in cpu_filtered
        ),
        "--cpu keeps the passes of one CPU",
    )

    perfetto_path = os.path.join(workdir, "synthetic.pftrace")
    with open(perfetto_path, "wb") as stream:
        _PerfettoExport(
            dump, facts, Selection(dump, TraceParams()), PerfettoWriter(stream)
        ).write()
    with open(perfetto_path, "rb") as stream:
        packets = list(read_packets(stream.read()))
    check(
        bool(packets) and all(fields.get(58) == 3 for fields in packets),
        "every Perfetto packet uses CLOCK_MONOTONIC",
    )

    index_path = os.path.join(workdir, "synthetic.sqlite")
    build_index(dump, index_path)
    check(
        not [name for name in os.listdir(workdir) if name.endswith(".tmp")],
        "the index replaces its output only when complete",
    )
    db = sqlite3.connect(index_path)
    check(
        db.execute(
            "SELECT quality, end_ns, outcome FROM park_interval ORDER BY park_eid DESC LIMIT 1"
        ).fetchone()
        == ("right_open", None, None),
        "the index keeps an open park with a NULL end and outcome",
    )
    check(
        db.execute("SELECT count(*) FROM io_op").fetchone() == (4,),
        "the index keeps every IO enqueue",
    )
    check(
        db.execute(
            "SELECT value FROM meta WHERE key = 'io_unmatched_completions'"
        ).fetchone()
        == ("1",),
        "the index counts the completions without an operation",
    )
    labels = db.execute(
        "SELECT v.fiber_label, f.label FROM ev_scheduler_fiber_enqueue v JOIN fiber f ON f.fiber_id = v.fiber"
    ).fetchall()
    check(
        all(left == right for left, right in labels),
        "typed views label fibers as the fiber table does",
    )
    check(("2:2/c3", "2:2/c3") in labels, "typed views keep the fiber category")
    check(
        db.execute(
            "SELECT count(DISTINCT epoch_id) FROM event WHERE ring_id = 3"
        ).fetchone()
        == (2,),
        "the index gives each record its ring owner",
    )
    check(
        db.execute(
            "SELECT waker_run_id, wake_eid IS NOT NULL, enqueue_actor_run_id FROM ready_wait WHERE run_id = ?",
            (find(dump, 1, 11).eid,),
        ).fetchone()
        == (find(dump, 0, 6).eid, 1, None),
        "the index stores the waker of a wake during the suspend callback",
    )
    for name, sql_text in db.execute("SELECT name, sql_text FROM recipe").fetchall():
        db.execute(sql_text, {"fiber": ""}).fetchall()
    check(True, "every stored query runs on the synthetic index")


def read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, offset


def read_packets(data: bytes) -> "list[dict[int, int]]":
    """The varint fields of each TracePacket of a Perfetto trace."""
    packets = []
    offset = 0
    while offset < len(data):
        _, offset = read_varint(data, offset)
        size, offset = read_varint(data, offset)
        packet = data[offset : offset + size]
        offset += size
        fields: dict[int, int] = {}
        inner = 0
        while inner < len(packet):
            key, inner = read_varint(packet, inner)
            if key & 7 == 0:
                fields[key >> 3], inner = read_varint(packet, inner)
            elif key & 7 == 1:
                inner += 8
            else:
                length, inner = read_varint(packet, inner)
                inner += length
        packets.append(fields)
    return packets


def check_robust_decoding(workdir: str) -> None:
    path = os.path.join(workdir, "bad.trace")
    rings = build_synthetic_rings()
    write_dump(path, rings, SYNTHETIC_SCHEMA_LINES)
    with open(path, "rb") as stream:
        data = stream.read()
    cases = {
        "truncated schema": data[: data.index(b"\nend\n")],
        "bad magic": b"SILKTRX\0" + data[8:],
        "truncated ring": data[:-20],
    }
    for name, content in cases.items():
        with open(path, "wb") as stream:
            stream.write(content)
        try:
            read_dump(path)
            check(False, f"a dump with a {name} is rejected")
        except ValueError as error:
            check(True, f"a dump with a {name} is rejected: {error}")

    old_path = os.path.join(workdir, "old.trace")
    write_dump(old_path, rings, [], cpu_type=False)
    dump = read_dump(old_path)
    enqueue = find(dump, 3, 4)
    check(
        enqueue.event.args[enqueue.event.position["home"]].type == "cpu",
        "a dump without the cpu type treats silk's 16-bit arguments as processor numbers",
    )
    app = find(dump, 1, 17)
    check(app.event.args[0].type == "uint", "but not an application's")
    facts = build_facts(dump)
    check(
        not facts.coverage.has_gaps and facts.runs[0].quality == "ok",
        "a dump without a mask history counts every group as on",
    )


def check_synthetic(workdir: str) -> None:
    os.makedirs(workdir, exist_ok=True)
    path = os.path.join(workdir, "synthetic.trace")
    write_dump(path, build_synthetic_rings(), SYNTHETIC_SCHEMA_LINES)
    dump = read_dump(path)
    check_synthetic_decode(dump)
    facts = build_facts(dump)
    check_synthetic_facts(dump, facts)
    check_synthetic_readers(dump, facts, workdir)
    check_robust_decoding(workdir)


#
# A traced simulator run.
#


def check_simulator(simulator: str, config: str, workdir: str) -> None:
    dump_path = os.path.join(workdir, "readout-test.trace")
    index_path = os.path.join(workdir, "readout-test.sqlite")
    run = subprocess.run(
        [
            simulator,
            "--config",
            config,
            "--duration",
            "300ms",
            "--warmup",
            "0s",
            "--trace-groups",
            "all",
            "--trace-out",
            dump_path,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        run.returncode == 0,
        f"traced simulator run exits 0 (stderr: {run.stderr[-300:]})",
    )

    dump = read_dump(dump_path)
    names = {record.event.name for record in dump.records}
    check(
        {"FiberCreate", "FiberEnqueue", "FiberRun", "FiberSwitchOut", "DispatchPass"}
        <= names,
        "dump has the fiber lifecycle events",
    )
    for ring in dump.rings:
        slots = [record.slot for record in ring]
        check(slots == sorted(slots), "every ring's records are in write order")
    check(
        dump.count_dropped_continuation() == 0,
        "no two-slot record has a bad second slot",
    )

    facts = build_facts(dump)
    stats = compute_stats(dump, facts, Selection(dump, TraceParams()))
    membership = [line for line in stats if line.startswith("runs matched to passes: ")]
    check(len(membership) == 1, "stats reports the dispatch pass membership check")
    words = membership[0].split("runs matched to passes: ")[1].replace(",", "").split()
    check(
        words[1] == "of" and int(words[2]) > 0 and words[0] == words[2],
        f"stats matches every run to its dispatch pass, at least one pass checked ({membership[0]})",
    )

    load_symbols(dump, simulator)
    load_fiber_names(dump)
    build_index(dump, index_path)
    db = sqlite3.connect(index_path)

    def scalar(query: str) -> int:
        (value,) = db.execute(query).fetchone()
        return int(value or 0)

    check(
        scalar("SELECT count(*) FROM event") == len(dump.records),
        "event table holds every record",
    )
    check(scalar("SELECT count(*) FROM fiber_run") > 0, "fiber_run has runs")
    check(
        scalar("SELECT count(*) FROM dispatch_pass WHERE quality = 'ok'") > 0
        and scalar(
            "SELECT count(*) FROM dispatch_pass WHERE quality NOT IN ('ok', 'left_open', 'cut')"
        )
        == 0,
        "every dispatch pass is complete, the first of a ring that lost older records, or cut by the mask change"
        " that enabled tracing",
    )
    check(
        scalar(
            "SELECT count(*) FROM dispatch_pass d WHERE quality = 'left_open' AND pass_id > "
            "(SELECT min(pass_id) FROM dispatch_pass x WHERE x.ring_id = d.ring_id)"
        )
        == 0,
        "only a ring's first pass may miss members",
    )
    check(
        scalar("SELECT count(*) FROM ready_wait WHERE wait_ns < 0") == 0,
        "no ready wait is negative",
    )
    check(
        scalar(
            "SELECT count(*) FROM fiber_run WHERE (quality = 'ok') <> (end_ns IS NOT NULL)"
        )
        == 0,
        "exactly the complete runs have an end",
    )
    check(
        scalar("SELECT count(*) FROM fiber WHERE entry_name IS NOT NULL") > 0,
        "fibers are named by their entry function",
    )
    check(
        scalar("SELECT count(*) FROM ready_wait WHERE holder_run_id IS NOT NULL") > 0,
        "ready waits name the run they waited behind",
    )
    check(
        scalar(
            "SELECT count(*) FROM event e LEFT JOIN ring_epoch p USING(epoch_id) WHERE p.epoch_id IS NULL"
        )
        == 0,
        "every record has a ring owner",
    )
    check(
        scalar("SELECT count(*) FROM event_type") == len(dump.events),
        "event_type holds the dump's schema",
    )
    for (view,) in db.execute("SELECT view FROM event_type").fetchall():
        db.execute(f'SELECT * FROM "{view}" LIMIT 1').fetchall()
    check(True, "every typed event view is queryable")
    for name, sql_text in db.execute("SELECT name, sql_text FROM recipe").fetchall():
        db.execute(sql_text, {"fiber": ""}).fetchall()
        check(True, f"stored query {name} runs")


def main() -> None:
    if sys.argv[1:2] == ["--synthetic-only"]:
        check_synthetic(sys.argv[2] if len(sys.argv) > 2 else "build/tmp/trace-readout")
        return
    simulator, config, workdir = sys.argv[1:4]
    check_synthetic(workdir)
    check_simulator(simulator, config, workdir)


if __name__ == "__main__":
    main()
