"""SQLite index of a silk trace dump, the query interface for agents: ./bb trace index|schema|sql|report."""

import bisect
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field

from ci.commands.process import log
from ci.commands.trace import (
    INVALID_PROCESSOR,
    POINTER_NAMES,
    Dump,
    Event,
    Record,
    FIBER_NAMES,
    TraceParams,
    decode_text,
    fiber_label,
    load_fiber_names,
    load_symbols,
    read_dump,
)

SCHEMA_VERSION = 1

# The derived tables, their grain, and what each column means. Stored in the doc table, printed by schema.
DOCS: dict[str, tuple[str, dict[str, str]]] = {
    "meta": ("one row per property of the dump", {}),
    "ring": (
        "one row per thread ring of the dump",
        {
            "ring_id": "ring index in the dump; event.ring_id joins here",
            "kind": "scheduler, worker, external or none (free)",
            "processor": "CPU of a scheduler ring; NULL for other kinds",
            "thread_id": "kernel thread id of the ring's last owner",
            "capacity": "slots of the ring",
            "slots": "slots present in the dump; capacity means the ring wrapped and older records are lost",
        },
    ),
    "event_type": (
        "one row per declared event, from the dump's schema; view names the typed view of the event",
        {},
    ),
    "fiber": (
        "one row per fiber seen in any event",
        {
            "fiber_id": "the 64-bit FiberId as stored in events; every fiber column joins here",
            "label": "cpu:counter[/cCATEGORY], as the other tools print it",
            "name": "last name set with FiberTrace::setFiberName, else the entry function when the index was built with --binary",
            "entry": "address of the entry function, from FiberCreate",
            "entry_name": "symbol of entry when the index was built with --binary",
            "category": "FiberId category",
        },
    ),
    "event": (
        "one row per record; typed arguments are in the ev_<provider>_<event> views",
        {
            "eid": "event id, increasing in time order across rings and in write order inside a ring",
            "ring_id": "ring that holds the record; joins ring",
            "slot": "write position in the ring",
            "type_id": "event id of the record; joins event_type",
            "ts_ns": "nanoseconds since the first record; may step back inside a ring (a probe reuses an earlier TSC read), so order by eid, not ts_ns, for sequence",
            "cpu": "CPU the writing thread ran on",
            "actor_run_id": "the fiber_run during which the record was written in this ring; NULL outside a run",
        },
    ),
    "fiber_run": (
        "one row per run of a fiber: FiberRun to FiberSwitchOut or FiberStop in the same ring",
        {
            "run_id": "eid of the FiberRun record",
            "fiber_id": "the fiber; joins fiber",
            "ring_id": "ring of the executing thread",
            "exec_cpu": "CPU the run started on",
            "source": "local (dispatch pass of a scheduler thread), steal (steal loop), worker (thread-mode worker), external",
            "victim_cpu": "the queue a stolen run came from; NULL otherwise",
            "pass_id": "dispatch_pass that ran it; NULL for steal, worker and runs of an incomplete pass",
            "start_ns": "FiberRun time",
            "end_ns": "FiberSwitchOut / FiberStop time; NULL when the dump ends inside the run",
            "end_kind": "switch_out, stop, or NULL",
            "callback": "suspend callback address of a switch_out",
            "callback_name": "symbol of callback when the index was built with --binary",
            "result": "fiber result of a stop",
            "quality": "ok, or right_open when the run never ended in the dump",
        },
    ),
    "ready_wait": (
        "one row per run with a known enqueue: FiberEnqueue to the next FiberRun of the fiber",
        {
            "run_id": "the run; joins fiber_run",
            "fiber_id": "the fiber",
            "enqueue_eid": "the FiberEnqueue record",
            "enqueue_kind": "HOME, MIGRATE, SHARED_QUEUE_FULL, SHARED_THREAD_MODE or PROXY",
            "target_cpu": "the queue the fiber went to; NULL for the shared queue",
            "waker_run_id": "the run that enqueued it (its actor_run_id); NULL when no fiber ran, e.g. a completion drain, a sleep expiry or an external thread",
            "waker_fiber_id": "fiber of waker_run_id",
            "holder_run_id": "the run executing on target_cpu when the fiber was queued there: what it waited behind; NULL when the CPU was idle or parked",
            "holder_fiber_id": "fiber of holder_run_id",
            "enqueue_ns": "FiberEnqueue time",
            "run_ns": "FiberRun time",
            "wait_ns": "run_ns - enqueue_ns",
        },
    ),
    "dispatch_pass": (
        "one row per handleReadyQueue pass that ran fibers, closed by a DispatchPass record",
        {
            "pass_id": "eid of the DispatchPass record; fiber_run.pass_id joins here",
            "ring_id": "scheduler ring",
            "exec_cpu": "scheduler CPU",
            "dispatched": "fibers the pass ran, as the scheduler counted; the width vote adds dispatched - 2 to backlog",
            "members": "runs matched to the pass in this ring",
            "distinct_fibers": "distinct fibers among the members",
            "first_run_ns": "start of the first member run",
            "end_ns": "DispatchPass time",
            "quality": "ok when members = dispatched, left_open when the ring starts inside the pass",
        },
    ),
    "io_op": (
        "one row per IO: IoEnqueue to the IoComplete of the same future and processor",
        {
            "op_id": "eid of the IoEnqueue record",
            "future": "IoFuture address (reused by later IOs)",
            "processor": "processor whose ring holds the SQE",
            "opcode": "io_uring opcode",
            "fd": "file descriptor",
            "enqueue_ns": "IoEnqueue time",
            "complete_eid": "the IoComplete record; NULL when the dump ends before it",
            "complete_ns": "IoComplete time (the completion drain that saw the CQE)",
            "completed_by_cpu": "CPU of the thread that drained the CQE; differs from processor when a steal helper drained it",
            "result": "CQE result",
            "latency_ns": "complete_ns - enqueue_ns: queue before submit + kernel + wait for the drain",
            "enqueue_run_id": "run that issued the IO",
            "quality": "ok, or right_open",
        },
    ),
    "park_interval": (
        "one row per park of a scheduler thread: Park to Unpark in the same ring",
        {
            "park_eid": "eid of the Park record",
            "ring_id": "scheduler ring",
            "exec_cpu": "scheduler CPU",
            "kind": "TIMED, STANDBY or INDEFINITE",
            "wait_ns": "requested timeout (0 = none)",
            "start_ns": "Park time",
            "end_ns": "Unpark time; NULL when the dump ends inside the park",
            "outcome": "WOKEN or EXPIRED",
        },
    ),
    "width_change": (
        "view: one row per Grow or Shrink, with the window verdict that voted a VOTE grow",
        {
            "ts_ns": "time of the change",
            "change": "grow or shrink",
            "from_width": "width before",
            "to_width": "width after",
            "processor": "producer of a grow, the shrinking processor of a shrink",
            "door": "VOTE, BACKLOG or STANDBY for a grow",
            "verdict_eid": "the WindowVerdict record of a VOTE grow",
        },
    ),
    "doc": ("one row per derived table and column: grain and meaning", {}),
    "recipe": ("one row per stored query; ./bb trace report DB NAME runs it", {}),
}

