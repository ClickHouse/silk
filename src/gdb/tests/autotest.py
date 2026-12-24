"""
GDB automation script for fiber.py integration tests.

Loaded by CTest via:
  gdb --batch -q
      -ex "source src/gdb/fiber.py"
      -ex "source src/gdb/tests/autotest.py"
      ./build/debug/bin/gdb-test

fiber.py must already be sourced before this script runs.

Exits GDB with code 0 on success, 1 on any failure.
"""

import gdb
import os
import re
import struct

# GDB Python scripts share a single interpreter namespace.  _fiber_val is
# defined by fiber.py; its absence means fiber.py was not sourced first.
if "_fiber_val" not in globals():
    print("FATAL: fiber.py was not sourced before autotest.py")
    gdb.execute("set confirm off")
    gdb.execute("quit 1")

_failures = []


def _fail(msg):
    _failures.append(msg)
    print(f"FAIL: {msg}")


def _check(condition, msg, dump=None):
    if condition:
        print(f"PASS: {msg}")
    else:
        _fail(msg)
        if dump is not None:
            print(f"---- command output ----\n{dump}---- end command output ----")


def _run_tests():
    # ── fiber-list ────────────────────────────────────────────────────────────

    out = gdb.execute("fiber-list", to_string=True)

    _check("RUNNING" in out, "fiber-list: spinner appears as RUNNING", dump=out)

    n_suspended = out.count("SUSPENDED")
    # holder (waiting on g_release) + N_WAITERS (blocked on g_mutex) are all
    # SUSPENDED and visible via the per-CPU suspended lists.
    _check(
        n_suspended >= N_WAITERS + 1,
        f"fiber-list: at least {N_WAITERS + 1} SUSPENDED fibers, got {n_suspended}",
        dump=out,
    )

    # Extract one SUSPENDED fiber address (format: "  0x<16 hex>  SUSPENDED  ...")
    suspended_ptr = None
    for line in out.splitlines():
        m = re.search(r"(0x[0-9a-f]{16})\s+SUSPENDED", line)
        if m:
            suspended_ptr = m.group(1)
            break

    _check(
        suspended_ptr is not None,
        "fiber-list: parsed a SUSPENDED Fiber* address",
        dump=out,
    )
    if suspended_ptr is None:
        return  # cannot continue without an address

    # ── fiber-savecontext ─────────────────────────────────────────────────────

    out = gdb.execute("fiber-savecontext", to_string=True)
    _check("saved" in out, "fiber-savecontext: reports success")

    # ── fiber-switchcontext ───────────────────────────────────────────────────

    out = gdb.execute(f"fiber-switchcontext {suspended_ptr}", to_string=True)
    _check("switched to" in out, "fiber-switchcontext: reports success")

    out = gdb.execute("bt", to_string=True)
    frames = [l for l in out.splitlines() if l.strip().startswith("#")]
    _check(
        len(frames) >= 2, f"bt in fiber context: at least 2 frames, got {len(frames)}"
    )

    # ── fiber-restorecontext ──────────────────────────────────────────────────

    out = gdb.execute("fiber-restorecontext", to_string=True)
    _check("restored" in out, "fiber-restorecontext: reports success")

    out = gdb.execute("bt", to_string=True)
    _check(
        "sleep" in out or "main" in out,
        "bt after restorecontext: original stack visible",
    )

    # ── fiber-dump-sleep ────────────────────────────────────────────────────────

    out = gdb.execute("fiber-dump-sleep", to_string=True)
    _check("silk sleep state" in out, "fiber-dump-sleep: prints the sleep-state header")
    _check("sleepTree" in out, "fiber-dump-sleep: dumps a sleepTree section")

    sleep_futures = re.findall(r"SleepFuture 0x[0-9a-f]+", out)
    _check(
        len(sleep_futures) >= N_SLEEPERS,
        f"fiber-dump-sleep: at least {N_SLEEPERS} SleepFutures parked, got {len(sleep_futures)}",
    )
    _check("IN_TABLE" in out, "fiber-dump-sleep: a parked SleepFuture is IN_TABLE (sleepTree walk works)")
    _check("waiter=fiber 0x" in out, "fiber-dump-sleep: a parked SleepFuture's waiter decodes to a Fiber*")

    # cpu filter: a single processor index restricts output to that one section.
    out = gdb.execute("fiber-dump-sleep 0", to_string=True)
    sections = re.findall(r"cpu \d+ \(number", out)
    _check(
        len(sections) == 1,
        f"fiber-dump-sleep 0: restricts output to one processor, got {len(sections)}",
    )
    _check("cpu 0 (number" in out, "fiber-dump-sleep 0: shows the requested cpu")

    out = gdb.execute("fiber-dump-sleep notanumber", to_string=True)
    _check("must be an integer" in out, "fiber-dump-sleep: rejects a non-integer cpu")

    # ── fiber-dump-uring ────────────────────────────────────────────────────────

    out = gdb.execute("fiber-dump-uring", to_string=True)
    _check("io_uring" in out, "fiber-dump-uring: prints the io_uring state header")
    _check("cqReady" in out, "fiber-dump-uring: prints the ring table header")

    ring_rows = [l for l in out.splitlines() if re.match(r"\s+\d+\s+\S+\s+[01]\s+-?\d+\s+-?\d+", l)]
    _check(len(ring_rows) >= 1, f"fiber-dump-uring: lists at least one ring, got {len(ring_rows)}")

    out = gdb.execute("fiber-dump-uring 99999", to_string=True)
    _check("out of range" in out, "fiber-dump-uring: rejects an out-of-range cpu")

    # ── fiber-dump-scheduler ────────────────────────────────────────────────────

    out = gdb.execute("fiber-dump-scheduler", to_string=True)
    _check(
        "silk scheduler state" in out,
        "fiber-dump-scheduler: prints the scheduler-state header",
    )

    m = re.search(r"prefixCount: (\d+) of (\d+)", out)
    _check(m is not None, "fiber-dump-scheduler: prints prefixCount", dump=out)
    if m:
        prefix_count, prefix_total = int(m.group(1)), int(m.group(2))
        # The spinner keeps one processor busy, so the count never drops to zero.
        _check(
            1 <= prefix_count <= prefix_total,
            f"fiber-dump-scheduler: prefixCount {prefix_count} within 1..{prefix_total}",
            dump=out,
        )
    _check("prefixOrder:" in out, "fiber-dump-scheduler: prints prefixOrder", dump=out)

    # ── fiber-dump-counters ─────────────────────────────────────────────────────

    out = gdb.execute("fiber-dump-counters", to_string=True)
    _check(
        "silk perf counters" in out, "fiber-dump-counters: prints the counters header"
    )

    # spinner + holder + N_WAITERS waiters + N_SLEEPERS sleepers started; none
    # has finished at the breakpoint, so FiberStopped must still be zero.
    m = re.search(r"FiberStarted\s+(\d+)", out)
    started = int(m.group(1)) if m else -1
    _check(
        started >= N_WAITERS + N_SLEEPERS + 2,
        f"fiber-dump-counters: FiberStarted >= {N_WAITERS + N_SLEEPERS + 2}, got {started}",
        dump=out,
    )
    m = re.search(r"FiberStopped\s+(\d+)", out)
    stopped = int(m.group(1)) if m else -1
    _check(
        stopped == 0, f"fiber-dump-counters: FiberStopped is 0, got {stopped}", dump=out
    )

    out = gdb.execute("fiber-dump-counters 0", to_string=True)
    _check(
        "FiberStarted" in out,
        "fiber-dump-counters 0: single-cpu filter prints the table",
    )

    out = gdb.execute("fiber-dump-counters 99999", to_string=True)
    _check("out of range" in out, "fiber-dump-counters: rejects an out-of-range cpu")

    out = gdb.execute("fiber-dump-counters notanumber", to_string=True)
    _check(
        "must be an integer" in out, "fiber-dump-counters: rejects a non-integer cpu"
    )

    # --- fiber-dump-trace / fiber-trace-save / fiber-trace-groups ---------------

    if not bool(gdb.parse_and_eval("gdbTestTraceProbes")):
        # Built with bb configure --no-trace: the scheduler emits no events to read.
        print("PASS: fiber-dump-trace: skipped, probes compiled out")
        return

    out = gdb.execute("fiber-dump-trace --last 2000", to_string=True)
    creates = re.findall(r"FiberCreate\s+fiber=(\d+:\d+(?:/c\d+)?)", out)
    _check(
        len(creates) >= N_WAITERS + N_SLEEPERS + 2,
        f"fiber-dump-trace: FiberCreate for every started fiber, got {len(creates)}",
        dump=out,
    )
    _check("FiberRun" in out and "FiberSwitchOut" in out, "fiber-dump-trace: runs and switch-outs", dump=out)
    callbacks = re.findall(r"FiberSwitchOut\s+fiber=\S+\s+callback=(\S+)", out)
    _check(
        callbacks and not any(callback.startswith("0x") for callback in callbacks),
        f"fiber-dump-trace: suspend callbacks print as symbols, got {callbacks[:3]}",
        dump=out,
    )
    _check(
        re.search(r"FiberCreate\s+fiber=\d+:\d+\(\S+\)\s+entry=[^0\s]", out) is not None,
        "fiber-dump-trace: fibers print with their entry function name",
        dump=out,
    )

    if creates:
        out = gdb.execute(f"fiber-dump-trace --fiber {creates[0]}", to_string=True)
        lines = [line for line in out.splitlines() if line.strip()]
        _check(
            lines and all(f"fiber={creates[0]}" in line for line in lines),
            f"fiber-dump-trace --fiber: only the records of {creates[0]}",
            dump=out,
        )

    out = gdb.execute("fiber-dump-trace --last x", to_string=True)
    _check("bad argument" in out, "fiber-dump-trace: rejects a bad count")
    out = gdb.execute("fiber-dump-trace --last 0", to_string=True)
    _check("must be positive" in out, "fiber-dump-trace: rejects --last 0", dump=out)
    out = gdb.execute("fiber-dump-trace --fiber -1:5", to_string=True)
    _check("bad argument" in out, "fiber-dump-trace: rejects a negative fiber label", dump=out)

    path = "build/tmp/gdb-test.trace"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cutoffs = []
    state = gdb.parse_and_eval("silk::Tracer::state")
    for index in range(int(state["bufferCount"])):
        buffer = state["buffers"][index]
        capacity = int(buffer["slotMask"]) + 1
        write_index = int(_atomic_load(buffer["writeIndex"]))
        claim_index = int(_atomic_load(buffer["claimIndex"]))
        cutoffs.append(max(0, max(write_index, claim_index) - capacity))
    out = gdb.execute(f"fiber-trace-save {path}", to_string=True)
    with open(path, "rb") as dump:
        saved = dump.read()
    _check(saved[:8] == b"SILKTRC\0", "fiber-trace-save: writes a dump", dump=out)
    (anchor,) = struct.unpack_from("<Q", saved, 72)
    anchor_symbol = gdb.execute(f"info symbol {anchor}", to_string=True) if anchor else ""
    _check(
        "dump(int" in anchor_symbol,
        f"fiber-trace-save: writes the address of Tracer::dump(int, Error *) as anchor ({anchor_symbol.strip()})",
        dump=out,
    )
    schema_end = saved.index(b"\nend\n", 80) + len(b"\nend\n")
    _check(b"\nmask " in saved[80:schema_end], "fiber-trace-save: writes the group mask history", dump=out)
    _check(b"\nsnapshot " in saved[80:schema_end], "fiber-trace-save: writes the history snapshot", dump=out)
    footers = []
    offset = schema_end
    for _ in cutoffs:
        slots = struct.unpack_from("<Q", saved, offset + 8)[0]
        offset += 40 + slots * 32
        footers.append(struct.unpack_from("<Q", saved, offset)[0])
        offset += 8
    _check(
        offset == len(saved) and all(footer >= cutoff for footer, cutoff in zip(footers, cutoffs)),
        f"fiber-trace-save: every ring footer cuts the claimed slots ({footers[:4]} >= {cutoffs[:4]})",
        dump=out,
    )

    out = gdb.execute("fiber-trace-groups", to_string=True)
    _check("0xffffffffffffffff" in out, "fiber-trace-groups: shows the mask", dump=out)


