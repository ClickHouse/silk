"""SQLite index of a silk trace dump, the query interface for agents: ./bb trace index|schema|sql|report."""

import os
import re
import sqlite3
import sys
import tempfile
import urllib.parse

from ci.commands.process import log
from ci.commands.trace import (
    FIBER_NAMES,
    INVALID_PROCESSOR,
    POINTER_NAMES,
    Dump,
    Event,
    Record,
    TraceParams,
    check_output_path,
    decode_text,
    fiber_label,
    load_fiber_names,
    load_symbols,
    read_dump,
)
from ci.commands.trace_facts import Facts, Run, build_facts

SCHEMA_VERSION = 5

# The derived tables, their grain, and what each column means. Stored in the doc table, printed by schema.
DOCS: dict[str, tuple[str, dict[str, str]]] = {
    "meta": (
        "one row per property of the dump: schema_version, tsc_frequency, origin_ns, records, mask_history "
        "(absent: the dump has no change history, the coverage is unknown and every group counts as always "
        "on; complete; partial: older changes are lost and the coverage before the first one is unknown), "
        "coverage (known, or unknown: no change history, no snapshot line, or more disabled events than the dump "
        "lists; then every group and event counts as on, and the facts are unproven, not ok), snapshot_ns (the "
        "configuration horizon: the coverage after it is unknown), capture_start_ns, complete_from_ns (up to "
        "then a ring with fiber records may have lost records), io_complete_from_ns (the same for IO), "
        "dropped_continuation (two-slot records whose second slot is not a continuation), "
        "dropped_before_capture, unknown_records, io_unmatched_completions, missing_buffers (threads that found "
        "no free ring; when not 0, a NULL waker is unknown, not proven absent: such a thread may have woken it)",
        {},
    ),
    "ring": (
        "one row per thread ring of the dump",
        {
            "ring_id": "ring index in the dump; event.ring_id joins here",
            "kind": "kind of the ring's owner at the dump: scheduler, worker, external or none (free)",
            "processor": "CPU of a scheduler ring; NULL for other kinds",
            "thread_id": "kernel thread id of the ring's owner at the dump; ring_epoch has every owner",
            "capacity": "slots of the ring",
            "slots": "slots present in the dump",
            "first_slot": "write index of the first slot in the dump",
            "valid_from_slot": "write index of the first valid slot; older records are lost",
            "owner_start_slot": "write index at which the owner at the dump attached",
            "dropped_continuation": "two-slot records of the ring dropped because the second slot is not a continuation",
            "dropped_before_capture": "records of the ring dropped because they precede the capture start",
        },
    ),
    "ring_epoch": (
        "one row per owner of a ring: the slots from its ThreadAttach record (or the first valid slot) to the next attach",
        {
            "epoch_id": "event.epoch_id and fiber_run.epoch_id join here",
            "ring_id": "the ring",
            "first_slot": "first write index of the epoch",
            "kind": "scheduler, worker, external, or none when the owner is unknown",
            "thread_id": "kernel thread id of the owner; NULL when unknown",
            "processor": "CPU of a scheduler owner; NULL otherwise",
            "attach_eid": "the ThreadAttach record; NULL for an epoch that starts at the first valid slot",
            "quality": "ok, or unknown: records of a previous owner whose ThreadAttach is lost",
        },
    ),
    "mask_change": (
        "one row per entry of the dump's change history, in time order, the first one the mask at initialize "
        "when meta mask_history is complete",
        {
            "change_id": "position in the history",
            "ts_ns": "time of the change, nanoseconds since the first record (negative before it)",
            "kind": "groups (a group mask change), or switch (the switch of one event flipped)",
            "groups": "the group mask from then on; NULL for a switch",
            "group_names": "names of the enabled groups",
            "type_id": "the event of a switch; joins event_type, whose disabled column has its state at the dump",
            "enabled": "1 when the switch turned the event on, 0 off; NULL for a group change",
            "published_ns": "the time by which every thread saw the change; the coverage of what it changed is "
            "unknown from ts_ns to then on every ring. NULL when not proven: then a ring counts as covered only "
            "from its first record showing the change, and every ring whose owner can write a pair's records "
            "counts",
        },
    ),
    "event_type": (
        "one row per declared event, from the dump's schema; view names the typed view of the event",
        {
            "disabled": "1 when the event's switch was off at the dump; 0 when on; NULL when the dump's list of "
            "disabled events may be incomplete (no snapshot line, or disabled-overflow)",
        },
    ),
    "arg_def": (
        "one row per argument of a declared event",
        {
            "view_column": "the argument's column in the typed view: its name, with the arg_ prefix when an "
            "event column or an earlier column has it; a text part names its joined value; NULL for a later "
            "text part",
        },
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
            "eid": "position in (TSC, ring_id, slot) order; TSC values of different CPUs are not ordered exactly, "
            "and may step back inside a ring, so order by (ring_id, slot) for the sequence of one ring",
            "ring_id": "ring that holds the record; joins ring",
            "slot": "write index in the ring",
            "epoch_id": "the ring owner that wrote the record; joins ring_epoch",
            "type_id": "event id of the record; joins event_type, where an id missing from the schema has the name unknown(ID) and no view",
            "cycles": "raw TSC value of the record; equal values in different rings have no known order",
            "ts_ns": "nanoseconds since the first record",
            "cpu": "CPU the writing thread ran on",
            "actor_run_id": "the fiber_run during which the record was written in this ring; NULL outside a "
            "run, and where the run is not known: after a run was cut (a group or run event off, an owner "
            "change), and at the start of a ring that lost older records, until the next FiberRun",
        },
    ),
    "fiber_run": (
        "one row per run of a fiber: FiberRun to FiberSwitchOut or FiberStop in the same ring",
        {
            "run_id": "eid of the FiberRun record",
            "fiber_id": "the fiber; joins fiber",
            "ring_id": "ring of the executing thread",
            "epoch_id": "owner of the ring during the run; joins ring_epoch",
            "exec_cpu": "CPU the run started on",
            "source": "local (dispatch pass of a scheduler thread), steal (steal loop), worker (thread-mode "
            "worker), external, none, or unknown (a ring owner that is not known, or a steal right before the "
            "run would not have been recorded)",
            "victim_cpu": "the queue a stolen run came from; NULL otherwise",
            "pass_id": "dispatch_pass that ran it; NULL for steal, worker and the runs of a pass that is not "
            "in the dump or not covered by SCHED",
            "start_ns": "FiberRun time",
            "end_ns": "FiberSwitchOut / FiberStop time; NULL unless quality is ok",
            "last_ns": "time of the last record of the ring written during the run",
            "end_kind": "switch_out, stop, or NULL",
            "callback": "suspend callback address of a switch_out",
            "callback_name": "symbol of callback when the index was built with --binary",
            "result": "fiber result of a stop",
            "quality": "ok;"
            " unproven when the records support it but the dump does not prove its coverage (meta coverage unknown);"
            " right_open when the dump ends inside the run; cut when FIBER or a run event (FiberRun, "
            "FiberSwitchOut, FiberStop) was not proven recorded, or the ring changed owner, during the run, so "
            "its end is unknown",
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
            "enqueue_actor_run_id": "the run that wrote the FiberEnqueue (its actor_run_id); NULL outside a run",
            "waker_run_id": "the run that woke the fiber: the run of the last FiberWakeWhileSuspending of the "
            "fiber before the enqueue (a wake during the fiber's suspend callback, enqueued later by the "
            "fiber's own scheduler), else enqueue_actor_run_id; NULL when no fiber ran, e.g. a completion "
            "drain, a sleep expiry or an external thread",
            "waker_fiber_id": "fiber of waker_run_id",
            "waker_quality": "ok; unproven in a dump whose coverage is not known; or unknown when the run that wrote the enqueue or the wake is not known (a run "
            "was cut before it) or the wake events were not recorded during the suspension: then a NULL waker "
            "does not mean no fiber",
            "wake_eid": "the FiberWakeWhileSuspending record; NULL for a direct enqueue",
            "holder_run_id": "the run executing on target_cpu when the fiber was queued there: what it waited "
            "behind; NULL when the CPU was idle or parked, or its ring does not show the time",
            "holder_fiber_id": "fiber of holder_run_id",
            "suspended_run_id": "the run whose FiberSwitchOut the facts pair with this enqueue: the fiber's "
            "previous switch-out, when no gap, lost history or run comes between; NULL otherwise",
            "suspended_ns": "enqueue_ns minus the end of suspended_run_id: the time off the CPU",
            "holder_quality": "none for a shared-queue enqueue (no target CPU); ok (holder_run_id is the run on "
            "target_cpu, or NULL for an idle CPU); unproven in "
            "a dump whose coverage is not known; unknown "
            "when the target ring or the FIBER coverage does not show the enqueue time; ambiguous when a run "
            "starts or ends at the same TSC value or two runs overlap",
            "enqueue_ns": "FiberEnqueue time",
            "run_ns": "FiberRun time",
            "wait_ns": "run_ns - enqueue_ns",
            "quality": "ok;"
            " unproven when the records support it but the dump does not prove its coverage (meta coverage unknown);"
            " cut when FIBER, FiberEnqueue or FiberRun was not proven recorded between the enqueue and the run (a "
            "group or event off, a time before the change history or after the snapshot); ambiguous when a ring "
            "may have lost records after the enqueue (meta complete_from_ns), or the enqueue and the run have "
            "equal TSC values in different rings",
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
            "quality": "ok, or unproven when the dump does not prove its coverage, when members = dispatched; "
            "left_open for the first pass of a ring that lost older records; cut when a group or event of the "
            "runs, of steals or of DispatchPass was not proven recorded during the pass; mismatch otherwise",
        },
    ),
    "io_op": (
        "one row per IoEnqueue, paired with the next IoComplete of the same future and processor",
        {
            "op_id": "eid of the IoEnqueue record",
            "future": "IoFuture address (reused by later IOs)",
            "processor": "processor whose ring holds the SQE",
            "opcode": "io_uring opcode",
            "fd": "file descriptor",
            "enqueue_ns": "IoEnqueue time",
            "complete_eid": "the IoComplete record; NULL unless quality is ok",
            "complete_ns": "IoComplete time (the completion drain that saw the CQE)",
            "completed_by_cpu": "CPU of the thread that drained the CQE; differs from processor when a steal helper drained it",
            "result": "CQE result",
            "latency_ns": "complete_ns - enqueue_ns: queue before submit + kernel + wait for the drain",
            "enqueue_run_id": "run that issued the IO",
            "quality": "ok;"
            " unproven when the records support it but the dump does not prove its coverage (meta coverage unknown);"
            " right_open when the dump has no completion; ambiguous when a later IoEnqueue reused the future and "
            "processor first, a ring may have lost records after the enqueue (meta io_complete_from_ns), or the "
            "enqueue and the completion have equal TSC values in different rings; cut when IO, IoEnqueue or "
            "IoComplete was not proven recorded between them",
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
            "end_ns": "Unpark time; NULL unless quality is ok",
            "outcome": "WOKEN or EXPIRED; NULL unless quality is ok",
            "quality": "ok;"
            " unproven when the records support it but the dump does not prove its coverage (meta coverage unknown);"
            " right_open when the ring ends inside the park; cut when SCHED, Park or Unpark was not proven "
            "recorded, the ring changed owner, or another Park came before the Unpark",
        },
    ),
    "verdict_link": (
        "one row per VOTE grow whose window verdict is proven; width_change.verdict_eid reads it",
        {
            "change_eid": "the Grow record",
            "verdict_eid": "the one GROW WindowVerdict before it in the same ring and epoch, with the same raw "
            "cycles and target from + 1, linked to no other grow, while WindowVerdict was recorded",
        },
    ),
    "width_change": (
        "view: one row per Grow or Shrink, with the window verdict that voted a VOTE grow; a view of records, "
        "so it has no quality",
        {
            "ts_ns": "time of the change",
            "change": "grow or shrink",
            "from_width": "width before",
            "to_width": "width after",
            "processor": "producer of a grow, the shrinking processor of a shrink",
            "started": "the processor a grow started; NULL for a shrink and in a dump whose Grow has no started "
            "argument",
            "door": "VOTE, BACKLOG or STANDBY for a grow",
            "verdict_eid": "for a VOTE grow, the GROW WindowVerdict of the same ring and epoch with the same raw "
            "cycles and target from_width + 1 (the scheduler writes both with one TSC value); NULL when there is "
            "not exactly one, or WindowVerdict was not recorded then",
        },
    ),
    "doc": ("one row per derived table and column: grain and meaning", {}),
    "recipe": ("one row per stored query; ./bb trace report DB NAME runs it", {}),
}