# Stored queries: name, the question it answers, the SQL. A :fiber parameter takes --fiber.
RECIPES: list[tuple[str, str, str]] = [
    (
        "deep-passes",
        "Which fibers ran in dispatch passes deeper than 18 (the passes that win the width grow vote)?",
        """SELECT p.exec_cpu, count(DISTINCT p.pass_id) AS passes, round(avg(p.dispatched), 1) AS avg_depth,
       f.label AS fiber, f.name, count(*) AS runs
FROM dispatch_pass p JOIN fiber_run r USING(pass_id) JOIN fiber f USING(fiber_id)
WHERE p.dispatched > 18 AND p.quality = 'ok'
GROUP BY p.exec_cpu, f.fiber_id ORDER BY runs DESC LIMIT 30""",
    ),
    (
        "pass-fibers",
        "How many distinct fibers do deep passes run?",
        """SELECT distinct_fibers, count(*) AS passes, round(avg(dispatched), 1) AS avg_depth
FROM dispatch_pass WHERE dispatched > 18 AND quality = 'ok' GROUP BY distinct_fibers ORDER BY distinct_fibers""",
    ),
    (
        "ready-p99",
        "Ready-to-run wait per executing CPU: count, p50, p99, max (ns).",
        """WITH w AS (
  SELECT r.exec_cpu, w.wait_ns,
         row_number() OVER (PARTITION BY r.exec_cpu ORDER BY w.wait_ns) AS i,
         count(*) OVER (PARTITION BY r.exec_cpu) AS n
  FROM ready_wait w JOIN fiber_run r USING(run_id))
SELECT exec_cpu, n,
       max(CASE WHEN i = (n + 1) / 2 THEN wait_ns END) AS p50_ns,
       max(CASE WHEN i = (99 * n + 99) / 100 THEN wait_ns END) AS p99_ns,
       max(wait_ns) AS max_ns
FROM w GROUP BY exec_cpu ORDER BY exec_cpu""",
    ),
    (
        "wakers",
        "What woke fiber :fiber before each of its runs (use --fiber CPU:COUNTER)?",
        """SELECT r.run_id, r.start_ns, r.exec_cpu, r.source, w.wait_ns, w.enqueue_kind,
       coalesce(wf.label, 'no fiber') AS waker, r.end_kind, r.callback_name
FROM fiber f JOIN fiber_run r USING(fiber_id)
LEFT JOIN ready_wait w USING(run_id) LEFT JOIN fiber wf ON wf.fiber_id = w.waker_fiber_id
WHERE f.label = :fiber ORDER BY r.run_id LIMIT 50""",
    ),
    (
        "long-waits",
        "The longest ready-to-run waits: what the fiber waited behind on its target CPU, and how the wait ended.",
        """SELECT w.wait_ns, f.label AS fiber, f.name, w.enqueue_kind, w.target_cpu,
       coalesce(wf.label, 'no fiber') AS waker, hf.label AS holder, hf.name AS holder_name,
       h.end_ns - h.start_ns AS holder_run_ns, r.source AS ended_by, r.exec_cpu AS ran_on, r.victim_cpu
FROM ready_wait w JOIN fiber_run r USING(run_id) JOIN fiber f ON f.fiber_id = w.fiber_id
LEFT JOIN fiber wf ON wf.fiber_id = w.waker_fiber_id
LEFT JOIN fiber_run h ON h.run_id = w.holder_run_id LEFT JOIN fiber hf ON hf.fiber_id = h.fiber_id
ORDER BY w.wait_ns DESC LIMIT 30""",
    ),
    (
        "wake-pairs",
        "Which fiber wakes which, and on which CPU (top pairs)?",
        """SELECT wf.label AS waker, f.label AS wakee, r.exec_cpu, count(*) AS wakes, round(avg(w.wait_ns)) AS avg_wait_ns
FROM ready_wait w JOIN fiber_run r USING(run_id) JOIN fiber f ON f.fiber_id = w.fiber_id
JOIN fiber wf ON wf.fiber_id = w.waker_fiber_id
GROUP BY w.waker_fiber_id, w.fiber_id, r.exec_cpu ORDER BY wakes DESC LIMIT 20""",
    ),
    (
        "width-changes",
        "Every width change with the window verdict inputs that voted it.",
        """SELECT c.ts_ns, c.change, c.from_width, c.to_width, c.processor, c.door,
       v.reward, v.waste, v.backlog, v.peakDispatched
FROM width_change c LEFT JOIN ev_scheduler_window_verdict v ON v.eid = c.verdict_eid
ORDER BY c.ts_ns LIMIT 200""",
    ),
    (
        "io-latency",
        "IO latency (enqueue to the drain that saw the CQE) per opcode, and how many CQEs a steal helper drained.",
        """SELECT opcode, count(*) AS ops, round(avg(latency_ns)) AS avg_ns, max(latency_ns) AS max_ns,
       sum(completed_by_cpu <> processor) AS drained_by_helper
FROM io_op WHERE quality = 'ok' GROUP BY opcode ORDER BY ops DESC""",
    ),
    (
        "suspend-reasons",
        "Suspend reasons (callback) by run count and by time off the CPU until the next enqueue.",
        """SELECT coalesce(r.callback_name, printf('0x%x', r.callback)) AS reason, count(*) AS suspends,
       sum(w.enqueue_ns - r.end_ns) AS off_cpu_ns
FROM fiber_run r
LEFT JOIN fiber_run nxt ON nxt.run_id = (SELECT min(run_id) FROM fiber_run x WHERE x.fiber_id = r.fiber_id AND x.run_id > r.run_id)
LEFT JOIN ready_wait w ON w.run_id = nxt.run_id
WHERE r.end_kind = 'switch_out' GROUP BY reason ORDER BY suspends DESC LIMIT 20""",
    ),
    (
        "cpu-time",
        "Per scheduler CPU: time running fibers and time parked, over the span the ring covers.",
        """WITH span AS (SELECT ring_id, max(ts_ns) - min(ts_ns) AS ns FROM event GROUP BY ring_id),
run AS (SELECT ring_id, sum(end_ns - start_ns) AS ns FROM fiber_run WHERE end_ns IS NOT NULL GROUP BY ring_id),
park AS (SELECT ring_id, sum(end_ns - start_ns) AS ns FROM park_interval WHERE end_ns IS NOT NULL GROUP BY ring_id)
SELECT g.processor AS cpu, s.ns AS span_ns,
       round(100.0 * coalesce(run.ns, 0) / s.ns, 1) AS fiber_pct,
       round(100.0 * coalesce(park.ns, 0) / s.ns, 1) AS parked_pct
FROM ring g JOIN span s USING(ring_id) LEFT JOIN run USING(ring_id) LEFT JOIN park USING(ring_id)
WHERE g.kind = 'scheduler' AND s.ns > 0 ORDER BY cpu""",
    ),
]


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _signed(value: int) -> int:
    """A 64-bit value as SQLite's signed INTEGER, bit for bit."""
    return value - (1 << 64) if value >= 1 << 63 else value


