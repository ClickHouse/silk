"""ctest trace-readout-py: check the decoder, the facts, stats, Perfetto and the SQLite index.

Usage, from the source root:
    trace_readout_test.py SIMULATOR CONFIG WORKDIR    a synthetic dump, then a short traced simulator run
    trace_readout_test.py --synthetic-only [WORKDIR]  the synthetic dump only (default WORKDIR build/tmp/trace-readout)
"""

import contextlib
import io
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
    _get_fiber_states,
)
from ci.commands.trace_facts import Facts, Selection, build_facts  # noqa: E402
from ci.commands.trace_index import (  # noqa: E402
    build_index,
    cmd_trace_report,
    cmd_trace_schema,
)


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
                    ("started", CPU, 1, 8, 16, ""),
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
    # A second provider named Scheduler on an application page, whose FiberRun has the same signature.
    (
        "Impostor",
        0x3000,
        [(40, "IMPOSTOR")],
        [
            (
                "FiberRun",
                40,
                1,
                [("fiber", FIBER, 1, 0, 64, ""), ("queue", CPU, 0, 0, 16, "")],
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
            ),
            # Names whose views would collide.
            ("foo", 32, 1, []),
            ("foo_4099", 32, 1, []),
            ("Foo", 32, 1, []),
            # Argument names of event columns, an enum without names, a text part named by digits.
            (
                "Collide",
                32,
                1,
                [
                    ("eid", UINT, 0, 0, 16, ""),
                    ("cpu", UINT, 0, 16, 16, ""),
                    ("mode", ENUM, 1, 0, 8, ""),
                    ("0", TEXT, 2, 0, 64, ""),
                    ("who", ENUM, 1, 8, 8, "NONE,O'Brien"),
                ],
            ),
        ],
    ),
]

# The provider name a SCHEMA entry writes to the dump, where it differs from the entry's key.
DUMP_PROVIDER_NAMES = {"Impostor": "Scheduler"}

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
    dump_anchor_ns: int = 3000,
) -> None:
    """rings: ((first slot, capacity, owner start, thread id, processor, kind, valid from), slots)."""
    lines = []
    for provider, base, groups, events in SCHEMA:
        lines.append(
            f"provider {DUMP_PROVIDER_NAMES.get(provider, provider)} {base} {len(events)}"
        )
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
        out.write(struct.pack("<QQQ QQQ Q", 0, 0, 0, 3000, dump_anchor_ns, 0, 0))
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


A, B, C, D, E, H = (make_fiber(0, counter) for counter in range(1, 7))
Q, R, S, U, V, W, N, G, T, P, M = (make_fiber(1, counter) for counter in range(1, 12))
Y, Z, N2 = make_fiber(2, 1), make_fiber(2, 2, category=3), make_fiber(2, 3)
FUTURE, OTHER_FUTURE, SECOND_FUTURE, CALLBACK = 0x7000, 0x7100, 0x7200, 0x1234
UNKNOWN_EVENT_ID = 0x2222
SCHEDULER, EXTERNAL = 1, 3


def build_synthetic_rings() -> (
    list[tuple[tuple[int, int, int, int, int, int, int], list[bytes]]]
):
    """Six rings; the expectations of check_synthetic refer to their slots."""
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
        encode(1710, 1, "FiberRun", [E, 1]),
        encode(1720, 1, "FiberSwitchOut", [E, CALLBACK]),
        encode(1722, 1, "FiberRun", [Z, 1]),
        encode(1724, 1, "FiberSwitchOut", [Z, CALLBACK]),
        encode(1726, 1, "FiberRun", [Y, 1]),
        encode(1728, 1, "FiberSwitchOut", [Y, CALLBACK]),
        encode(1730, 1, "DispatchPass", [4]),
        encode(1880, 1, "FiberRun", [G, 1]),
        encode(1885, 1, "FiberSwitchOut", [G, CALLBACK]),
    ]
    # A VOTE grow with its verdict at the same TSC, then one without; FiberSwitchOut is switched off
    # during the run of N.
    ring2 = [
        encode(1000, 2, "ThreadAttach", [102, 2, SCHEDULER], "Trace"),
        encode(1004, 2, "IoEnqueue", [SECOND_FUTURE, 2, 1, 9]),
        encode(1010, 2, "WindowVerdict", [0, 2, 1, 0, 0, 3, 0, 1, 3]),
        encode(1010, 2, "Grow", [2, 2, 0]),
        encode(1020, 2, "Grow", [3, 2, 0]),
        encode(1030, 2, "IoComplete", [SECOND_FUTURE, 2, 0]),
        encode(1840, 2, "FiberRun", [N, 2]),
        encode(1855, 2, "FiberEnqueue", [G, 1, 1, 0]),
        encode(1860, 2, "FiberSwitchOut", [N, CALLBACK]),
        encode(1900, 2, "FiberRun", [N2, 2]),
        encode(1910, 2, "FiberSwitchOut", [N2, CALLBACK]),
        encode(1950, 2, "FiberRun", [R, 2]),
        encode(2000, 2, "IoComplete", [1, R], "App"),
        [struct.pack("<QQQQ", 2001, 2 << 16 | UNKNOWN_EVENT_ID, 0, 0)],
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
        encode(1950, 3, "FiberEnqueue", [T, INVALID_PROCESSOR, 2, 1]),
        encode(1990, 3, "FiberEnqueue", [S, INVALID_PROCESSOR, 2, 1]),
        encode(2100, 3, "FiberEnqueue", [Q, INVALID_PROCESSOR, 2, 1]),
        encode(2250, 3, "FiberEnqueue", [P, INVALID_PROCESSOR, 2, 1]),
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
        encode(2240, 4, "FiberRun", [T, INVALID_PROCESSOR]),
        encode(2245, 4, "FiberSwitchOut", [T, CALLBACK]),
        encode(2250, 4, "FiberRun", [P, INVALID_PROCESSOR]),
        encode(2255, 4, "FiberSwitchOut", [P, CALLBACK]),
        encode(2260, 4, "FiberRun", [5], "Impostor"),
        encode(2261, 4, "IoComplete", [3, P], "App"),
        encode(2490, 4, "FiberRun", [M, INVALID_PROCESSOR]),
        encode(2600, 4, "IoComplete", [4, M], "App"),
    ]
    # A free ring whose only attach precedes the capture start.
    ring5 = [
        encode(920, 5, "ThreadAttach", [400, INVALID_PROCESSOR, EXTERNAL], "Trace"),
        encode(1003, 5, "IoComplete", [7, A], "App"),
        encode(1004, 5, "Collide", [7, 9, 2, encode_text("x"), 1], "App"),
    ]

    def flatten(records: list[list[bytes]]) -> list[bytes]:
        return [slot for record in records for slot in record]

    slots0, slots1, slots2, slots3, slots4, slots5 = (
        flatten(ring) for ring in (ring0, ring1, ring2, ring3, ring4, ring5)
    )
    return [
        ((0, 64, 0, 100, 0, SCHEDULER, 0), slots0),
        ((0, 64, 0, 101, 1, SCHEDULER, 0), slots1),
        ((0, 64, 0, 102, 2, SCHEDULER, 0), slots2),
        ((0, 64, 6, 201, INVALID_PROCESSOR, EXTERNAL, 0), slots3),
        ((21, 16, 24, 300, INVALID_PROCESSOR, EXTERNAL, 21), slots4),
        ((0, 64, 0, 0, INVALID_PROCESSOR, 0, 0), slots5),
    ]