# The fact qualities the stored queries count: ok, and unproven in a dump whose coverage is not known.
SUPPORTED = "IN ('ok', 'unproven')"
# The labels of a ready wait's waker and holder: the quality first, so a candidate whose attribution is not
# supported reads unknown; no fiber and idle only when the absence is supported.
WAKER_LABEL = f"CASE WHEN w.waker_quality {SUPPORTED} THEN coalesce(wf.label, 'no fiber') ELSE 'unknown' END"
HOLDER_LABEL = (
    "CASE WHEN w.holder_quality = 'none' THEN 'shared queue' "
    f"WHEN w.holder_quality {SUPPORTED} THEN coalesce(hf.label, 'idle') ELSE w.holder_quality END"
)

# Stored queries: name, the question it answers, the SQL. A :fiber parameter takes --fiber.
RECIPES: list[tuple[str, str, str]] = [
    (
        "deep-passes",
        "Which fibers ran in dispatch passes deeper than 18 (the passes that win the width grow vote)?",
        f"""SELECT p.exec_cpu, count(DISTINCT p.pass_id) AS passes, round(avg(p.dispatched), 1) AS avg_depth,
       f.label AS fiber, f.name, count(*) AS runs, group_concat(DISTINCT p.quality) AS quality
FROM dispatch_pass p JOIN fiber_run r USING(pass_id) JOIN fiber f USING(fiber_id)
WHERE p.dispatched > 18 AND p.quality {SUPPORTED}
GROUP BY p.exec_cpu, f.fiber_id ORDER BY runs DESC LIMIT 30""",
    ),
    (
        "pass-fibers",
        "How many distinct fibers do deep passes run?",
        f"""SELECT distinct_fibers, count(*) AS passes, round(avg(dispatched), 1) AS avg_depth,
       group_concat(DISTINCT quality) AS quality
FROM dispatch_pass WHERE dispatched > 18 AND quality {SUPPORTED} GROUP BY distinct_fibers ORDER BY distinct_fibers""",
    ),
    (
        "ready-p99",
        "Ready-to-run wait per executing CPU: count, p50, p99, max (ns).",
        f"""WITH w AS (
  SELECT r.exec_cpu, w.wait_ns,
         row_number() OVER (PARTITION BY r.exec_cpu ORDER BY w.wait_ns) AS i,
         count(*) OVER (PARTITION BY r.exec_cpu) AS n
  FROM ready_wait w JOIN fiber_run r USING(run_id) WHERE w.quality {SUPPORTED})
SELECT exec_cpu, n,
       max(CASE WHEN i = (n + 1) / 2 THEN wait_ns END) AS p50_ns,
       max(CASE WHEN i = (99 * n + 99) / 100 THEN wait_ns END) AS p99_ns,
       max(wait_ns) AS max_ns
FROM w GROUP BY exec_cpu ORDER BY exec_cpu""",
    ),
    (
        "wakers",
        "What woke fiber :fiber before each of its runs (use --fiber CPU:COUNTER)?",
        f"""SELECT r.run_id, r.start_ns, r.exec_cpu, r.source, w.wait_ns, w.enqueue_kind,
       {WAKER_LABEL} AS waker, w.waker_quality, w.wake_eid IS NOT NULL AS woke_while_suspending,
       w.quality AS wait_quality, w.holder_quality, r.end_kind, r.callback_name
FROM fiber f JOIN fiber_run r USING(fiber_id)
LEFT JOIN ready_wait w USING(run_id) LEFT JOIN fiber wf ON wf.fiber_id = w.waker_fiber_id
WHERE f.label = :fiber ORDER BY r.run_id LIMIT 50""",
    ),
    (
        "long-waits",
        "The longest ready-to-run waits: what the fiber waited behind on its target CPU, and how the wait ended.",
        f"""SELECT w.wait_ns, f.label AS fiber, f.name, w.enqueue_kind, w.target_cpu,
       {WAKER_LABEL} AS waker, w.waker_quality, {HOLDER_LABEL} AS holder, hf.name AS holder_name,
       w.holder_quality, h.end_ns - h.start_ns AS holder_run_ns, r.source AS ended_by, r.exec_cpu AS ran_on,
       r.victim_cpu, w.quality
FROM ready_wait w JOIN fiber_run r USING(run_id) JOIN fiber f ON f.fiber_id = w.fiber_id
LEFT JOIN fiber wf ON wf.fiber_id = w.waker_fiber_id
LEFT JOIN fiber_run h ON h.run_id = w.holder_run_id LEFT JOIN fiber hf ON hf.fiber_id = h.fiber_id
WHERE w.quality {SUPPORTED} ORDER BY w.wait_ns DESC LIMIT 30""",
    ),
    (
        "wake-pairs",
        "Which fiber wakes which, and on which CPU (top pairs; waker_quality unproven in a dump whose coverage "
        "is not known)?",
        f"""SELECT wf.label AS waker, f.label AS wakee, r.exec_cpu, w.waker_quality, count(*) AS wakes,
       round(avg(w.wait_ns)) AS avg_wait_ns
FROM ready_wait w JOIN fiber_run r USING(run_id) JOIN fiber f ON f.fiber_id = w.fiber_id
JOIN fiber wf ON wf.fiber_id = w.waker_fiber_id
WHERE w.quality {SUPPORTED} AND w.waker_quality {SUPPORTED}
GROUP BY w.waker_fiber_id, w.fiber_id, r.exec_cpu, w.waker_quality ORDER BY wakes DESC LIMIT 20""",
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
        f"""SELECT opcode, count(*) AS ops, round(avg(latency_ns)) AS avg_ns, max(latency_ns) AS max_ns,
       sum(completed_by_cpu <> processor) AS drained_by_helper
FROM io_op WHERE quality {SUPPORTED} GROUP BY opcode ORDER BY ops DESC""",
    ),
    (
        "suspend-reasons",
        "Suspend reasons (callback) by run count, and the time off the CPU until the enqueue the facts pair with "
        "the switch-out (measured: the suspensions with one).",
        f"""SELECT coalesce(r.callback_name, printf('0x%x', r.callback)) AS reason, count(*) AS suspends,
       count(w.run_id) AS measured, sum(w.suspended_ns) AS off_cpu_ns
FROM fiber_run r
LEFT JOIN ready_wait w ON w.suspended_run_id = r.run_id AND w.quality {SUPPORTED}
WHERE r.end_kind = 'switch_out' GROUP BY reason ORDER BY suspends DESC LIMIT 20""",
    ),
    (
        "cpu-time",
        "Per scheduler CPU: time running fibers and time parked, over the span its records other than "
        "ThreadAttach cover; a run or park open at the end counts up to the ring's last record.",
        f"""WITH span AS (
  SELECT e.ring_id, min(e.ts_ns) AS first_ns, max(e.ts_ns) AS last_ns, max(e.ts_ns) - min(e.ts_ns) AS ns
  FROM event e JOIN event_type t USING(type_id)
  WHERE NOT (t.provider = 'Trace' AND t.name = 'ThreadAttach') GROUP BY e.ring_id),
run AS (SELECT ring_id, sum(coalesce(end_ns, last_ns) - start_ns) AS ns FROM fiber_run
        WHERE quality {SUPPORTED} OR quality = 'right_open' GROUP BY ring_id),
park AS (SELECT p.ring_id, sum(coalesce(p.end_ns, s.last_ns) - p.start_ns) AS ns
         FROM park_interval p JOIN span s USING(ring_id)
         WHERE p.quality {SUPPORTED} OR p.quality = 'right_open' GROUP BY p.ring_id)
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


def _get_view_names(events: dict[int, Event]) -> dict[int, str]:
    """The typed view name of each event, ev_<provider>_<event>; a name already taken, case-insensitively as
    SQLite compares names, gets the event id as suffix, and a further number while that is taken too.
    """
    names: dict[int, str] = {}
    taken: set[str] = set()
    for event in sorted(events.values(), key=lambda item: item.id):
        base = f"ev_{_snake(event.provider)}_{_snake(event.name)}"
        name = base
        suffix = 0
        while name.lower() in taken:
            suffix += 1
            name = f"{base}_{event.id}" + (f"_{suffix}" if suffix > 1 else "")
        taken.add(name.lower())
        names[event.id] = name
    return names


def _quote_literal(text: str) -> str:
    """text as an SQL string literal."""
    return "'" + text.replace("'", "''") + "'"


def _quote_name(name: str) -> str:
    """name as an SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def _get_fiber_label_sql(column: str) -> str:
    """SQL for the label of a FiberId column, as fiber_label writes it."""
    return (
        f"(({column} >> 46) & 1023) || ':' || ({column} & 70368744177663) || "
        f"CASE WHEN ({column} >> 56) & 255 THEN '/c' || (({column} >> 56) & 255) ELSE '' END"
    )


# The columns every typed view takes from event; an argument of the same name gets the arg_ prefix.
VIEW_EVENT_COLUMNS = (
    "eid",
    "ring_id",
    "slot",
    "epoch_id",
    "cycles",
    "ts_ns",
    "cpu",
    "actor_run_id",
)


def _get_text_groups(event: Event) -> list[tuple[str, list[int]]]:
    """The text arguments of event as (name, positions): contiguous parts base0, base1, ... form one value
    base, as display_args joins them; a name of digits only stays itself."""
    groups: list[tuple[str, list[int]]] = []
    previous_text = False
    for position, arg in enumerate(event.args):
        if arg.type != "text":
            previous_text = False
            continue
        base = arg.name.rstrip("0123456789") or arg.name
        if previous_text and groups[-1][0] == base and arg.name != base + "0":
            groups[-1][1].append(position)
        else:
            groups.append((base, [position]))
        previous_text = True
    return groups


def get_view_columns(event: Event) -> list[tuple[str, str, int]]:
    """The (SQL expression, column name, argument position) of each argument column of the typed view of
    event. Payload table column aN holds argument N; a name taken by an event column or an earlier column
    gets the arg_ prefix; a text value names the position of its first part."""
    taken = set(VIEW_EVENT_COLUMNS)
    columns: list[tuple[str, str, int]] = []

    def add(expression: str, name: str, position: int) -> None:
        while name.lower() in taken:
            name = "arg_" + name
        taken.add(name.lower())
        columns.append((expression, name, position))

    for position, arg in enumerate(event.args):
        column = f"p.a{position}"
        if arg.type == "enum" and arg.enum_names:
            cases = " ".join(
                f"WHEN {code} THEN {_quote_literal(label)}"
                for code, label in enumerate(arg.enum_names)
            )
            add(f"CASE {column} {cases} ELSE {column} END", arg.name, position)
        elif arg.type == "fiber":
            add(column, arg.name, position)
            add(_get_fiber_label_sql(column), arg.name + "_label", position)
        elif arg.type == "pointer":
            add(column, arg.name, position)
            add(f"printf('0x%x', {column})", arg.name + "_hex", position)
        elif arg.type == "cpu":
            add(f"NULLIF({column}, {INVALID_PROCESSOR})", arg.name, position)
        elif arg.type != "text":
            add(column, arg.name, position)
    for base, positions in _get_text_groups(event):
        expression = " || ".join(
            f"coalesce(p.a{position}, '')" for position in positions
        )
        add(expression, base, positions[0])
    return columns


def _create_event_tables(
    db: sqlite3.Connection, events: dict[int, Event], view_names: dict[int, str]
) -> None:
    for event in events.values():
        view = view_names[event.id]
        table = "p_" + view[3:]
        columns = "".join(
            f', a{position} {"TEXT" if arg.type == "text" else "INTEGER"}'
            for position, arg in enumerate(event.args)
        )
        db.execute(
            f"CREATE TABLE {_quote_name(table)} (eid INTEGER PRIMARY KEY{columns})"
        )
        select_list = "".join(
            f", {expression} AS {_quote_name(name)}"
            for expression, name, _ in get_view_columns(event)
        )
        db.execute(
            f"CREATE VIEW {_quote_name(view)} AS SELECT e.eid, e.ring_id, e.slot, e.epoch_id, e.cycles, "
            f"e.ts_ns, e.cpu, e.actor_run_id{select_list} FROM {_quote_name(table)} p JOIN event e USING(eid)"
        )


TABLES = """
    PRAGMA journal_mode = OFF;
    PRAGMA synchronous = OFF;
    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE ring(ring_id INTEGER PRIMARY KEY, kind TEXT, processor INTEGER, thread_id INTEGER,
                      capacity INTEGER, slots INTEGER, first_slot INTEGER, valid_from_slot INTEGER,
                      owner_start_slot INTEGER, dropped_continuation INTEGER, dropped_before_capture INTEGER);
    CREATE TABLE ring_epoch(epoch_id INTEGER PRIMARY KEY, ring_id INTEGER, first_slot INTEGER, kind TEXT,
                            thread_id INTEGER, processor INTEGER, attach_eid INTEGER, quality TEXT);
    CREATE TABLE mask_change(change_id INTEGER PRIMARY KEY, ts_ns INTEGER, kind TEXT, groups INTEGER,
                             group_names TEXT, type_id INTEGER, enabled INTEGER, published_ns INTEGER);
    CREATE TABLE event_type(type_id INTEGER PRIMARY KEY, provider TEXT, name TEXT, grp TEXT, slots INTEGER,
                            view TEXT, disabled INTEGER);
    CREATE TABLE arg_def(type_id INTEGER, pos INTEGER, name TEXT, type TEXT, bits INTEGER, view_column TEXT,
                         PRIMARY KEY(type_id, pos));
    CREATE TABLE enum_label(type_id INTEGER, pos INTEGER, code INTEGER, label TEXT,
                            PRIMARY KEY(type_id, pos, code));
    CREATE TABLE fiber(fiber_id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, entry INTEGER,
                       entry_name TEXT, cpu INTEGER, counter INTEGER, category INTEGER);
    CREATE TABLE event(eid INTEGER PRIMARY KEY, ring_id INTEGER, slot INTEGER, epoch_id INTEGER, type_id INTEGER,
                       cycles INTEGER, ts_ns INTEGER, cpu INTEGER, actor_run_id INTEGER);
    CREATE TABLE fiber_run(run_id INTEGER PRIMARY KEY, fiber_id INTEGER, ring_id INTEGER, epoch_id INTEGER,
                           exec_cpu INTEGER, source TEXT, victim_cpu INTEGER, pass_id INTEGER, start_ns INTEGER,
                           end_ns INTEGER, last_ns INTEGER, end_kind TEXT, callback INTEGER, callback_name TEXT,
                           result INTEGER, quality TEXT);
    CREATE TABLE ready_wait(run_id INTEGER PRIMARY KEY, fiber_id INTEGER, enqueue_eid INTEGER,
                            enqueue_kind TEXT, target_cpu INTEGER, enqueue_actor_run_id INTEGER,
                            waker_run_id INTEGER, waker_fiber_id INTEGER, waker_quality TEXT, wake_eid INTEGER,
                            holder_run_id INTEGER, holder_fiber_id INTEGER, holder_quality TEXT,
                            enqueue_ns INTEGER, run_ns INTEGER, wait_ns INTEGER, quality TEXT,
                            suspended_run_id INTEGER, suspended_ns INTEGER);
    CREATE TABLE dispatch_pass(pass_id INTEGER PRIMARY KEY, ring_id INTEGER, exec_cpu INTEGER,
                               dispatched INTEGER, members INTEGER, distinct_fibers INTEGER,
                               first_run_ns INTEGER, end_ns INTEGER, quality TEXT);
    CREATE TABLE io_op(op_id INTEGER PRIMARY KEY, future INTEGER, processor INTEGER, opcode INTEGER, fd INTEGER,
                       enqueue_ns INTEGER, complete_eid INTEGER, complete_ns INTEGER, completed_by_cpu INTEGER,
                       result INTEGER, latency_ns INTEGER, enqueue_run_id INTEGER, quality TEXT);
    CREATE TABLE park_interval(park_eid INTEGER PRIMARY KEY, ring_id INTEGER, exec_cpu INTEGER, kind TEXT,
                               wait_ns INTEGER, start_ns INTEGER, end_ns INTEGER, outcome TEXT, quality TEXT);
    CREATE TABLE doc(object TEXT, column_name TEXT, meaning TEXT, PRIMARY KEY(object, column_name));
    CREATE TABLE recipe(name TEXT PRIMARY KEY, question TEXT, sql_text TEXT);
"""

INDEXES = """
    CREATE INDEX event_by_type ON event(type_id, eid);
    CREATE INDEX event_by_actor ON event(actor_run_id);
    CREATE INDEX event_by_ring ON event(ring_id, slot);
    CREATE INDEX run_by_fiber ON fiber_run(fiber_id, run_id);
    CREATE INDEX run_by_pass ON fiber_run(pass_id);
    CREATE INDEX wait_by_waker ON ready_wait(waker_fiber_id);
    CREATE INDEX wait_by_suspended_run ON ready_wait(suspended_run_id);
"""


def format_enum(record: Record, name: str) -> str:
    """The enumerator name of the enum argument name of record."""
    value = record.get(name)
    arg = record.event.args[record.event.position[name]]
    return arg.enum_names[value] if value < len(arg.enum_names) else str(value)


def _get_run_id(run: Run | None) -> int | None:
    return run.record.eid if run is not None else None


def _get_fiber_id(run: Run | None) -> int | None:
    return _signed(run.fiber) if run is not None else None


def _get_offset_ns(dump: Dump, cycles: int, origin: int) -> str:
    return str(dump.to_ns(cycles) - origin) if cycles else ""


def _write_meta(db: sqlite3.Connection, dump: Dump, facts: Facts, origin: int) -> None:
    if not dump.history_entries:
        mask_history = "absent"
    elif dump.is_history_truncated():
        mask_history = "partial"
    else:
        mask_history = "complete"
    db.executemany(
        "INSERT INTO meta VALUES (?, ?)",
        [
            ("schema_version", str(SCHEMA_VERSION)),
            ("tsc_frequency", str(dump.frequency)),
            ("origin_ns", str(origin)),
            ("records", str(len(dump.records))),
            ("mask_history", mask_history),
            ("coverage", "known" if facts.coverage.known else "unknown"),
            ("snapshot_ns", _get_offset_ns(dump, dump.snapshot_cycles, origin)),
            ("capture_start_ns", _get_offset_ns(dump, dump.capture_cycles, origin)),
            ("complete_from_ns", _get_offset_ns(dump, facts.complete_from, origin)),
            (
                "io_complete_from_ns",
                _get_offset_ns(dump, facts.io_complete_from, origin),
            ),
            ("dropped_continuation", str(dump.count_dropped_continuation())),
            ("dropped_before_capture", str(dump.count_dropped_before_capture())),
            ("unknown_records", str(dump.unknown_records)),
            ("io_unmatched_completions", str(facts.io_unmatched)),
            ("missing_buffers", str(dump.missing_buffers)),
        ],
    )
    group_names = {bit: name for bit, (_, name) in dump.groups.items()}
    changes: list[tuple[int, str, int | None, int | None, int | None, int]] = [
        (cycles, "groups", mask, None, None, published)
        for (cycles, mask), published in zip(
            dump.mask_history, dump.mask_published + [0] * len(dump.mask_history)
        )
    ]
    changes += [
        (cycles, "switch", None, event_id, int(enabled), published)
        for (cycles, event_id, enabled), published in zip(
            dump.event_switches,
            dump.switch_published + [0] * len(dump.event_switches),
        )
    ]
    changes.sort(key=lambda change: change[0])
    db.executemany(
        "INSERT INTO mask_change VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                change_id,
                dump.to_ns(cycles) - origin,
                kind,
                _signed(mask) if mask is not None else None,
                (
                    ",".join(
                        name
                        for bit, name in sorted(group_names.items())
                        if mask >> bit & 1
                    )
                    if mask is not None
                    else None
                ),
                event_id,
                enabled,
                dump.to_ns(published) - origin if published else None,
            )
            for change_id, (
                cycles,
                kind,
                mask,
                event_id,
                enabled,
                published,
            ) in enumerate(changes)
        ],
    )