def _view_name(event: Event) -> str:
    return f"ev_{_snake(event.provider)}_{_snake(event.name)}"


def _create_event_tables(db: sqlite3.Connection, events: dict[int, Event]) -> None:
    for event in events.values():
        table = "p_" + _view_name(event)[3:]
        columns = "".join(
            f', "{arg.name}" {"TEXT" if arg.type == "text" else "INTEGER"}'
            for arg in event.args
        )
        db.execute(f'CREATE TABLE "{table}" (eid INTEGER PRIMARY KEY{columns})')
        selects = []
        for arg in event.args:
            column = f'p."{arg.name}"'
            if arg.type == "enum":
                cases = " ".join(
                    f"WHEN {code} THEN '{label}'"
                    for code, label in enumerate(arg.enum_names)
                )
                selects.append(
                    f'CASE {column} {cases} ELSE {column} END AS "{arg.name}"'
                )
            elif arg.type == "fiber":
                selects.append(f'{column} AS "{arg.name}"')
                selects.append(
                    f"(({column} >> 46) & 1023) || ':' || ({column} & 70368744177663) AS \"{arg.name}_label\""
                )
            elif arg.type == "pointer":
                selects.append(f'{column} AS "{arg.name}"')
                selects.append(f"printf('0x%x', {column}) AS \"{arg.name}_hex\"")
            elif arg.type == "uint" and arg.bits == 16:
                selects.append(f'NULLIF({column}, {INVALID_PROCESSOR}) AS "{arg.name}"')
            elif arg.type != "text":
                selects.append(f'{column} AS "{arg.name}"')
        # Text parts base0, base1, ... become one column base.
        texts: dict[str, list[str]] = {}
        for arg in event.args:
            if arg.type == "text":
                texts.setdefault(arg.name.rstrip("0123456789"), []).append(
                    f'p."{arg.name}"'
                )
        for base, parts in texts.items():
            selects.append(
                " || ".join(f"coalesce({part}, '')" for part in parts) + f' AS "{base}"'
            )
        select_list = "".join(", " + select for select in selects)
        db.execute(
            f'CREATE VIEW "{_view_name(event)}" AS SELECT e.eid, e.ring_id, e.ts_ns, e.cpu, e.actor_run_id'
            f'{select_list} FROM "{table}" p JOIN event e USING(eid)'
        )


