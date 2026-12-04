"""ctest trace-readout-py: trace a short simulator run, then check the decoder, stats and the SQLite index.

Usage: trace_readout_test.py SIMULATOR CONFIG WORKDIR; run from the source root.
"""

import os
import sqlite3
import subprocess
import sys

sys.path.insert(0, os.getcwd())

from ci.commands.trace import (  # noqa: E402
    compute_stats,
    load_fiber_names,
    load_symbols,
    read_dump,
)
from ci.commands.trace_index import build_index  # noqa: E402


def check(condition: bool, message: str) -> None:
    print(("PASS: " if condition else "FAIL: ") + message)
    if not condition:
        sys.exit(1)


def main() -> None:
    simulator, config, workdir = sys.argv[1:4]
    os.makedirs(workdir, exist_ok=True)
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

    for buffer in range(len(dump.buffers)):
        slots = [record.slot for record in dump.records if record.buffer == buffer]
        if slots != sorted(slots):
            check(False, f"ring {buffer} records stay in write order")
    check(True, "every ring's records stay in write order")

    stats = compute_stats(dump, dump.records)
    membership = [line for line in stats if "runs matched to passes" in line]
    check(len(membership) == 1, "stats reports the dispatch pass membership check")
    if membership:
        matched, total = (
            membership[0]
            .split("runs matched to passes: ")[1]
            .replace(",", "")
            .split(" passes")[0]
            .split(" of ")
        )
        check(
            matched == total,
            f"stats matches every run to its dispatch pass ({matched} of {total})",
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
        scalar(
            "SELECT count(*) FROM dispatch_pass WHERE quality <> 'ok' AND members > 0 AND members <> dispatched AND pass_id > (SELECT min(pass_id) FROM dispatch_pass d WHERE d.ring_id = dispatch_pass.ring_id)"
        )
        == 0,
        "only a ring's first pass may miss members",
    )
    check(
        scalar("SELECT count(*) FROM ready_wait WHERE wait_ns < 0") == 0,
        "no ready wait is negative",
    )
    check(
        scalar("SELECT count(*) FROM fiber_run WHERE quality = 'ok' AND end_ns IS NULL")
        == 0,
        "every complete run has an end",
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
        scalar("SELECT count(*) FROM event_type") == len(dump.events),
        "event_type holds the dump's schema",
    )
    for (view,) in db.execute("SELECT view FROM event_type").fetchall():
        db.execute(f'SELECT * FROM "{view}" LIMIT 1').fetchall()
    check(True, "every typed event view is queryable")
    for name, sql_text in db.execute("SELECT name, sql_text FROM recipe").fetchall():
        db.execute(sql_text, {"fiber": ""}).fetchall()
        check(True, f"stored query {name} runs")


if __name__ == "__main__":
    main()