def _write_rings(db: sqlite3.Connection, dump: Dump) -> None:
    db.executemany(
        f"INSERT INTO ring VALUES ({', '.join('?' * 11)})",
        [
            (
                buffer.index,
                buffer.kind,
                buffer.processor if buffer.kind == "scheduler" else None,
                buffer.thread_id,
                buffer.capacity,
                buffer.slots,
                buffer.first_slot,
                buffer.valid_from,
                buffer.owner_start,
                buffer.dropped_continuation,
                buffer.dropped_before_capture,
            )
            for buffer in dump.buffers
        ],
    )
    db.executemany(
        "INSERT INTO ring_epoch VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                epoch.epoch_id,
                epoch.ring,
                epoch.first_slot,
                epoch.kind,
                epoch.thread_id,
                epoch.processor,
                epoch.attach_eid,
                epoch.quality,
            )
            for epoch in dump.epochs
        ],
    )


def _get_disabled(dump: Dump, event_id: int) -> int | None:
    """1 when the dump lists the event as disabled; 0 when it lists every disabled event (a snapshot dump
    without disabled-overflow) and not this one; NULL when the dump's list may be incomplete.
    """
    if event_id in dump.disabled_events:
        return 1
    if dump.snapshot_cycles and not dump.disabled_overflow:
        return 0
    return None