@dataclass
class _Run:
    """A fiber run being reconstructed."""

    run_id: int
    fiber: int
    ring: int
    cpu: int
    source: str
    victim: int | None
    start_ns: int
    values: list[object] = field(default_factory=list)


def build_index(dump: Dump, path: str) -> None:
    """Write the SQLite index of dump to path, replacing it."""
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.executescript("""
        PRAGMA journal_mode = OFF;
        PRAGMA synchronous = OFF;
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE ring(ring_id INTEGER PRIMARY KEY, kind TEXT, processor INTEGER, thread_id INTEGER,
                          capacity INTEGER, slots INTEGER);
        CREATE TABLE event_type(type_id INTEGER PRIMARY KEY, provider TEXT, name TEXT, grp TEXT, slots INTEGER,
                                view TEXT);
        CREATE TABLE arg_def(type_id INTEGER, pos INTEGER, name TEXT, type TEXT, bits INTEGER,
                             PRIMARY KEY(type_id, pos));
        CREATE TABLE enum_label(type_id INTEGER, pos INTEGER, code INTEGER, label TEXT,
                                PRIMARY KEY(type_id, pos, code));
        CREATE TABLE fiber(fiber_id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, entry INTEGER,
                           entry_name TEXT, cpu INTEGER, counter INTEGER, category INTEGER);
        CREATE TABLE event(eid INTEGER PRIMARY KEY, ring_id INTEGER, slot INTEGER, type_id INTEGER, ts_ns INTEGER,
                           cpu INTEGER, actor_run_id INTEGER);
        CREATE TABLE fiber_run(run_id INTEGER PRIMARY KEY, fiber_id INTEGER, ring_id INTEGER, exec_cpu INTEGER,
                               source TEXT, victim_cpu INTEGER, pass_id INTEGER, start_ns INTEGER, end_ns INTEGER,
                               end_kind TEXT, callback INTEGER, callback_name TEXT, result INTEGER, quality TEXT);
        CREATE TABLE ready_wait(run_id INTEGER PRIMARY KEY, fiber_id INTEGER, enqueue_eid INTEGER,
                                enqueue_kind TEXT, target_cpu INTEGER, waker_run_id INTEGER, waker_fiber_id INTEGER,
                                holder_run_id INTEGER, holder_fiber_id INTEGER,
                                enqueue_ns INTEGER, run_ns INTEGER, wait_ns INTEGER);
        CREATE TABLE dispatch_pass(pass_id INTEGER PRIMARY KEY, ring_id INTEGER, exec_cpu INTEGER,
                                   dispatched INTEGER, members INTEGER, distinct_fibers INTEGER,
                                   first_run_ns INTEGER, end_ns INTEGER, quality TEXT);
        CREATE TABLE io_op(op_id INTEGER PRIMARY KEY, future INTEGER, processor INTEGER, opcode INTEGER, fd INTEGER,
                           enqueue_ns INTEGER, complete_eid INTEGER, complete_ns INTEGER, completed_by_cpu INTEGER,
                           result INTEGER, latency_ns INTEGER, enqueue_run_id INTEGER, quality TEXT);
        CREATE TABLE park_interval(park_eid INTEGER PRIMARY KEY, ring_id INTEGER, exec_cpu INTEGER, kind TEXT,
                                   wait_ns INTEGER, start_ns INTEGER, end_ns INTEGER, outcome TEXT);
        CREATE TABLE doc(object TEXT, column_name TEXT, meaning TEXT, PRIMARY KEY(object, column_name));
        CREATE TABLE recipe(name TEXT PRIMARY KEY, question TEXT, sql_text TEXT);
        """)

    origin = min((record.ns for record in dump.records), default=0)
    db.executemany(
        "INSERT INTO meta VALUES (?, ?)",
        [
            ("schema_version", str(SCHEMA_VERSION)),
            ("tsc_frequency", str(dump.frequency)),
            ("origin_ns", str(origin)),
            ("records", str(len(dump.records))),
        ],
    )
    db.executemany(
        "INSERT INTO ring VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                buffer.index,
                buffer.kind,
                buffer.processor if buffer.kind == "scheduler" else None,
                buffer.thread_id,
                buffer.capacity,
                buffer.slots,
            )
            for buffer in dump.buffers
        ],
    )
    for event in dump.events.values():
        db.execute(
            "INSERT INTO event_type VALUES (?, ?, ?, ?, ?, ?)",
            (
                event.id,
                event.provider,
                event.name,
                event.group,
                event.slots,
                _view_name(event),
            ),
        )
        for pos, arg in enumerate(event.args):
            db.execute(
                "INSERT INTO arg_def VALUES (?, ?, ?, ?, ?)",
                (event.id, pos, arg.name, arg.type, arg.bits),
            )
            for code, label in enumerate(arg.enum_names):
                db.execute(
                    "INSERT INTO enum_label VALUES (?, ?, ?, ?)",
                    (event.id, pos, code, label),
                )
    _create_event_tables(db, dump.events)

    eids = {id(record): eid for eid, record in enumerate(dump.records)}
    actor: dict[int, int | None] = {}
    runs: dict[int, _Run] = {}
    fibers: set[int] = set()

    # Ring-local reconstruction in write order: runs, their actors, dispatch passes, parks.
    rings: dict[int, list[Record]] = {}
    for record in dump.records:
        rings.setdefault(record.buffer, []).append(record)

    run_rows: list[tuple[object, ...]] = []
    pass_rows: list[tuple[object, ...]] = []
    park_rows: list[tuple[object, ...]] = []
    run_pass: dict[int, int] = {}
    for ring_id, records in rings.items():
        buffer = dump.buffers[ring_id]
        current: _Run | None = None
        steal_victim: dict[int, int] = {}
        members: list[_Run] = []
        park: tuple[int, Record] | None = None
        for record in records:
            eid = eids[id(record)]
            name = record.event.name
            provider = record.event.provider
            for arg, value in zip(record.event.args, record.values):
                if arg.type == "fiber":
                    fibers.add(value)
            if provider == "Scheduler" and name == "FiberRun":
                fiber = record.values[0]
                if fiber in steal_victim:
                    source, victim = "steal", steal_victim.pop(fiber)
                elif buffer.kind == "scheduler":
                    source, victim = "local", None
                else:
                    source, victim = buffer.kind, None
                current = _Run(
                    eid, fiber, ring_id, record.cpu, source, victim, record.ns - origin
                )
                runs[eid] = current
                if source == "local":
                    members.append(current)
            actor[eid] = current.run_id if current else None
            if provider != "Scheduler":
                continue
            if name == "FiberSteal":
                steal_victim[record.values[0]] = record.get("victim")
            elif (
                name in ("FiberSwitchOut", "FiberStop")
                and current
                and current.fiber == record.values[0]
            ):
                if name == "FiberSwitchOut":
                    callback = record.get("callback")
                    current.values = [
                        record.ns - origin,
                        "switch_out",
                        _signed(callback),
                        POINTER_NAMES.get(callback, "").split("(")[0] or None,
                        None,
                    ]
                else:
                    current.values = [
                        record.ns - origin,
                        "stop",
                        None,
                        None,
                        record.get("result"),
                    ]
                current = None
            elif name == "DispatchPass":
                dispatched = record.get("dispatched")
                # A ring that starts inside a pass lost its first members.
                quality = "ok" if len(members) == dispatched else "left_open"
                for member in members:
                    run_pass[member.run_id] = eid
                pass_rows.append(
                    (
                        eid,
                        ring_id,
                        buffer.processor,
                        dispatched,
                        len(members),
                        len({member.fiber for member in members}),
                        members[0].start_ns if members else None,
                        record.ns - origin,
                        quality,
                    )
                )
                members = []
            elif name == "Park":
                park = (eid, record)
            elif name == "Unpark" and park:
                park_eid, park_record = park
                park_rows.append(
                    (
                        park_eid,
                        ring_id,
                        buffer.processor,
                        format_enum(park_record, "kind"),
                        park_record.get("waitNs"),
                        park_record.ns - origin,
                        record.ns - origin,
                        format_enum(record, "outcome"),
                    )
                )
                park = None

    for run in runs.values():
        end = run.values or [None, None, None, None, None]
        run_rows.append(
            (
                run.run_id,
                _signed(run.fiber),
                run.ring,
                run.cpu,
                run.source,
                run.victim,
                run_pass.get(run.run_id),
                run.start_ns,
                *end,
                "ok" if run.values else "right_open",
            )
        )

    # The runs of each scheduler CPU in start order, to find the run that held a CPU when a fiber was queued there.
    holders: dict[int, tuple[list[int], list[_Run]]] = {}
    for run in sorted(runs.values(), key=lambda run: run.start_ns):
        if dump.buffers[run.ring].kind == "scheduler":
            starts, cpu_runs = holders.setdefault(
                dump.buffers[run.ring].processor, ([], [])
            )
            starts.append(run.start_ns)
            cpu_runs.append(run)
    entries = {
        record.values[0]: record.get("entry")
        for record in dump.records
        if record.event.provider == "Scheduler" and record.event.name == "FiberCreate"
    }

    # Cross-ring pairing in time order: ready waits and IO operations.
    ready_rows: list[tuple[object, ...]] = []
    io_rows: list[tuple[object, ...]] = []
    enqueues: dict[int, tuple[int, Record]] = {}
    ios: dict[tuple[int, int], tuple[int, Record]] = {}
    event_rows: list[tuple[object, ...]] = []
    payloads: dict[str, list[tuple[object, ...]]] = {}
    for eid, record in enumerate(dump.records):
        event_rows.append(
            (
                eid,
                record.buffer,
                record.slot,
                record.event.id,
                record.ns - origin,
                record.cpu,
                actor.get(eid),
            )
        )
        if record.event.id >= 0:
            table = "p_" + _view_name(record.event)[3:]
            payloads.setdefault(table, []).append(
                (
                    eid,
                    *(
                        decode_text(value) if arg.type == "text" else _signed(value)
                        for arg, value in zip(record.event.args, record.values)
                    ),
                )
            )
        if record.event.provider != "Scheduler":
            continue
        name = record.event.name
        if name == "FiberEnqueue":
            enqueues[record.values[0]] = (eid, record)
        elif name == "FiberRun" and record.values[0] in enqueues:
            enqueue_eid, enqueue = enqueues.pop(record.values[0])
            waker = actor.get(enqueue_eid)
            target = enqueue.get("target")
            holder = _find_holder(holders, target, enqueue.ns - origin)
            ready_rows.append(
                (
                    eid,
                    _signed(record.values[0]),
                    enqueue_eid,
                    format_enum(enqueue, "kind"),
                    None if target == INVALID_PROCESSOR else target,
                    waker,
                    _signed(runs[waker].fiber) if waker is not None else None,
                    holder.run_id if holder else None,
                    _signed(holder.fiber) if holder else None,
                    enqueue.ns - origin,
                    record.ns - origin,
                    record.ns - enqueue.ns,
                )
            )
        elif name == "IoEnqueue":
            ios[(record.get("future"), record.get("processor"))] = (eid, record)
        elif name == "IoComplete":
            key = (record.get("future"), record.get("processor"))
            if key in ios:
                op_eid, op = ios.pop(key)
                io_rows.append(
                    (
                        op_eid,
                        _signed(key[0]),
                        key[1],
                        op.get("opcode"),
                        op.get("fd"),
                        op.ns - origin,
                        eid,
                        record.ns - origin,
                        record.cpu,
                        record.get("result"),
                        record.ns - op.ns,
                        actor.get(op_eid),
                        "ok",
                    )
                )
    for (future, processor), (op_eid, op) in ios.items():
        io_rows.append(
            (
                op_eid,
                _signed(future),
                processor,
                op.get("opcode"),
                op.get("fd"),
                op.ns - origin,
                None,
                None,
                None,
                None,
                None,
                actor.get(op_eid),
                "right_open",
            )
        )

    db.executemany("INSERT INTO event VALUES (?, ?, ?, ?, ?, ?, ?)", event_rows)
    for table, rows in payloads.items():
        marks = ", ".join("?" * len(rows[0]))
        db.executemany(f'INSERT INTO "{table}" VALUES ({marks})', rows)
    db.executemany(
        "INSERT INTO fiber VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                _signed(fiber),
                fiber_label(fiber),
                FIBER_NAMES.get(fiber),
                _signed(entries[fiber]) if fiber in entries else None,
                POINTER_NAMES.get(entries.get(fiber, 0), "").split("(")[0] or None,
                (fiber >> 46) & 0x3FF,
                fiber & ((1 << 46) - 1),
                fiber >> 56,
            )
            for fiber in fibers
        ],
    )
    db.executemany(f"INSERT INTO fiber_run VALUES ({', '.join('?' * 14)})", run_rows)
    db.executemany(f"INSERT INTO ready_wait VALUES ({', '.join('?' * 12)})", ready_rows)
    db.executemany(
        f"INSERT INTO dispatch_pass VALUES ({', '.join('?' * 9)})", pass_rows
    )
    db.executemany(f"INSERT INTO io_op VALUES ({', '.join('?' * 13)})", io_rows)
    db.executemany(
        f"INSERT INTO park_interval VALUES ({', '.join('?' * 8)})", park_rows
    )

    if "Scheduler" in {event.provider for event in dump.events.values()}:
        db.execute(
            """CREATE VIEW width_change AS
            SELECT g.eid AS change_eid, g.ts_ns, 'grow' AS change, g."from" AS from_width, g."from" + 1 AS to_width,
                   g.producer AS processor, g.door,
                   CASE WHEN g.door = 'VOTE' THEN (SELECT max(v.eid) FROM ev_scheduler_window_verdict v
                        WHERE v.ring_id = g.ring_id AND v.eid < g.eid AND v.action = 'GROW') END AS verdict_eid
            FROM ev_scheduler_grow g
            UNION ALL
            SELECT s.eid, s.ts_ns, 'shrink', s."from", s."to", s.processor, NULL, NULL FROM ev_scheduler_shrink s"""
        )

    for table, (grain, columns) in DOCS.items():
        db.execute("INSERT INTO doc VALUES (?, '', ?)", (table, grain))
        for column, meaning in columns.items():
            db.execute("INSERT INTO doc VALUES (?, ?, ?)", (table, column, meaning))
    db.executemany("INSERT INTO recipe VALUES (?, ?, ?)", RECIPES)

    db.executescript("""
        CREATE INDEX event_by_type ON event(type_id, eid);
        CREATE INDEX event_by_actor ON event(actor_run_id);
        CREATE INDEX run_by_fiber ON fiber_run(fiber_id, run_id);
        CREATE INDEX run_by_pass ON fiber_run(pass_id);
        CREATE INDEX wait_by_waker ON ready_wait(waker_fiber_id);
        """)
    db.commit()
    db.close()