def _run_mask_tests():
    """The fiber-trace-groups MASK checks: run at the prompt, since the command makes an inferior call, which
    gdb cannot make from inside a breakpoint stop method."""
    if not bool(gdb.parse_and_eval("gdbTestTraceProbes")):
        return
    state = gdb.parse_and_eval("silk::Tracer::state")
    count_before = int(state["maskChangeCount"])
    try:
        tsc_before = int(gdb.parse_and_eval("silk::Tsc::getCycles()"))
    except gdb.error:
        # Inlined everywhere (LTO): fiber-trace-groups falls back to the newest record and entry + 1.
        tsc_before = None
    out = gdb.execute("fiber-trace-groups 0x9", to_string=True)
    _check("0x9" in out, "fiber-trace-groups: sets the mask", dump=out)
    history = state["maskHistory"]
    size = history.type.range()[1] + 1
    change = history[count_before % size]
    _check(
        int(state["maskChangeCount"]) == count_before + 1
        and int(change["groupMask"]) == 9
        and int(change["kind"]) == 0
        and int(change["publishedCycles"]) == int(change["cycles"]),
        "fiber-trace-groups: records the change in the tracer's history",
        dump=out,
    )
    if tsc_before is None:
        print("PASS: fiber-trace-groups: TSC stamp check skipped, silk::Tsc::getCycles is inlined")
    else:
        _check(
            int(change["cycles"]) > tsc_before,
            "fiber-trace-groups: stamps the change with the inferior's current TSC",
            dump=out,
        )
    out = gdb.execute("fiber-trace-groups 0xffffffffffffffff", to_string=True)
    second = history[(count_before + 1) % size]
    _check(
        int(second["cycles"]) > int(change["cycles"]),
        f"fiber-trace-groups: a later change is stamped later ({int(second['cycles'])} > {int(change['cycles'])})",
        dump=out,
    )
    out = gdb.execute("fiber-trace-groups -1", to_string=True)
    _check(
        "not a 64-bit unsigned value" in out and int(state["maskChangeCount"]) == count_before + 2,
        "fiber-trace-groups: rejects an invalid mask before writing anything",
        dump=out,
    )