def _write_schema(
    db: sqlite3.Connection, dump: Dump, view_names: dict[int, str]
) -> None:
    for event in dump.events.values():
        db.execute(
            "INSERT INTO event_type VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                event.id,
                event.provider,
                event.name,
                event.group,
                event.slots,
                view_names[event.id],
                _get_disabled(dump, event.id),
            ),
        )
        view_columns: dict[int, str] = {}
        for _, name, position in get_view_columns(event):
            view_columns.setdefault(position, name)
        for pos, arg in enumerate(event.args):
            db.execute(
                "INSERT INTO arg_def VALUES (?, ?, ?, ?, ?, ?)",
                (event.id, pos, arg.name, arg.type, arg.bits, view_columns.get(pos)),
            )
            for code, label in enumerate(arg.enum_names):
                db.execute(
                    "INSERT INTO enum_label VALUES (?, ?, ?, ?)",
                    (event.id, pos, code, label),
                )
    db.executemany(
        "INSERT INTO event_type VALUES (?, '', ?, '', 1, NULL, NULL)",
        [(event.id, event.name) for event in dump.unknown_events.values()],
    )
    _create_event_tables(db, dump.events, view_names)


def _write_events(
    db: sqlite3.Connection, dump: Dump, facts: Facts, origin: int
) -> None:
    event_rows: list[tuple[object, ...]] = []
    payloads: dict[str, list[tuple[object, ...]]] = {}
    tables = {
        event_id: "p_" + view[3:]
        for event_id, view in _get_view_names(dump.events).items()
    }
    fibers: set[int] = set()
    entries: dict[int, int] = {}
    actor = facts.actor
    for record in dump.records:
        run = actor[record.eid]
        event_rows.append(
            (
                record.eid,
                record.buffer,
                record.slot,
                record.epoch,
                record.event.id,
                _signed(record.cycles),
                record.ns - origin,
                record.cpu,
                run.record.eid if run is not None else None,
            )
        )
        if record.event.id not in tables:
            continue
        values: list[object] = [record.eid]
        for arg, value in zip(record.event.args, record.values):
            if arg.type == "text":
                values.append(decode_text(value))
                continue
            if arg.type == "fiber":
                fibers.add(value)
            values.append(_signed(value))
        payloads.setdefault(tables[record.event.id], []).append(tuple(values))
        if record.event.role == "FiberCreate" and "entry" in record.event.position:
            entries.setdefault(record.get("fiber"), record.get("entry"))
    db.executemany(f"INSERT INTO event VALUES ({', '.join('?' * 9)})", event_rows)
    for table, rows in payloads.items():
        marks = ", ".join("?" * len(rows[0]))
        db.executemany(f"INSERT INTO {_quote_name(table)} VALUES ({marks})", rows)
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