def _find_holder(
    holders: dict[int, tuple[list[int], list[_Run]]], cpu: int, ns: int
) -> _Run | None:
    """The run that was executing on scheduler CPU cpu at time ns, if any."""
    if cpu not in holders:
        return None
    starts, cpu_runs = holders[cpu]
    index = bisect.bisect_right(starts, ns) - 1
    if index < 0:
        return None
    run = cpu_runs[index]
    end = run.values[0] if run.values else None
    if end is not None and isinstance(end, int) and end <= ns:
        return None
    return run


def format_enum(record: Record, name: str) -> str:
    """The enumerator name of the enum argument name of record."""
    for arg, value in zip(record.event.args, record.values):
        if arg.name == name:
            return arg.enum_names[value] if value < len(arg.enum_names) else str(value)
    raise KeyError(name)


def cmd_trace_index(path: str, params: TraceParams) -> None:
    """Build the SQLite index of a dump: ./bb trace index DUMP [--output DB] [--binary EXE]."""
    dump = read_dump(path)
    load_symbols(dump, params.binary)
    load_fiber_names(dump)
    output = params.output or os.path.splitext(path)[0] + ".sqlite"
    build_index(dump, output)
    log.info(
        "wrote %s: %d records; next: ./bb trace schema %s",
        output,
        len(dump.records),
        output,
    )