SWITCH_OUT_ID = EVENTS[("Scheduler", "FiberSwitchOut")][0]
STEAL_ID = EVENTS[("Scheduler", "FiberSteal")][0]
SYNTHETIC_SCHEMA_LINES = [
    f"disabled {STEAL_ID}",
    f"mask 0 {ALL_GROUPS}",
    f"mask 1500 {ALL_GROUPS & ~(1 << FIBER_GROUP_BIT)}",
    f"mask 1700 {ALL_GROUPS}",
    f"switch 1850 {SWITCH_OUT_ID} 0",
    f"switch 1870 {SWITCH_OUT_ID} 1",
    f"switch 2300 {STEAL_ID} 0",
    "snapshot 2500",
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
        dump.count_dropped_before_capture() == 2,
        "the records before the capture start are dropped",
    )
    check(
        len(dump.rings[4]) == 14,
        "a continuation slot at the start of a wrapped ring is skipped",
    )
    labels = [dump.epochs[record.epoch].get_label() for record in dump.rings[3]]
    check(
        labels == ["external200"] * 5 + ["external201"] * 7,
        f"a ring owned by two threads in turn splits at the second ThreadAttach ({labels})",
    )
    labels = [dump.epochs[record.epoch].get_label() for record in dump.rings[4]]
    check(
        labels == ["ring4?"] + ["external300"] * 13,
        f"records of an owner whose attach is lost have an unknown owner ({labels})",
    )
    label = dump.epochs[dump.rings[5][0].epoch].get_label()
    check(
        label == "external400",
        f"an attach before the capture start tells the owner ({label})",
    )
    links = [
        (dump.records[epoch.attach_eid], epoch)
        for epoch in dump.epochs
        if epoch.attach_eid is not None
    ]
    check(
        [(epoch.ring, epoch.first_slot) for _, epoch in links]
        == [(0, 0), (1, 0), (2, 0), (3, 0), (3, 6), (4, 24)]
        and all(
            attach.event.role == "ThreadAttach"
            and attach.buffer == epoch.ring
            and attach.slot == epoch.first_slot
            for attach, epoch in links
        ),
        "each epoch links its own ThreadAttach record by eid",
    )
    unknown = find(dump, 2, 14)
    check(
        unknown.event.id == UNKNOWN_EVENT_ID
        and unknown.event.name == f"unknown({UNKNOWN_EVENT_ID})"
        and dump.unknown_records == 1,
        "a record of an id missing from the schema keeps its id",
    )
    check(
        find(dump, 4, 33).event.role == "",
        "a second provider named Scheduler gets no role for an event with other argument types",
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
    run_d1, run_d2, run_h, run_e2 = (
        runs[(1, 7)],
        runs[(1, 11)],
        runs[(1, 18)],
        runs[(1, 21)],
    )
    run_z, run_y, run_r, run_n = (
        runs[(1, 23)],
        runs[(1, 25)],
        runs[(2, 12)],
        runs[(2, 7)],
    )
    run_q, run_s, run_t, run_p = (
        runs[(4, 25)],
        runs[(4, 27)],
        runs[(4, 29)],
        runs[(4, 31)],
    )
    run_g, run_m = runs[(1, 28)], runs[(4, 35)]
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
        run_r.quality == "cut" and run_r.last.slot == 14,
        "a run the ring ends inside is cut when records follow the snapshot",
    )
    check(
        run_s.source == "external" and run_s.quality == "ok",
        "a run on an external ring",
    )
    check(
        run_q.quality == "cut",
        "a run before its ring's first FiberSwitchOut after the switch turned it on is cut",
    )

    waits = {wait.run.record.eid: wait for wait in facts.ready_waits}
    wait_b = waits[run_b.record.eid]
    wait_q = waits[run_q.record.eid]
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
            ((1, 27), "cut", [H, Z, Y]),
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
        run_z.pass_record is find(dump, 1, 27),
        "a run after the FIBER-off period joins the visible pass",
    )
    check(
        run_e2.source == "unknown" and run_e2.pass_record is None,
        "a run right after a time FiberSteal was not recorded has an unknown source and no pass",
    )

    parks = [
        (park.record.slot, park.quality, park.end is not None) for park in facts.parks
    ]
    check(
        parks == [(12, "ok", True), (14, "cut", False)],
        f"parks, the last one open ({parks})",
    )

    ios = [
        (op.enqueue.buffer, op.enqueue.slot, op.quality, op.complete)
        for op in facts.io_ops
    ]
    check(
        ios
        == [
            (2, 1, "ambiguous", find(dump, 2, 6)),
            (0, 3, "ok", find(dump, 1, 6)),
            (0, 10, "ambiguous", None),
            (0, 11, "ok", find(dump, 1, 14)),
            (1, 15, "cut", None),
        ],
        "IO pairs by (future, processor); a reused key closes the older enqueue as ambiguous",
    )
    check(facts.io_ops[1].actor is run_a, "an IO names the run that issued it")
    check(
        facts.io_ops[0].quality == "ambiguous"
        and facts.complete_from == facts.io_complete_from == 1006,
        "a wrapped ring without IO records still bounds the IO pairs: its lost prefix may have held one",
    )
    check(
        run_n.quality == "cut" and run_n.end is None,
        "a run is cut when FiberSwitchOut is switched off during it",
    )
    wait_g = waits[run_g.record.eid]
    check(
        wait_g.waker is None
        and wait_g.waker_quality == "unknown"
        and wait_g.quality == "ambiguous",
        "an enqueue after the cut gets no waker, the waker is unknown, and the wait is ambiguous: ring 4 "
        "shows no FIBER record between FIBER turning on and the run, so it may have dropped one",
    )
    check(
        facts.actor[find(dump, 4, 36).eid] is None and run_m.quality == "cut",
        "a run is cut at the snapshot; later records have no actor",
    )
    wait_t, wait_p = waits[run_t.record.eid], waits[run_p.record.eid]
    check(
        wait_t.holder is None and wait_t.holder_quality == "ambiguous",
        "an enqueue at the TSC of a run start on the target CPU has an ambiguous holder",
    )
    check(
        wait_p.quality == "ambiguous",
        "a ready wait whose enqueue and run have the same TSC in different rings is ambiguous",
    )
    check(
        waits[run_q.record.eid].holder_quality == "unknown"
        and wait_b.holder_quality == "ok",
        "a holder past the target ring's last record is unknown",
    )
    check(
        all(run.queue_length is None for run in facts.runs),
        "queue lengths are unknown in a dump where a ring lost records",
    )
    check(
        [run.migrated for run in (run_e, run_e2, run_b)] == [False, True, False],
        "a run on another CPU than the fiber's previous run is a migration",
    )
    check(
        facts.coverage.event_off[STEAL_ID] == ([2300], [1 << 64]),
        "an event switched off later and disabled at the dump is off from the switch on",
    )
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
    check(
        any(
            line.startswith("fibers: ") and " 1 runs on another CPU" in line
            for line in cpu_filtered
        ),
        "--cpu counts a run that arrived from another CPU",
    )
    check(
        any(line.startswith("lost history: ") for line in stats),
        "stats reports the time before which a ring lost records",
    )
    states = _get_fiber_states(dump, facts, Selection(dump, TraceParams()))
    ready = [
        (state.start_ns, state.end_ns) for state in states[Z] if state.name == "ready"
    ]
    check(
        ready == [(1455, 1500)],
        f"a ready state across a FIBER-off period ends where FIBER turned off ({ready})",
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
    with open(perfetto_path, "rb") as stream:
        perfetto_data = stream.read()
    check(
        b"outcome" in perfetto_data,
        "the end of a park slice carries the Unpark outcome",
    )
    last_ns: dict[str, int] = {}
    backward = 0
    for track, ns, _, _ in read_slices(perfetto_data):
        backward += ns < last_ns.get(track, ns)
        last_ns[track] = ns
    check(backward == 0, "every Perfetto track's packets are in time order")
    cpu0_states = _get_fiber_states(dump, facts, Selection(dump, TraceParams(cpu=0)))
    check(
        all(item.name != "running cpu1" for item in cpu0_states.get(E, [])),
        "--cpu draws the states of the runs on that CPU only",
    )
    enqueue_states = _get_fiber_states(
        dump, facts, Selection(dump, TraceParams(event="FiberEnqueue"))
    )
    names = {item.name for items in enqueue_states.values() for item in items}
    check(
        "ready" in names and not any(name.startswith("running") for name in names),
        f"--event FiberEnqueue draws ready states and no running states ({sorted(names)})",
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
        == ("cut", None, None),
        "the index keeps an open park with a NULL end and outcome",
    )
    check(
        db.execute("SELECT count(*) FROM io_op").fetchone() == (5,),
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
    check(
        db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        == ("5",)
        and db.execute(
            "SELECT count(*) FROM doc WHERE object = 'verdict_link'"
        ).fetchone()
        == (3,),
        "the index has schema version 5 and documents verdict_link",
    )
    check(
        db.execute(
            "SELECT count(DISTINCT view) FROM event_type WHERE provider = 'App'"
        ).fetchone()
        == (5,),
        "event names whose views would collide get distinct views",
    )
    check(
        db.execute(
            "SELECT DISTINCT started FROM width_change WHERE change = 'grow'"
        ).fetchall()
        == [(0,)],
        "width_change carries the processor a grow started",
    )
    verdicts = db.execute(
        "SELECT verdict_eid FROM width_change WHERE change = 'grow' ORDER BY ts_ns"
    ).fetchall()
    check(
        verdicts == [(find(dump, 2, 2).eid,), (None,)],
        f"a VOTE grow links only the verdict with its own TSC ({verdicts})",
    )
    check(
        db.execute(
            "SELECT p.ring_id = e.ring_id AND p.first_slot = e.slot AND t.name = 'ThreadAttach' "
            "FROM ring_epoch p JOIN event e ON e.eid = p.attach_eid JOIN event_type t USING(type_id)"
        ).fetchall()
        == [(1,)] * 6,
        "every ring_epoch.attach_eid joins its ThreadAttach record",
    )
    check(
        db.execute(
            "SELECT name, view FROM event_type WHERE type_id = ?", (UNKNOWN_EVENT_ID,)
        ).fetchone()
        == (f"unknown({UNKNOWN_EVENT_ID})", None),
        "the index keeps the id of a record missing from the schema",
    )
    check(
        db.execute(
            "SELECT count(*) FROM event_type WHERE view LIKE 'ev_scheduler_fiber_run%'"
        ).fetchone()
        == (2,),
        "two providers named Scheduler get distinct views",
    )
    check(
        db.execute(
            "SELECT holder_quality, waker_quality FROM ready_wait WHERE run_id = ?",
            (find(dump, 1, 28).eid,),
        ).fetchone()
        == ("unknown", "unknown"),
        "the index stores the holder and waker quality",
    )
    collide = db.execute(
        'SELECT eid, cpu, arg_eid, arg_cpu, mode, "0", who FROM ev_app_collide'
    ).fetchall()
    check(
        collide == [(find(dump, 5, 2).eid, 5, 7, 9, 2, "x", "O'Brien")],
        f"arguments named like event columns get the arg_ prefix; an enum without names and a text named by "
        f"digits are plain columns; an enum label with a quote is escaped ({collide})",
    )
    measured = db.execute(
        "SELECT count(*), sum(suspended_ns < 0), count(suspended_run_id) FROM ready_wait"
    ).fetchone()
    check(
        measured[0] > 0 and measured[1] == 0 and measured[2] > 0,
        f"ready waits carry the suspension the facts pair with them ({measured})",
    )
    odd_path = os.path.join(workdir, "odd?name#%.sqlite")
    build_index(dump, odd_path)
    with contextlib.redirect_stdout(io.StringIO()):
        cmd_trace_schema(odd_path, "fiber_run")
    check(True, "an index path with ?, # and % opens read-only")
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


def read_fields(data: bytes) -> dict[int, list[int | bytes]]:
    """The fields of one protobuf message: varints as int, length-delimited fields as bytes."""
    fields: dict[int, list[int | bytes]] = {}
    offset = 0
    while offset < len(data):
        key, offset = read_varint(data, offset)
        value: int | bytes
        if key & 7 == 0:
            value, offset = read_varint(data, offset)
        elif key & 7 == 1:
            value = int.from_bytes(data[offset : offset + 8], "little")
            offset += 8
        else:
            length, offset = read_varint(data, offset)
            value = data[offset : offset + length]
            offset += length
        fields.setdefault(key >> 3, []).append(value)
    return fields


def read_slices(data: bytes) -> list[tuple[str, int, int, str]]:
    """(track name, timestamp, event type, event name) of each track event of a Perfetto trace."""
    tracks: dict[int, str] = {}
    events: list[tuple[int, int, int, str]] = []
    for packet in read_fields(data).get(1, []):
        assert isinstance(packet, bytes)
        fields = read_fields(packet)
        for descriptor in fields.get(60, []):
            assert isinstance(descriptor, bytes)
            items = read_fields(descriptor)
            uuid, name = items[1][0], items[2][0]
            assert isinstance(uuid, int) and isinstance(name, bytes)
            tracks[uuid] = name.decode()
        for body in fields.get(11, []):
            assert isinstance(body, bytes)
            items = read_fields(body)
            timestamp = fields[8][0]
            kind, track = items[9][0], items[11][0]
            raw_name = items.get(23, [b""])[0]
            assert isinstance(timestamp, int) and isinstance(kind, int)
            assert isinstance(track, int) and isinstance(raw_name, bytes)
            events.append((track, timestamp, kind, raw_name.decode()))
    return [(tracks.get(track, ""), ts, kind, name) for track, ts, kind, name in events]


def check_perfetto_window(dump: Dump, facts: Facts, workdir: str) -> None:
    path = os.path.join(workdir, "window.pftrace")
    selection = Selection(dump, TraceParams(begin=0.28, end=0.29))
    with open(path, "wb") as stream:
        _PerfettoExport(dump, facts, selection, PerfettoWriter(stream)).write()
    with open(path, "rb") as stream:
        slices = read_slices(stream.read())
    suspended = [
        (ts, kind)
        for track, ts, kind, name in slices
        if track == f"fiber {format_fiber(D)}" and (name == "suspended" or kind == 2)
    ]
    check(
        suspended == [(1280, 1), (1290, 2)],
        f"a state slice overlapping the --begin / --end window is clipped to it ({suspended})",
    )


# Fibers of the attribution dump.
F1, Q1, J, W1, K1, T1, O1, Q2, X1, P2, T2, V2, S2, L0, L1 = (
    make_fiber(3, counter) for counter in range(1, 16)
)
PROXY_KIND = 4
FUTURE7, FUTURE8, FUTURE9 = 0x7700, 0x7800, 0x7900
RUN_ID = EVENTS[("Scheduler", "FiberRun")][0]


def build_attribution_rings() -> (
    list[tuple[tuple[int, int, int, int, int, int, int], list[bytes]]]
):
    """Rings for the attribution cases: FiberRun off while a run starts on cpu0, a cancel that outlives
    its suspension, a cancel without its wake, equal-TSC pairs with the end on the lower ring, a wrapped
    ring without its first records (build_wrapped_ring adds it), and VOTE grows with a contradictory verdict.
    """
    ring0 = [
        encode(1000, 0, "ThreadAttach", [10, 0, SCHEDULER], "Trace"),
        encode(1100, 0, "FiberRun", [F1, 0]),
        encode(1200, 0, "FiberSwitchOut", [F1, CALLBACK]),
        encode(1600, 0, "FiberSwitchOut", [W1 + 100, CALLBACK]),
        encode(1700, 0, "FiberRun", [W1, 0]),
        encode(1710, 0, "FiberWakeWhileSuspending", [J]),
        encode(1720, 0, "FiberSwitchOut", [W1, CALLBACK]),
        encode(3460, 0, "FiberRun", [L0, 0]),
        encode(3470, 0, "FiberSwitchOut", [L0, CALLBACK]),
    ]
    ring1 = [
        encode(1000, 1, "ThreadAttach", [11, 1, SCHEDULER], "Trace"),
        encode(1400, 1, "FiberEnqueue", [Q1, 0, 0, 0]),
        encode(1600, 1, "FiberEnqueue", [Q2, 0, 0, 0]),
        encode(1650, 1, "FiberRun", [J, 1]),
        encode(1700, 1, "FiberSwitchOut", [J, CALLBACK]),
        encode(1715, 1, "FiberSuspendCancel", [J]),
        encode(1730, 1, "FiberRun", [J, 1]),
        encode(1740, 1, "FiberSwitchOut", [J, CALLBACK]),
        encode(1800, 1, "FiberRun", [Q1, 1]),
        encode(1810, 1, "FiberSwitchOut", [Q1, CALLBACK]),
        encode(1900, 1, "FiberEnqueue", [J, 1, 1, 0]),
        encode(2100, 1, "FiberRun", [J, 1]),
        encode(2110, 1, "FiberSwitchOut", [J, CALLBACK]),
        encode(2200, 1, "FiberRun", [K1, 1]),
        encode(2210, 1, "FiberSwitchOut", [K1, CALLBACK]),
        encode(2220, 1, "FiberSuspendCancel", [K1]),
        encode(2221, 1, "FiberEnqueue", [K1, 1, 1, 0]),
        encode(2230, 1, "FiberRun", [K1, 1]),
        encode(2240, 1, "FiberSwitchOut", [K1, CALLBACK]),
        encode(2250, 1, "FiberRun", [Q2, 1]),
        encode(2255, 1, "FiberSwitchOut", [Q2, CALLBACK]),
        encode(2300, 1, "FiberRun", [X1, 1]),
        encode(2310, 1, "FiberSwitchOut", [X1, CALLBACK]),
        encode(2350, 1, "FiberEnqueue", [X1, 1, 1, 0]),
        encode(3460, 1, "FiberRun", [L1, 1]),
        encode(3470, 1, "FiberSwitchOut", [L1, CALLBACK]),
    ]
    ring2 = [
        encode(1000, 2, "ThreadAttach", [12, 2, SCHEDULER], "Trace"),
        encode(3000, 2, "FiberRun", [T1, 2]),
        encode(3010, 2, "FiberSwitchOut", [T1, CALLBACK]),
        encode(3020, 2, "IoComplete", [FUTURE9, 2, 0]),
        encode(3100, 2, "Grow", [2, 2, 0]),
        encode(3100, 2, "WindowVerdict", [0, 2, 1, 0, 0, 3, 0, 1, 3]),
        encode(3200, 2, "WindowVerdict", [0, 4, 1, 0, 0, 3, 0, 1, 5]),
        encode(3200, 2, "Grow", [4, 2, 0]),
        encode(3200, 2, "Grow", [4, 2, 0]),
        encode(3300, 2, "FiberRun", [T2, 2]),
        encode(3310, 2, "FiberSwitchOut", [T2, CALLBACK]),
        encode(3320, 2, "FiberRun", [V2, 2]),
        encode(3330, 2, "FiberSwitchOut", [V2, CALLBACK]),
        encode(3500, 2, "FiberRun", [V2, 2]),
        encode(3510, 2, "FiberSwitchOut", [V2, CALLBACK]),
        encode(3600, 2, "FiberRun", [S2, 2]),
        encode(3610, 2, "FiberSwitchOut", [S2, CALLBACK]),
    ]
    ring3 = [
        encode(1000, 3, "ThreadAttach", [13, INVALID_PROCESSOR, EXTERNAL], "Trace"),
        encode(3000, 3, "FiberEnqueue", [T1, INVALID_PROCESSOR, 2, 1]),
        encode(3020, 3, "IoEnqueue", [FUTURE9, 2, 1, 3]),
        encode(3300, 3, "IoComplete", [FUTURE7, 3, 0]),
        encode(3300, 3, "FiberEnqueue", [T2, INVALID_PROCESSOR, 2, 1]),
        encode(3350, 3, "FiberEnqueue", [V2, INVALID_PROCESSOR, 2, 1]),
        encode(3550, 3, "FiberEnqueue", [S2, INVALID_PROCESSOR, INVALID_PROCESSOR, 2]),
        encode(3700, 3, "IoEnqueue", [FUTURE8, 3, 1, 4]),
        encode(3800, 3, "IoComplete", [FUTURE8, 3, 0]),
        encode(4500, 3, "FiberEnqueue", [O1, INVALID_PROCESSOR, 2, 1]),
        encode(
            4600,
            3,
            "FiberEnqueue",
            [P2, INVALID_PROCESSOR, INVALID_PROCESSOR, PROXY_KIND],
        ),
    ]

    def flatten(records: list[list[bytes]]) -> list[bytes]:
        return [slot for record in records for slot in record]

    return [
        ((0, 64, 0, 10, 0, SCHEDULER, 0), flatten(ring0)),
        ((0, 64, 0, 11, 1, SCHEDULER, 0), flatten(ring1)),
        ((0, 64, 0, 12, 2, SCHEDULER, 0), flatten(ring2)),
        ((0, 64, 0, 13, INVALID_PROCESSOR, EXTERNAL, 0), flatten(ring3)),
    ]


def build_wrapped_ring() -> (
    tuple[tuple[int, int, int, int, int, int, int], list[bytes]]
):
    """A wrapped scheduler ring: the first retained record is stamped 3500, a later one steps back by 400,
    and two runs come after."""
    records = [
        encode(3500, 4, "IoComplete", [1, F1], "App"),
        encode(4000, 4, "IoComplete", [FUTURE7, 4, 0]),
        encode(3600, 4, "IoComplete", [3, F1], "App"),
        encode(4100, 4, "IoComplete", [4, F1], "App"),
        encode(4200, 4, "FiberRun", [F1, 4]),
        encode(4210, 4, "FiberSwitchOut", [F1, CALLBACK]),
        encode(4300, 4, "FiberRun", [F1, 4]),
        encode(4310, 4, "FiberSwitchOut", [F1, CALLBACK]),
    ]
    return (
        (10, 8, 0, 14, 4, SCHEDULER, 10),
        [slot for record in records for slot in record],
    )


def check_attribution(workdir: str) -> None:
    path = os.path.join(workdir, "attribution.trace")
    lines = [
        f"mask 0 {ALL_GROUPS}",
        f"switch 1300 {RUN_ID} 0",
        f"switch 1500 {RUN_ID} 1",
        f"switch 3400 {RUN_ID} 0",
        f"switch 3450 {RUN_ID} 1",
        "snapshot 5000",
    ]
    write_dump(path, build_attribution_rings() + [build_wrapped_ring()], lines)
    wrapped_dump = read_dump(path)
    wrapped = build_facts(wrapped_dump)
    io = {(op.enqueue.buffer, op.enqueue.slot): op for op in wrapped.io_ops}
    check(
        wrapped.io_complete_from == wrapped.complete_from == 3900
        and io[(3, 7)].quality == "ambiguous",
        f"a wrapped ring of application records bounds every kind of pair, widened by its backward step "
        f"({wrapped.complete_from})",
    )
    write_dump(path, build_attribution_rings(), lines)
    dump = read_dump(path)
    facts = build_facts(dump)
    waits = {
        (wait.run.record.buffer, wait.run.record.slot): wait
        for wait in facts.ready_waits
    }
    runs = {(run.record.buffer, run.record.slot): run for run in facts.runs}
    check(
        waits[(1, 8)].holder is None and waits[(1, 8)].holder_quality == "unknown",
        "an enqueue while the target CPU runs a run it did not record has an unknown holder",
    )
    wait_j = waits[(1, 11)]
    check(
        wait_j.wake is None and wait_j.waker is None and wait_j.waker_quality == "ok",
        "a cancel expires at the run of its fiber: a later ordinary enqueue does not inherit its wake",
    )
    check(
        waits[(1, 17)].waker_quality == "unknown",
        "a cancelled suspension without its wake has an unknown waker",
    )
    check(
        waits[(2, 1)].quality == "ambiguous",
        "an equal-TSC enqueue on a higher ring pairs with the run as ambiguous",
    )
    io = {(op.enqueue.buffer, op.enqueue.slot): op for op in facts.io_ops}
    check(
        io[(3, 2)].complete is not None and io[(3, 2)].quality == "ambiguous",
        "an equal-TSC IO completion on a lower ring pairs as ambiguous",
    )
    states = _get_fiber_states(dump, facts, Selection(dump, TraceParams()))
    ready = [
        (item.start_ns, item.end_ns) for item in states[O1] if item.name == "ready"
    ]
    check(
        ready == [(4500, 5000)],
        f"a fiber still queued at the end of the dump is ready up to the snapshot ({ready})",
    )
    check(
        runs[(0, 4)].source == "unknown" and runs[(0, 4)].pass_record is None,
        "the first run after a gap has an unknown source: its FiberSteal may be in the gap",
    )
    wrapped_runs = [run for run in wrapped.runs if run.record.buffer == 4]
    check(
        [run.source for run in wrapped_runs] == ["unknown", "local"]
        and wrapped_runs[0].pass_record is None,
        f"the first run of a wrapped ring has an unknown source and no pass "
        f"({[run.source for run in wrapped_runs]})",
    )
    check(
        wrapped.coverage.has_gap("run", 3100, 3100, ((4, "run"),))
        and not wrapped.coverage.has_gap("run", 3100, 3100, ((0, "run"),)),
        "before an OFF change, a ring is unknown for its largest backward TSC step",
    )
    check(
        waits[(1, 19)].holder is None and waits[(1, 19)].holder_quality == "unknown",
        "an enqueue before the target ring's first FiberRun after FiberRun turned on has an unknown holder",
    )
    check(
        waits[(2, 11)].quality == "ambiguous",
        "a three-record tie: an enqueue behind another record of its ring still pairs with the run",
    )
    x1_states = [(item.name, item.start_ns, item.end_ns) for item in states[X1]]
    check(
        x1_states
        == [
            ("running cpu1", 2300, 2310),
            ("suspended", 2310, 2350),
            ("ready", 2350, 3400),
        ],
        f"a fiber queued again after its switch-out is suspended up to the enqueue, then ready ({x1_states})",
    )
    check(
        P2 not in states
        and P2 not in {item.enqueue.get("fiber") for item in facts.open_enqueues},
        "a PROXY enqueue is an instant: no ready state and no open enqueue",
    )
    v2_states = [(item.name, item.start_ns, item.end_ns) for item in states[V2]]
    check(
        ("suspended", 3330, 3350) in v2_states and ("ready", 3350, 3400) in v2_states,
        f"a cut ready wait keeps its suspended and ready states up to the gap ({v2_states})",
    )
    shared = waits[(2, 17)]
    check(
        shared.target is None and shared.holder_quality == "none",
        "a shared-queue wait has no holder, not an idle one",
    )
    check(
        facts.coverage.has_gap("run", 3460, 3420)
        and facts.coverage.get_gap_start("run", 3460, 3420) == 3420,
        "a coverage check between a later and an earlier TSC sees the gap between them",
    )
    lines = compute_stats(wrapped_dump, wrapped, Selection(wrapped_dump, TraceParams()))
    check(
        any("IO operations that start before" in line for line in lines),
        "stats reports the lost-history bound of IO",
    )
    index_path = os.path.join(workdir, "attribution.sqlite")
    build_index(dump, index_path)
    db = sqlite3.connect(index_path)
    verdicts = db.execute(
        "SELECT verdict_eid FROM width_change WHERE change = 'grow' ORDER BY change_eid"
    ).fetchall()
    check(
        verdicts == [(None,)] * 3,
        f"a verdict after its grow, or one two grows claim, is not linked ({verdicts})",
    )
    wrapped_index = os.path.join(workdir, "wrapped.sqlite")
    build_index(wrapped_dump, wrapped_index)
    wrapped_db = sqlite3.connect(wrapped_index)
    check(
        wrapped_db.execute(
            "SELECT value FROM meta WHERE key = 'io_complete_from_ns'"
        ).fetchone()
        == (str(wrapped_dump.to_ns(3900) - wrapped_dump.records[0].ns),),
        "meta stores the lost-history bound of IO",
    )
    wrapped_db.close()
    (long_waits,) = db.execute(
        "SELECT sql_text FROM recipe WHERE name = 'long-waits'"
    ).fetchone()
    holders = {row[7] for row in db.execute(long_waits).fetchall()}
    check(
        "shared queue" in holders,
        f"long-waits labels a shared-queue holder ({holders})",
    )
    db.execute("DROP VIEW width_change")
    db.commit()
    db.close()
    for report, table in (("width-changes", ""), ("", "no_such_table")):
        try:
            if report:
                cmd_trace_report(index_path, report, TraceParams())
            else:
                cmd_trace_schema(index_path, table)
            check(False, "a failing query exits with an error")
        except SystemExit as error:
            check(
                error.code == 1,
                "a failing stored query or schema request exits with an error",
            )


IO_GROUP_BIT = 1


def check_other_ring_gap(workdir: str) -> None:
    """IO turns on at 100. Ring 0 records an enqueue at 210, ring 2 (showing IO from 150) the completion at
    300; ring 1, still on
    the old mask until its first IO record at 500, may have dropped a completion and a re-enqueue between.
    """
    future = 0x7A00

    def make_rings(
        ring_1: str,
    ) -> list[tuple[tuple[int, int, int, int, int, int, int], list[bytes]]]:
        rings = [
            (
                (0, 64, 0, 20, 0, SCHEDULER, 0),
                encode(210, 0, "IoEnqueue", [future, 0, 1, 3]),
            ),
            (
                (0, 64, 0, 21, 1, SCHEDULER, 0),
                encode(500, 1, "IoComplete", [0x7B00, 1, 0]),
            ),
            (
                (0, 64, 0, 22, 2, SCHEDULER, 0),
                encode(150, 2, "IoComplete", [0x7C00, 2, 0])
                + encode(300, 2, "IoComplete", [future, 0, 0]),
            ),
        ]
        if ring_1 == "silent":
            # A scheduler ring with no IO record at all: it may still drop IO records.
            rings[1] = (
                (0, 64, 0, 21, 1, SCHEDULER, 0),
                encode(500, 1, "DispatchPass", [1]),
            )
        elif ring_1 == "empty":
            rings[1] = ((0, 64, 0, 21, 1, SCHEDULER, 0), [])
        return rings

    lines = [
        f"mask 0 {ALL_GROUPS & ~(1 << IO_GROUP_BIT)}",
        f"mask 100 {ALL_GROUPS}",
        "snapshot 1000",
    ]
    qualities = []
    for ring_1, extra in (
        ("io", []),
        ("silent", []),
        ("empty", []),
        ("empty", ["missing-buffers 1"]),
    ):
        path = os.path.join(workdir, "other-ring.trace")
        write_dump(path, make_rings(ring_1), lines[:2] + extra + lines[2:])
        facts = build_facts(read_dump(path))
        qualities.append([op.quality for op in facts.io_ops if op.future == future])
    for ring_1, published in (("silent", 120), ("io", 120), ("io", 250)):
        published_lines = [
            f"mask 0 {ALL_GROUPS & ~(1 << IO_GROUP_BIT)} 0",
            f"mask 100 {ALL_GROUPS} {published}",
            "snapshot 1000",
        ]
        path = os.path.join(workdir, "other-ring.trace")
        write_dump(path, make_rings(ring_1), published_lines)
        facts = build_facts(read_dump(path))
        qualities.append([op.quality for op in facts.io_ops if op.future == future])
    off_lines = [
        f"mask 0 {ALL_GROUPS} 0",
        f"mask 500 {ALL_GROUPS & ~(1 << IO_GROUP_BIT)} 520",
        "snapshot 1000",
    ]
    path = os.path.join(workdir, "other-ring.trace")
    write_dump(path, make_rings("io"), off_lines)
    off = build_facts(read_dump(path)).coverage
    check(
        off.ring_off[(0, "io_enqueue")] == ([500], [521])
        and off.ring_off[(1, "io_enqueue")] == ([500], [521]),
        f"a published OFF change is unknown on every ring from the change to its publication "
        f"({off.ring_off[(0, 'io_enqueue')]})",
    )
    check(
        qualities
        == [
            ["ambiguous"],
            ["ambiguous"],
            ["ok"],
            ["ambiguous"],
            ["ok"],
            ["ok"],
            ["cut"],
        ],
        f"an IO pair is ambiguous while another ring whose owner can write IO records may drop them, a "
        f"silent scheduler ring included, and whenever a thread found no ring; a published change leaves only "
        f"[change, publication] unknown on every ring: a silent ring no longer counts after it, and a pair "
        f"that overlaps it is cut ({qualities})",
    )


def check_robust_decoding(workdir: str) -> None:
    path = os.path.join(workdir, "bad.trace")
    rings = build_synthetic_rings()
    write_dump(path, rings, SYNTHETIC_SCHEMA_LINES)
    with open(path, "rb") as stream:
        data = stream.read()
    footer_rings = list(rings)
    footer_rings[4] = ((21, 16, 24, 300, INVALID_PROCESSOR, EXTERNAL, 5), rings[4][1])
    footer_path = os.path.join(workdir, "footer.trace")
    write_dump(footer_path, footer_rings, SYNTHETIC_SCHEMA_LINES)
    with open(footer_path, "rb") as stream:
        footer_data = stream.read()
    home_arg = f"arg home {CPU} 0 0 16".encode()
    cases = {
        "truncated schema": data[: data.index(b"\nend\n")],
        "bad magic": b"SILKTRX\0" + data[8:],
        "truncated ring": data[:-20],
        "negative shift": data.replace(home_arg, f"arg home {CPU} 0 -1 16".encode(), 1),
        "negative lane": data.replace(home_arg, f"arg home {CPU} -1 0 16".encode(), 1),
        "footer below its first slot": footer_data,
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
    park = find(dump, 0, 12)
    verdict = find(dump, 2, 2)
    check(
        park.event.args[park.event.position["width"]].type == "uint"
        and verdict.event.args[verdict.event.position["target"]].type == "uint",
        "nor the widths",
    )
    facts = build_facts(dump)
    check(
        not facts.coverage.known
        and not facts.coverage.has_gaps
        and facts.runs[0].quality == "unproven"
        and "ok" not in {wait.quality for wait in facts.ready_waits},
        "a dump without a history has unknown coverage: every group counts as on, and no fact is ok",
    )
    attach = find(dump, 0, 0)
    check(
        format_value(attach.event.args[attach.event.position["processor"]], 1024)
        == "-",
        "a dump without the cpu type treats ThreadAttach.processor as a processor number",
    )
    for name, extra in (
        ("no snapshot", [f"mask 0 {ALL_GROUPS}"]),
        (
            "disabled-overflow",
            [f"mask 0 {ALL_GROUPS}", "disabled-overflow", "snapshot 2500"],
        ),
    ):
        variant_path = os.path.join(workdir, "variant.trace")
        write_dump(variant_path, rings, extra)
        variant = build_facts(read_dump(variant_path))
        check(
            not variant.coverage.known
            and "ok" not in {run.quality for run in variant.runs},
            f"a dump with {name} has unknown event coverage, and its facts are not ok",
        )
    variant_path = os.path.join(workdir, "variant.trace")
    write_dump(
        variant_path,
        rings,
        [f"mask 1200 {ALL_GROUPS}", "history-truncated", "snapshot 2500"],
    )
    variant = build_facts(read_dump(variant_path))
    check(
        variant.coverage.known
        and variant.coverage.has_gap("run", 1100, 1100)
        and not variant.coverage.has_gap("run", 1300, 1300),
        "a history-truncated dump has unknown coverage before its oldest entry only",
    )
    write_dump(
        variant_path,
        rings,
        [f"mask 0 {ALL_GROUPS}", "missing-buffers 2", "snapshot 2500"],
    )
    variant_dump = read_dump(variant_path)
    variant = build_facts(variant_dump)
    outside = [
        wait.waker_quality
        for wait in variant.ready_waits
        if wait.actor is None and wait.wake is None
    ]
    check(
        variant.ready_waits != []
        and all(wait.quality != "ok" for wait in variant.ready_waits)
        and all(op.quality != "ok" for op in variant.io_ops),
        "with missing buffers, no ready wait or IO pair is ok, the same-ring ones included",
    )
    lines_stats = compute_stats(
        variant_dump, variant, Selection(variant_dump, TraceParams())
    )
    check(
        sum("traceExternalBuffers" in line for line in lines_stats) == 1,
        "stats warns once about the threads without a ring",
    )
    check(
        variant_dump.missing_buffers == 2
        and bool(outside)
        and set(outside) == {"unknown"},
        f"with missing buffers, an enqueue outside a run has an unknown waker ({outside})",
    )
    old_index = os.path.join(workdir, "old.sqlite")
    build_index(dump, old_index)
    old_db = sqlite3.connect(old_index)
    pairs = old_db.execute(
        "SELECT DISTINCT waker_quality FROM ready_wait WHERE waker_fiber_id IS NOT NULL"
    ).fetchall()
    check(
        pairs == [("unproven",)],
        f"in a dump without a history, attributed wakers are unproven, not ok ({pairs})",
    )
    states = old_db.execute(
        "SELECT DISTINCT disabled FROM event_type WHERE provider = 'Scheduler'"
    ).fetchall()
    check(
        states == [(None,)],
        "a dump that may not list every disabled event stores NULL switch states",
    )
    anchored_path = os.path.join(workdir, "anchored.trace")
    write_dump(anchored_path, rings, [], dump_anchor_ns=6000)
    anchored = read_dump(anchored_path)
    check(
        find(anchored, 0, 1).ns == 2 * 1100,
        "timestamps interpolate between the initialize and dump anchors",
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
    check_perfetto_window(dump, facts, workdir)
    check_attribution(workdir)
    check_other_ring_gap(workdir)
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
        scalar("SELECT count(*) FROM event_type")
        == len(dump.events) + len(dump.unknown_events),
        "event_type holds the dump's schema",
    )
    for (view,) in db.execute(
        "SELECT view FROM event_type WHERE view IS NOT NULL"
    ).fetchall():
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