def _write_facts(db: sqlite3.Connection, facts: Facts, origin: int) -> None:
    run_by_end = {run.end.eid: run for run in facts.runs if run.end is not None}
    run_rows: list[tuple[object, ...]] = []
    for run in facts.runs:
        end = run.end
        switch_out = end is not None and end.event.role == "FiberSwitchOut"
        callback = end.get("callback") if end is not None and switch_out else None
        run_rows.append(
            (
                run.record.eid,
                _signed(run.fiber),
                run.record.buffer,
                run.epoch.epoch_id,
                run.record.cpu,
                run.source,
                run.victim,
                run.pass_record.eid if run.pass_record is not None else None,
                run.record.ns - origin,
                end.ns - origin if end is not None else None,
                run.last.ns - origin,
                None if end is None else "switch_out" if switch_out else "stop",
                _signed(callback) if callback is not None else None,
                (
                    POINTER_NAMES.get(callback, "").split("(")[0] or None
                    if callback is not None
                    else None
                ),
                end.get("result") if end is not None and not switch_out else None,
                run.quality,
            )
        )
    db.executemany(f"INSERT INTO fiber_run VALUES ({', '.join('?' * 16)})", run_rows)

    db.executemany(
        f"INSERT INTO ready_wait VALUES ({', '.join('?' * 19)})",
        [
            (
                wait.run.record.eid,
                _signed(wait.run.fiber),
                wait.enqueue.eid,
                format_enum(wait.enqueue, "kind"),
                wait.target,
                _get_run_id(wait.actor),
                _get_run_id(wait.waker),
                _get_fiber_id(wait.waker),
                wait.waker_quality,
                wait.wake.eid if wait.wake is not None else None,
                _get_run_id(wait.holder),
                _get_fiber_id(wait.holder),
                wait.holder_quality,
                wait.enqueue.ns - origin,
                wait.run.record.ns - origin,
                wait.run.record.ns - wait.enqueue.ns,
                wait.quality,
                (
                    _get_run_id(run_by_end.get(wait.switch_out.eid))
                    if wait.switch_out
                    else None
                ),
                wait.enqueue.ns - wait.switch_out.ns if wait.switch_out else None,
            )
            for wait in facts.ready_waits
        ],
    )
    db.executemany(
        f"INSERT INTO dispatch_pass VALUES ({', '.join('?' * 9)})",
        [
            (
                item.record.eid,
                item.record.buffer,
                item.epoch.processor,
                item.dispatched,
                len(item.members),
                len({member.fiber for member in item.members}),
                item.members[0].record.ns - origin if item.members else None,
                item.record.ns - origin,
                item.quality,
            )
            for item in facts.passes
        ],
    )
    io_rows: list[tuple[object, ...]] = []
    for op in facts.io_ops:
        complete = op.complete
        io_rows.append(
            (
                op.enqueue.eid,
                _signed(op.future),
                op.processor,
                op.enqueue.get("opcode"),
                op.enqueue.get("fd"),
                op.enqueue.ns - origin,
                complete.eid if complete is not None else None,
                complete.ns - origin if complete is not None else None,
                complete.cpu if complete is not None else None,
                complete.get("result") if complete is not None else None,
                complete.ns - op.enqueue.ns if complete is not None else None,
                _get_run_id(op.actor),
                op.quality,
            )
        )
    db.executemany(f"INSERT INTO io_op VALUES ({', '.join('?' * 13)})", io_rows)
    db.executemany(
        f"INSERT INTO park_interval VALUES ({', '.join('?' * 9)})",
        [
            (
                park.record.eid,
                park.record.buffer,
                park.epoch.processor,
                format_enum(park.record, "kind"),
                park.record.get("waitNs"),
                park.record.ns - origin,
                park.end.ns - origin if park.end is not None else None,
                format_enum(park.end, "outcome") if park.end is not None else None,
                park.quality,
            )
            for park in facts.parks
        ],
    )