def _open(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        log.error("%s does not exist; build it with ./bb trace index DUMP", path)
        sys.exit(1)
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _print_rows(cursor: sqlite3.Cursor, limit: int) -> None:
    names = [column[0] for column in cursor.description or []]
    print("\t".join(names))
    count = 0
    for row in cursor:
        if count == limit:
            print(f"... truncated at {limit} rows (--limit)")
            return
        print("\t".join("" if value is None else str(value) for value in row))
        count += 1
    print(f"({count} rows)")


def cmd_trace_schema(path: str, table: str) -> None:
    """Describe the index: every table and view with its grain, or one table's columns."""
    db = _open(path)
    if not table:
        print(
            "tables and views (./bb trace schema DB TABLE for columns, ./bb trace report DB for stored queries):"
        )
        for name, kind in db.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'p\\_%' ESCAPE '\\' "
            "ORDER BY type, name"
        ):
            grain = db.execute(
                "SELECT meaning FROM doc WHERE object = ? AND column_name = ''", (name,)
            ).fetchone()
            if name.startswith("ev_"):
                grain = ("typed records of one event type",)
            print(f"  {kind:<5} {name:<40} {grain[0] if grain else ''}")
        return
    columns = db.execute(f'SELECT * FROM "{table}" LIMIT 0').description
    grain = db.execute(
        "SELECT meaning FROM doc WHERE object = ? AND column_name = ''", (table,)
    ).fetchone()
    if grain:
        print(f"{table}: {grain[0]}")
    for column in columns or []:
        meaning = db.execute(
            "SELECT meaning FROM doc WHERE object = ? AND column_name = ?",
            (table, column[0]),
        ).fetchone()
        print(f"  {column[0]:<20} {meaning[0] if meaning else ''}")


def cmd_trace_sql(path: str, query: str, params: TraceParams) -> None:
    """Run a read-only query and print headed TSV."""
    db = _open(path)
    try:
        _print_rows(db.execute(query, {"fiber": params.fiber}), params.limit)
    except sqlite3.Error as error:
        log.error("query failed: %s", error)
        sys.exit(1)


def cmd_trace_report(path: str, name: str, params: TraceParams) -> None:
    """List the stored queries, or run one."""
    db = _open(path)
    if not name:
        for recipe, question in db.execute(
            "SELECT name, question FROM recipe ORDER BY name"
        ):
            print(f"  {recipe:<16} {question}")
        return
    row = db.execute(
        "SELECT question, sql_text FROM recipe WHERE name = ?", (name,)
    ).fetchone()
    if not row:
        log.error("no stored query %r; ./bb trace report DB lists them", name)
        sys.exit(1)
    print(f"# {row[0]}")
    if params.show_sql:
        print(row[1])
    _print_rows(db.execute(row[1], {"fiber": params.fiber}), params.limit)