# Fiber counts created by gdb-test.cpp.
N_WAITERS = 3
N_SLEEPERS = 3


class _SleepBreakpoint(gdb.Breakpoint):
    def __init__(self):
        # gdb_ready() is a dedicated noinline breakpoint target in test.cpp,
        # avoiding ambiguity with FiberScheduler::sleep vs ::sleep.
        super().__init__("gdb_ready", internal=True)
        self.silent = True
        self.hit = False

    def stop(self):
        # The inspection checks run here, while the inferior stops at the breakpoint; the mask checks, which
        # make an inferior call, run at the prompt afterwards.
        self.hit = True
        try:
            _run_tests()
        except Exception as exc:
            _fail(f"unexpected exception in test runner: {exc}")
        return True


gdb.execute("set pagination off")
gdb.execute("set confirm off")
_breakpoint = _SleepBreakpoint()
gdb.execute("run")
if not _breakpoint.hit:
    _fail("the inferior did not reach gdb_ready")
else:
    try:
        _run_mask_tests()
    except Exception as exc:
        _fail(f"unexpected exception in the mask tests: {exc}")
if _failures:
    print(f"\n{len(_failures)} test(s) FAILED")
    gdb.execute("quit 1")
print("\nAll tests PASSED")
gdb.execute("quit 0")