def _get_verdict_links(dump: Dump, facts: Facts) -> list[tuple[int, int]]:
    """(Grow eid, WindowVerdict eid) of each VOTE grow whose verdict is proven: the one GROW verdict before
    it in the same ring and epoch, with the same raw cycles and target from + 1, while WindowVerdict was
    recorded, and a candidate of no other grow. Contradictory input stays unlinked."""
    verdicts: dict[tuple[int, int, int], list[Record]] = {}
    grows: list[Record] = []
    for record in dump.records:
        role = record.event.role
        if role == "WindowVerdict":
            key = (record.buffer, record.epoch, record.cycles)
            verdicts.setdefault(key, []).append(record)
        elif role == "Grow" and format_enum(record, "door") == "VOTE":
            grows.append(record)
    candidates: dict[int, list[Record]] = {}
    claims: dict[int, int] = {}
    for grow in grows:
        if facts.coverage.has_gap(
            "verdict", grow.cycles, grow.cycles, ((grow.buffer, "verdict"),)
        ):
            continue
        matches = [
            verdict
            for verdict in verdicts.get((grow.buffer, grow.epoch, grow.cycles), [])
            if verdict.slot < grow.slot
            and format_enum(verdict, "action") == "GROW"
            and "target" in verdict.event.position
            and verdict.get("target") == grow.get("from") + 1
        ]
        candidates[grow.eid] = matches
        for verdict in matches:
            claims[verdict.eid] = claims.get(verdict.eid, 0) + 1
    return [
        (grow_eid, matches[0].eid)
        for grow_eid, matches in candidates.items()
        if len(matches) == 1 and claims[matches[0].eid] == 1
    ]


def _write_width_change(db: sqlite3.Connection, dump: Dump, facts: Facts) -> None:
    roles = {
        dump.events[event_id].role: view
        for event_id, view in _get_view_names(dump.events).items()
        if dump.events[event_id].role
    }
    if not {"Grow", "Shrink"} <= roles.keys():
        return
    grow = next(event for event in dump.events.values() if event.role == "Grow")
    # The processor a grow started; NULL in a dump whose Grow has no started argument.
    started = "g.started" if "started" in grow.position else "NULL"
    db.executescript(
        "CREATE TABLE verdict_link(change_eid INTEGER PRIMARY KEY, verdict_eid INTEGER);"
    )
    db.executemany(
        "INSERT INTO verdict_link VALUES (?, ?)", _get_verdict_links(dump, facts)
    )
    db.execute(
        f"""CREATE VIEW width_change AS
        SELECT g.eid AS change_eid, g.ts_ns, 'grow' AS change, g."from" AS from_width, g."from" + 1 AS to_width,
               g.producer AS processor, {started} AS started, g.door,
               (SELECT l.verdict_eid FROM verdict_link l WHERE l.change_eid = g.eid) AS verdict_eid
        FROM {_quote_name(roles["Grow"])} g
        UNION ALL
        SELECT s.eid, s.ts_ns, 'shrink', s."from", s."to", s.processor, NULL, NULL, NULL FROM {_quote_name(roles["Shrink"])} s"""
    )


def _write_index(db: sqlite3.Connection, dump: Dump) -> None:
    db.executescript(TABLES)
    facts = build_facts(dump)
    origin = dump.records[0].ns if dump.records else 0
    _write_meta(db, dump, facts, origin)
    _write_rings(db, dump)
    _write_schema(db, dump, _get_view_names(dump.events))
    _write_events(db, dump, facts, origin)
    _write_facts(db, facts, origin)

    _write_width_change(db, dump, facts)

    for table, (grain, columns) in DOCS.items():
        db.execute("INSERT INTO doc VALUES (?, '', ?)", (table, grain))
        for column, meaning in columns.items():
            db.execute("INSERT INTO doc VALUES (?, ?, ?)", (table, column, meaning))
    db.executemany("INSERT INTO recipe VALUES (?, ?, ?)", RECIPES)
    db.executescript(INDEXES)
    db.commit()


def build_index(dump: Dump, path: str) -> None:
    """Write the SQLite index of dump to path. It is built in a temporary file next to path, which replaces
    path only when the index is complete."""
    directory = os.path.dirname(os.path.abspath(path))
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory
    )
    os.close(descriptor)
    try:
        db = sqlite3.connect(temporary)
        try:
            _write_index(db, dump)
        finally:
            db.close()
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def cmd_trace_index(path: str, params: TraceParams) -> None:
    """Build the SQLite index of a dump: ./bb trace index DUMP [--output DB] [--binary EXE]."""
    output = params.output or os.path.splitext(path)[0] + ".sqlite"
    check_output_path(path, output)
    dump = read_dump(path)
    load_symbols(dump, params.binary)
    load_fiber_names(dump)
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
    uri = "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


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
    try:
        _describe(_open(path), table)
    except sqlite3.Error as error:
        log.error("could not describe %s: %s", table or path, error)
        sys.exit(1)


def _describe(db: sqlite3.Connection, table: str) -> None:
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
    columns = db.execute(f"SELECT * FROM {_quote_name(table)} LIMIT 0").description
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
    try:
        _print_rows(db.execute(row[1], {"fiber": params.fiber}), params.limit)
    except sqlite3.Error as error:
        log.error("stored query %s failed on this index: %s", name, error)
        sys.exit(1)
