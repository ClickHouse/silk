"""
fiber.py -- GDB commands for debugging the fiber scheduler.

Usage: (gdb) source /src/gdb/fiber.py

Commands:
  fiber-list [--proxy]            List all known fibers
  fiber-savecontext               Save current thread and registers
  fiber-restorecontext            Restore the previously saved context
  fiber-switchcontext <Fiber*>    Switch to a SUSPENDED/READY fiber's context
  fiber-dump-sleep [cpu]          Dump per-processor sleep state (sleepTree + queues)
  fiber-dump-uring [cpu]          Dump per-processor io_uring ring state
  fiber-dump-scheduler            Dump the scheduler-wide state
  fiber-dump-counters [cpu]       Dump the Perf simple counters
  fiber-dump-trace [--last N] [--cpu C] [--fiber CPU:COUNTER]
                                  Print the newest trace records merged by time
  fiber-trace-groups [MASK]       Show or set the enabled trace groups
  fiber-trace-save PATH           Write the trace rings in the Tracer::dump format
"""

import bisect
import gdb
import struct
import os
import re

# ── Architecture ──────────────────────────────────────────────────────────────


def _arch():
    name = gdb.selected_frame().architecture().name()
    if "x86-64" in name:
        return "x86_64"
    if "aarch64" in name:
        return "aarch64"
    raise RuntimeError(f"unsupported architecture: {name}")


# fcontext callee-saved frame layout.
# Each entry is (gdb_register_name, byte_offset_from_fctx).
# fctx is the saved SP/RSP value stored in Fiber::fiberContext.
#
# Offsets verified from the vendored asm sources (originally from Boost.Context):
#   x86-64: contrib/fcontext/asm/jump_x86_64_sysv_elf_gas.S
#   arm64:  contrib/fcontext/asm/jump_arm64_aapcs_elf_gas.S
_FRAME_REGS = {
    "x86_64": [
        # [0x00] mxcsr + x87 cw  -- not a GP register, skip
        # [0x08] stack guard     -- not a GP register, skip
        ("r12", 0x10),
        ("r13", 0x18),
        ("r14", 0x20),
        ("r15", 0x28),
        ("rbx", 0x30),
        ("rbp", 0x38),
        ("rip", 0x40),
    ],
    "aarch64": [
        # [0x00..0x38] d8-d15  -- FP regs, skip for basic stack inspection
        ("x19", 0x40),
        ("x20", 0x48),
        ("x21", 0x50),
        ("x22", 0x58),
        ("x23", 0x60),
        ("x24", 0x68),
        ("x25", 0x70),
        ("x26", 0x78),
        ("x27", 0x80),
        ("x28", 0x88),
        ("x29", 0x90),  # frame pointer
        ("x30", 0x98),  # link register
        # [0xa0] pc = copy of lr, set separately via _PC_OFFSET
    ],
}
_FRAME_SIZE = {"x86_64": 0x48, "aarch64": 0xB0}
_SP_REG = {"x86_64": "rsp", "aarch64": "sp"}
_PC_REG = {"x86_64": "rip", "aarch64": "pc"}
_PC_OFFSET = {"x86_64": 0x40, "aarch64": 0xA0}
_FP_REG = {"x86_64": "rbp", "aarch64": "x29"}
_FP_OFFSET = {"x86_64": 0x38, "aarch64": 0x90}

# All registers to save/restore per architecture.
_ALL_REGS = {
    "x86_64": [
        "rax",
        "rbx",
        "rcx",
        "rdx",
        "rsi",
        "rdi",
        "rbp",
        "rsp",
        "r8",
        "r9",
        "r10",
        "r11",
        "r12",
        "r13",
        "r14",
        "r15",
        "rip",
        "eflags",
    ],
    "aarch64": [f"x{i}" for i in range(31)] + ["sp", "pc", "pstate"],
}

# ── Low-level memory helpers ──────────────────────────────────────────────────


def _read(addr, n):
    """Read n bytes from the inferior at addr."""
    return bytes(gdb.selected_inferior().read_memory(addr, n))


def _ptr(addr):
    """Read a 64-bit pointer from addr."""
    return struct.unpack_from("<Q", _read(addr, 8))[0]


def _u64(addr):
    """Read a 64-bit unsigned integer from addr."""
    return struct.unpack_from("<Q", _read(addr, 8))[0]


def _deref_u32(value_ptr):
    """Read a 32-bit unsigned integer through a gdb pointer Value.  The pointee may
    live in mmap'd kernel memory (e.g. io_uring ring head/tail/flags counters),
    which is readable on a live attach."""
    return int(value_ptr.dereference()) & 0xFFFFFFFF


def _read_c_string(addr):
    """Read a NUL-terminated C string at addr (e.g. a counter name literal)."""
    if not addr:
        return "?"
    try:
        return gdb.Value(addr).cast(gdb.lookup_type("char").pointer()).string()
    except (gdb.error, UnicodeDecodeError):
        return "0x%x" % addr


def _field_offset(type_val, name):
    """Return byte offset of @p name within @p type_val, searching recursively
    into anonymous structs/unions (unnamed fields)."""
    for field in type_val.fields():
        if field.name == name:
            return field.bitpos // 8
        if not field.name:
            try:
                inner = _field_offset(field.type, name)
                if inner is not None:
                    return field.bitpos // 8 + inner
            except Exception:
                pass
    return None


# ── stdlib helpers ─────────────────────────────────────────────────────────────


def _unique_ptr(val):
    """Return the managed pointer (as int) from a std::unique_ptr gdb.Value.

    Uses the empty-base-optimization guarantee: with default_delete (an empty
    type) the managed pointer is always the first word of the unique_ptr object.
    Layout-stable across libstdc++ and libc++ versions.
    """
    return _ptr(int(val.address))


def _atomic_load(val):
    """Return the stored value of a std::atomic<T> gdb.Value.

    For lock-free atomics, T is stored at offset 0 of the atomic object.
    Field paths cover libstdc++ (_M_i and friends) and libc++
    (__a_.__a_value); falls back to raw memory when no path is accessible
    via GDB.
    """
    for path in (("_M_i",), ("__a_", "__a_value"), ("__val_",), ("_M_b", "_M_i")):
        try:
            v = val
            for field in path:
                v = v[field]
            return v
        except gdb.error:
            pass
    # Fallback: read the atomic object's own bytes - its size equals
    # sizeof(T) for lock-free scalar and pointer atomics. A fixed 8-byte
    # read would fold the neighbouring fields into a small atomic (e.g. the
    # 1-byte fiber state).
    size = min(val.type.sizeof, 8)
    raw = gdb.selected_inferior().read_memory(int(val.address), size)
    return gdb.Value(int.from_bytes(bytes(raw), "little"))


# ── Fiber helpers ─────────────────────────────────────────────────────────────

_FIBER_STATES = {
    0: "SUSPENDED",
    1: "READY",
    2: "RUNNING",
    3: "SUSPEND_REQUESTED",
    4: "STOPPED",
}


def _fiber_val(ptr):
    """Cast an integer address to a Fiber& gdb.Value."""
    t = gdb.lookup_type("silk::Fiber").pointer()
    return gdb.Value(ptr).cast(t).dereference()


def _fiber_state_str(val):
    try:
        raw = int(_atomic_load(val["state"]))
        return _FIBER_STATES.get(raw, f"?{raw}")
    except gdb.error:
        return "?"


def _resolve_fn(addr):
    """Resolve an address to 'symbol at file:line', or '0xaddr' if unknown."""
    if not addr:
        return "null"
    sym = f"0x{addr:x}"
    try:
        out = gdb.execute(f"info symbol {addr}", to_string=True).strip()
        if out and "No symbol" not in out:
            sym = out.split("\n")[0].split(" in section")[0].strip()
    except gdb.error:
        pass
    try:
        sal = gdb.find_pc_line(addr)
        if sal.symtab and sal.line:
            fname = os.path.basename(sal.symtab.filename)
            sym += f" at {fname}:{sal.line}"
    except gdb.error:
        pass
    return sym


# Symbols that belong to the scheduler's context-switch internals.
# Used to skip past them when walking the frame chain of a suspended fiber.
_SCHEDULER_SYMS = ("jump_fcontext", "switchToThread", "FiberScheduler", "fiber.cpp")


def _suspension_site(fctx):
    """Walk the frame pointer chain from a fiber's fctx and return the first
    symbol outside the scheduler internals, or None if not found.
    """
    arch = _arch()
    fp = _ptr(fctx + _FP_OFFSET[arch])
    for _ in range(12):
        if not fp or fp < 0x1000:
            break
        sym = _resolve_fn(_ptr(fp + 8))
        if not any(s in sym for s in _SCHEDULER_SYMS):
            return sym
        fp = _ptr(fp)
    return None


def _format_fiber(ptr):
    """Format a single fiber row for fiber-list output."""
    try:
        f = _fiber_val(ptr)
        state = _fiber_state_str(f)
        fmain = int(f["fiberMain"])
        sym = _resolve_fn(fmain)
        line = f"  0x{ptr:016x}  {state:<9}  0x{fmain:016x}  {sym}"
        if state in ("SUSPENDED", "SUSPEND_REQUESTED"):
            fctx = int(f["fiberContext"])
            site = _suspension_site(fctx) if fctx else None
            if site:
                line += f"\n{'':56}  suspended at {site}"
        return line
    except gdb.error as e:
        return f"  0x{ptr:016x}  <error: {e}>"


# ── List walker ───────────────────────────────────────────────────────────────


def _walk_list(val, entry_offset):
    """
    Walk a List<T, nodePtr> gdb.Value, yielding T* integer addresses.

    List<T,...> contains a single boost::intrusive::list member at offset 0.
    With constant_time_size<false>, that object begins with the circular
    sentinel node {m_next, m_prev}.  Each ListEntry hook has the same layout.
    We walk m_next pointers (at offset 0 of each hook) until we return to the
    sentinel.

    @param list_val     gdb.Value of the List<T,...> object (must be an lvalue).
    @param entry_offset byte offset of the ListEntry hook within T.
    """
    sentinel_addr = int(val.address)
    hook_ptr = _ptr(sentinel_addr)
    seen = set()
    while hook_ptr != sentinel_addr and hook_ptr not in seen:
        seen.add(hook_ptr)
        yield hook_ptr - entry_offset
        hook_ptr = _ptr(hook_ptr)  # hook.m_next at offset 0


def _walk_suspended_list(val):
    """Walk ProcessorState::suspendedList, yielding Fiber* integer addresses."""
    try:
        fiber_type = gdb.lookup_type("silk::Fiber")
        entry_offset = _field_offset(fiber_type, "suspendedEntry")
        if entry_offset is None:
            return
        yield from _walk_list(val["suspendedList"], entry_offset)
    except Exception:
        pass


# ── Queue walkers ─────────────────────────────────────────────────────────────


def _walk_queue(val):
    """
    Walk a QueueBase, yielding Fiber* integer addresses.

    QueueBase layout:
      offset  0: atomic<TaggedPtr> head   (TaggedPtr = {QueueNode* ptr, uint64_t tag})
      offset 16: atomic<TaggedPtr> tail

    QueueNode layout:
      offset  0: StackEntry stackEntry           (atomic<StackEntry*> next -- LFS node, unused)
      offset 16: atomic<TaggedPtr> next          (M&S next pointer; next.ptr at offset 16)
      offset 32: atomic<void*> value             (the enqueued Fiber*)

    head.ptr is the sentinel node; real items start at sentinel->next.ptr.
    """
    base_addr = int(val.address)
    sentinel = _ptr(base_addr)  # head.ptr = sentinel QueueNode*
    if not sentinel:
        return

    node = _ptr(sentinel + 16)  # sentinel->next.ptr (QueueNode::next at offset 16)
    seen = set()
    while node and node not in seen:
        seen.add(node)
        value = _ptr(node + 32)  # QueueNode::value at offset 32
        if value:
            yield value
        node = _ptr(node + 16)  # next QueueNode


def _walk_bounded_queue(val):
    """
    Walk a BoundedQueue<Fiber*>, yielding Fiber* integer addresses.

    BoundedQueue<Fiber*> layout (Slot is private; we use raw memory with stride 64):
      offset   0: uint64_t mask
      offset   8: unique_ptr<Slot[]> slots   (EBO: managed pointer is first word)
      offset  64: atomic<uint64_t> enqueuePos   (alignas(64))
      offset 128: atomic<uint64_t> dequeuePos   (alignas(64))

    Slot layout (alignas(64), stride 64 bytes):
      offset 0: atomic<uint64_t> sequence
      offset 8: Fiber* value

    A slot at ring position pos is ready for dequeue when sequence == pos + 1.
    """
    mask = int(val["mask"])
    # Bit 63 of enqueuePos is the close bit; the rest counts the reserved positions.
    enqueue_pos = int(_atomic_load(val["enqueuePos"])) & ((1 << 63) - 1)
    dequeue_pos = int(_atomic_load(val["dequeuePos"]))
    slots_base = _unique_ptr(val["slots"])

    # Capacity sanity: at most mask+1 items can be in flight.
    capacity = mask + 1
    num_items = min(enqueue_pos - dequeue_pos, capacity)

    for i in range(num_items):
        pos = dequeue_pos + i
        slot_addr = slots_base + (pos & mask) * 64  # stride = kCacheLineSize
        seq = _u64(slot_addr)
        if seq == pos + 1:  # slot has a valid value
            value = _ptr(slot_addr + 8)
            if value:
                yield value


# ── Thread fiber walker ───────────────────────────────────────────────────────


def _walk_thread_fibers(show_proxy=False):
    """
    Yield (gdb.InferiorThread, Fiber* int) for every OS thread with a non-null
    threadFiber TLS value (covers both scheduler and worker threads).
    Proxy fibers (isProxyFiber=true) are skipped unless show_proxy is True.
    """
    orig = gdb.selected_thread()
    try:
        for thread in gdb.inferiors()[0].threads():
            thread.switch()
            try:
                ptr = int(gdb.parse_and_eval("'fiber.cpp'::silk::threadFiber"))
                if ptr:
                    if show_proxy or not bool(_fiber_val(ptr)["isProxyFiber"]):
                        yield (thread, ptr)
            except gdb.error as error:
                print(f"warning: thread {thread.num}: cannot read threadFiber: {error}")
    finally:
        if orig and orig.is_valid():
            orig.switch()


# ── Fiber enumeration ─────────────────────────────────────────────────────────


def _get_scheduler():
    """Return the dereferenced FiberScheduler::scheduler gdb.Value."""
    ptr = gdb.parse_and_eval("silk::FiberScheduler::scheduler")
    if int(ptr) == 0:
        raise RuntimeError(
            "FiberScheduler::scheduler is null (scheduler not initialized)"
        )
    return ptr.dereference()


def _processor_states(sched):
    """Return (processorState as a ProcessorState* gdb.Value, processorCount)."""
    count = int(sched["processorCount"])
    ps_type = gdb.lookup_type("silk::FiberScheduler::ProcessorState").pointer()
    proc_states = gdb.Value(_unique_ptr(sched["processorState"])).cast(ps_type)
    return proc_states, count


def _enumerate_fibers(sched, seen, show_proxy=False):
    """
    Yield Fiber* int for:
      - per-CPU readyQueue and suspendedList
      - shared readyQueue
      - thread TLS (covers RUNNING fibers on both scheduler and worker threads)

    Updates seen to deduplicate across all sources.
    """

    def emit(ptr):
        if ptr and ptr not in seen:
            seen.add(ptr)
            return ptr
        return None

    proc_count = int(sched["processorCount"])

    # Per-CPU ready queues and suspended lists
    ps_type = gdb.lookup_type("silk::FiberScheduler::ProcessorState").pointer()
    proc_states = gdb.Value(_unique_ptr(sched["processorState"])).cast(ps_type)
    for i in range(proc_count):
        proc = proc_states[i]
        for ptr in _walk_bounded_queue(proc["readyQueue"]):
            ptr = emit(ptr)
            if ptr:
                yield ptr
        for ptr in _walk_suspended_list(proc):
            ptr = emit(ptr)
            if ptr:
                yield ptr

    # Shared ready queue (thread-mode fibers and per-CPU overflow)
    for ptr in _walk_queue(sched["readyQueue"]):
        ptr = emit(ptr)
        if ptr:
            yield ptr

    # Thread TLS: covers RUNNING fibers on scheduler and worker threads
    for thread, ptr in _walk_thread_fibers(show_proxy=show_proxy):
        ptr = emit(ptr)
        if ptr:
            yield ptr


# ── Saved context ─────────────────────────────────────────────────────────────

_saved_ctx = None  # {"arch": str, "thread_num": int, "regs": {name: int}}


def _get_reg(name):
    value = gdb.parse_and_eval(f"${name}")
    try:
        return int(value)
    except gdb.error:
        pass

    # Flag registers (x86 eflags, arm64 pstate) are TYPE_CODE_FLAGS, which int() rejects and a C-cast coerces
    # only on some targets (it raises "Invalid cast" for arm64 pstate). value.bytes reads the raw bytes on
    # gdb >= 14; older gdb has no such accessor, so format the value as hex. The flag register is not needed to
    # unwind a fiber, so fall back to 0 rather than abort the whole dump if neither path works.
    raw = getattr(value, "bytes", None)
    if raw is not None:
        return int.from_bytes(raw, "little")
    try:
        return int(value.format_string(format="x"), 16)
    except (gdb.error, ValueError):
        return 0


def _set_reg(name, value):
    gdb.execute(f"set ${name} = {value}", to_string=True)


# ── Per-processor dump helpers ──────────────────────────────────────────────────
#
# Argument parsing and formatting shared by fiber-dump-sleep and fiber-dump-uring.


def _parse_cpu_arg(arg):
    """Parse the optional <cpu> argument shared by fiber-dump-{sleep,uring}.
    Returns the processor index as int, or None when no argument was given.
    Raises ValueError on a non-integer argument."""
    arg = arg.strip()
    if not arg:
        return None
    return int(arg, 0)


def _number_str(number):
    """Format a ProcessorState::number, showing kInvalidProcessorNumber (0xFFFF,
    an unserviced slot) as '-'."""
    return "-" if number == 0xFFFF else str(number)


# ── Sleep introspection ─────────────────────────────────────────────────────────
#
# Decoders and structure walkers for the per-CPU sleep state.  A lost sleep wakeup
# shows up as a still-parked SleepFuture whose deadline is past yet which is un-set
# (overdueCycles > 0, isSet == 0).


# FiberFuture::state packed bitfield: waiter:61, multipleWait:1, hasCallback:1, isSet:1.
def _decode_future_state(raw):
    return {
        "isSet": (raw >> 63) & 1,
        "hasCallback": (raw >> 62) & 1,
        "multipleWait": (raw >> 61) & 1,
        "waiter": raw & ((1 << 61) - 1),
    }


def _waiter_str(fs):
    """Describe the waiter encoded in a decoded FiberFuture::state.  The 61-bit waiter
    holds a raw pointer (stored unshifted -- user-space addresses fit in 61 bits)
    whose type depends on the flags: a MultipleWaitState* when multipleWait is set, a
    SubscribeCallback* when hasCallback is set, otherwise the waiting Fiber*.  A fiber
    waiter is resolved to its state and fiberMain symbol, as in fiber-list."""
    ptr = fs["waiter"]
    if not ptr:
        return "none"
    if fs["multipleWait"]:
        return f"multiwait 0x{ptr:x}"
    if fs["hasCallback"]:
        return f"callback 0x{ptr:x}"
    try:
        fiber = _fiber_val(ptr)
        state = _fiber_state_str(fiber)
        sym = _resolve_fn(int(fiber["fiberMain"]))
        return f"fiber 0x{ptr:x} [{state}] {sym}"
    except gdb.error:
        return f"fiber 0x{ptr:x}"


# SleepFuture::state flags (silk src/fibers/fiber.h).
_SLEEP_IN_TABLE = 1 << 0
_SLEEP_CANCELLED = 1 << 1


def _read_sleep_future(sf_addr):
    """Decode a SleepFuture at sf_addr.  FiberFuture::state is the first word; the
    SleepFuture's own fields are read at their resolved offsets (its 'state' field
    name collides with the base's, so go by offset)."""
    sf_type = gdb.lookup_type("silk::FiberScheduler::SleepFuture")
    off_state = _field_offset(sf_type, "state")
    off_proc = _field_offset(sf_type, "processorNumber")
    off_deadline = _field_offset(sf_type, "deadlineCycles")

    future_state = _u64(sf_addr)  # FiberFuture::state (base, offset 0)
    sleep_state = struct.unpack_from("<I", _read(sf_addr + off_state, 4))[0]
    proc_num = struct.unpack_from("<H", _read(sf_addr + off_proc, 2))[0]
    deadline = _u64(sf_addr + off_deadline)

    fs = _decode_future_state(future_state)
    flags = []
    if sleep_state & _SLEEP_IN_TABLE:
        flags.append("IN_TABLE")
    if sleep_state & _SLEEP_CANCELLED:
        flags.append("CANCELLED")
    if not flags:
        flags.append("-")
    return {
        "addr": sf_addr,
        "sleepFlags": "|".join(flags),
        "processorNumber": proc_num,
        "deadlineCycles": deadline,
        "isSet": fs["isSet"],
        "waiter": fs["waiter"],
        "multipleWait": fs["multipleWait"],
        "hasCallback": fs["hasCallback"],
    }


# ProcessorState::sleepTree is a boost::intrusive::multiset; its header rbtree_node
# sits 8 bytes into the container, past the constant-time size counter.  header.parent_
# is the root (null when empty).  A node's parent_/left_/right_ are the first three
# words of its TreeEntry hook (left_ at +8, right_ at +16); absent children are null.
_TREE_HEADER_OFFSET = 8


def _walk_lockfree_stack(stack_val, entry_offset):
    """Walk a LockFreeStack<T, &T::stackEntry>, yielding T* integer addresses.  The
    128-bit head TaggedPtr begins with the top StackEntry* at offset 0, and each
    StackEntry's next pointer is at offset 0 of the entry."""
    node = _ptr(int(stack_val.address))
    seen = set()
    while node and node not in seen:
        seen.add(node)
        yield node - entry_offset
        node = _ptr(node)


def _walk_tree(tree_val, entry_offset):
    """Walk a Tree<T, &T::treeEntry, ...> (boost intrusive rbtree) by DFS from the
    root, yielding T* integer addresses unordered (the caller sorts by deadline)."""
    base = int(tree_val.address)
    header = base + _TREE_HEADER_OFFSET
    root = _ptr(header)  # header.parent_ == root
    if not root or root == header:
        return

    stack = [root]
    seen = set()
    while stack:
        node = stack.pop()
        if not node or node in seen:
            continue
        seen.add(node)
        yield node - entry_offset
        left = _ptr(node + 8)  # TreeEntry::left_
        right = _ptr(node + 16)  # TreeEntry::right_
        if left:
            stack.append(left)
        if right:
            stack.append(right)


def _dump_sleep_table(proc_states, count, cpu):
    """Print the per-processor sleep table and return a coarse 'now' estimate (the
    max lastServiceCycles across all processors -- prefix parks refresh it every
    maxWaitNs, the backstop bounds it at PARK_BACKSTOP_WINDOWS x maxWaitNs).  The
    estimate is computed over every processor even when @p cpu restricts the
    printed rows, so overdueCycles stays meaningful."""
    now_estimate = 0
    print("\n  per-processor sleep state:")
    print(
        "  %-4s %-7s %-8s %-22s %-7s %-7s"
        % ("cpu", "number", "sleeping", "wakeupDeadlineCycles", "sleepQ", "cancelQ")
    )
    for i in range(count):
        proc = proc_states[i]
        try:
            number = int(proc["number"])
        except gdb.error:
            continue

        try:
            drain = int(_atomic_load(proc["lastServiceCycles"]))
            now_estimate = max(now_estimate, drain)
        except gdb.error:
            pass

        if cpu is not None and i != cpu:
            continue

        # sleeping is atomic<bool> (1 byte); read a single byte rather than over-reading.
        try:
            sleeping = _read(int(proc["sleeping"].address), 1)[0] & 1
        except gdb.error:
            sleeping = -1
        try:
            wakeup = int(proc["wakeupDeadlineCycles"])
        except gdb.error:
            wakeup = -1
        sleep_q = _ptr(int(proc["sleepQueue"].address))
        cancel_q = _ptr(int(proc["cancelQueue"].address))
        print(
            "  %-4d %-7s %-8d %-22d %-7s %-7s"
            % (
                i,
                _number_str(number),
                sleeping,
                wakeup,
                "set" if sleep_q else "empty",
                "set" if cancel_q else "empty",
            )
        )
    print("  now estimate (max lastServiceCycles): %d" % now_estimate)
    return now_estimate


def _sleep_futures_from(addrs):
    """Decode the SleepFuture at each address, dropping any that cannot be read,
    and return them sorted by ascending deadline."""
    out = []
    for addr in addrs:
        try:
            info = _read_sleep_future(addr)
        except gdb.error:
            continue
        out.append(info)
    out.sort(key=lambda info: info["deadlineCycles"])
    return out


def _print_sleep_futures(label, futures, now_estimate):
    if not futures:
        print("    %s: empty" % label)
        return

    print("    %s (%d):" % (label, len(futures)))
    for info in futures:
        overdue = now_estimate - info["deadlineCycles"] if now_estimate else 0
        print(
            "      SleepFuture 0x%x deadline=%d overdueCycles=%d flags=%-18s proc=%d isSet=%d waiter=%s"
            % (
                info["addr"],
                info["deadlineCycles"],
                overdue,
                info["sleepFlags"],
                info["processorNumber"],
                info["isSet"],
                _waiter_str(info),
            )
        )


def _dump_processor_sleepers(proc_states, count, cpu, now_estimate):
    """For each processor (restricted to @p cpu when not None), dump the SleepFutures
    held in its sleepTree, sleepQueue and cancelQueue, read straight from those
    structures -- no fiber context switching.  A lost wakeup shows up as a sleepTree
    entry with positive overdueCycles whose SleepFuture is still un-set."""
    sf_type = gdb.lookup_type("silk::FiberScheduler::SleepFuture")
    tree_entry = _field_offset(sf_type, "treeEntry")
    stack_entry = _field_offset(sf_type, "stackEntry")

    for i in range(count):
        if cpu is not None and i != cpu:
            continue

        proc = proc_states[i]
        try:
            number = int(proc["number"])
        except gdb.error:
            continue

        tree = _sleep_futures_from(_walk_tree(proc["sleepTree"], tree_entry))
        sleep_q = _sleep_futures_from(
            _walk_lockfree_stack(proc["sleepQueue"], stack_entry)
        )
        cancel_q = _sleep_futures_from(
            _walk_lockfree_stack(proc["cancelQueue"], stack_entry)
        )

        print("\n  cpu %d (number %s):" % (i, _number_str(number)))
        _print_sleep_futures("sleepTree", tree, now_estimate)
        _print_sleep_futures("sleepQueue", sleep_q, now_estimate)
        _print_sleep_futures("cancelQueue", cancel_q, now_estimate)


# ── io_uring introspection ──────────────────────────────────────────────────────
#
# Readers for the per-CPU io_uring SQ/CQ ring counters.  The lost-wakeup signature
# is a parked processor whose CQ holds ready, unconsumed CQEs (cqReady > 0) or whose
# CQ_OVERFLOW flag is set -- io_uring_enter2 blocked past its EXT_ARG timeout.


# IORING_SQ_* flags published by the kernel in *sq.kflags.
_IORING_SQ_NEED_WAKEUP = 1 << 0
_IORING_SQ_CQ_OVERFLOW = 1 << 1
_IORING_SQ_TASKRUN = 1 << 2


def _read_ring_state(proc):
    """Read one ProcessorState's io_uring SQ/CQ ring counters.  Returns a dict or
    None if the ring (or its mmap) cannot be read."""
    try:
        ring = proc["ring"]
        sq = ring["sq"]
        cq = ring["cq"]
        cq_ready = (_deref_u32(cq["ktail"]) - _deref_u32(cq["khead"])) & 0xFFFFFFFF
        cq_overflow = _deref_u32(cq["koverflow"])
        sq_flags = _deref_u32(sq["kflags"])
        sqe_pending = (int(sq["sqe_tail"]) - int(sq["sqe_head"])) & 0xFFFFFFFF
        sq_inflight = (_deref_u32(sq["ktail"]) - _deref_u32(sq["khead"])) & 0xFFFFFFFF
    except gdb.error:
        return None

    flags = []
    if sq_flags & _IORING_SQ_CQ_OVERFLOW:
        flags.append("OVERFLOW")
    if sq_flags & _IORING_SQ_NEED_WAKEUP:
        flags.append("NEED_WAKEUP")
    if sq_flags & _IORING_SQ_TASKRUN:
        flags.append("TASKRUN")
    return {
        "cqReady": cq_ready,
        "cqOverflow": cq_overflow,
        "sqePending": sqe_pending,
        "sqInflight": sq_inflight,
        "ringFlags": "|".join(flags) if flags else "-",
    }


# CQE user_data tags (silk fiber.cpp); anything else is an IoFuture pointer.
_CQE_TAGS = {0: "CANCEL", 1: "TIMEOUT", 2: "DOORBELL"}
_IORING_CQE_F_MORE = 1 << 1  # multishot "more completions coming" flag


def _cq_ring_mask(cq):
    """CQ index mask: ring_mask (current liburing) or *kring_mask / kring_entries-1 (older)."""
    try:
        return int(cq["ring_mask"]) & 0xFFFFFFFF
    except gdb.error:
        pass
    try:
        return _deref_u32(cq["kring_mask"])
    except gdb.error:
        pass
    try:
        return (_deref_u32(cq["kring_entries"]) - 1) & 0xFFFFFFFF
    except gdb.error:
        return None


def _read_unconsumed_cqes(proc, limit=8):
    """Decode the CQEs the kernel has posted but a parked proc has not consumed
    (khead..ktail).  io_uring_cqe is {u64 user_data; s32 res; u32 flags} = 16 bytes
    (silk uses default, non-CQE32 rings).  Names which completion is stuck on a
    wedged proc (CANCEL/TIMEOUT/DOORBELL or an IoFuture), and thus which wake path
    failed."""
    try:
        cq = proc["ring"]["cq"]
        head = _deref_u32(cq["khead"])
        tail = _deref_u32(cq["ktail"])
        mask = _cq_ring_mask(cq)
        cqes = int(cq["cqes"])
    except gdb.error:
        return None
    if mask is None or not cqes:
        return None

    out = []
    ready = (tail - head) & 0xFFFFFFFF
    for n in range(min(ready, limit)):
        index = (head + n) & mask
        try:
            raw = _read(cqes + index * 16, 16)
        except gdb.error:
            break
        user_data, res, flags = struct.unpack_from("<QiI", raw)
        tag = _CQE_TAGS.get(user_data)
        if tag is None:
            tag = "IoFuture 0x%x" % user_data
        out.append(
            {"tag": tag, "res": res, "more": 1 if (flags & _IORING_CQE_F_MORE) else 0}
        )
    return out


def _dump_uring_table(proc_states, count, cpu):
    """Print the per-processor io_uring SQ/CQ ring state.  The lost-wakeup
    signature is a parked processor (sleeping=1) whose CQ has ready, unconsumed
    CQEs (cqReady>0) or the OVERFLOW flag set -- io_uring_enter2 blocked instead of
    honouring its EXT_ARG timeout.  Any processor with cqReady>0 also gets its
    unconsumed CQEs decoded, naming the stuck completion."""
    print("\n  per-processor io_uring ring state:")
    print(
        "  %-4s %-7s %-8s %-9s %-9s %-9s %-9s %s"
        % (
            "cpu",
            "number",
            "sleeping",
            "cqReady",
            "cqOverfl",
            "sqInflt",
            "sqePend",
            "ringFlags",
        )
    )
    for i in range(count):
        if cpu is not None and i != cpu:
            continue

        proc = proc_states[i]
        try:
            number = int(proc["number"])
        except gdb.error:
            continue

        try:
            sleeping = _read(int(proc["sleeping"].address), 1)[0] & 1
        except gdb.error:
            sleeping = -1
        ring = _read_ring_state(proc)
        if ring is None:
            ring = {
                "cqReady": -1,
                "cqOverflow": -1,
                "sqInflight": -1,
                "sqePending": -1,
                "ringFlags": "?",
            }
        print(
            "  %-4d %-7s %-8d %-9d %-9d %-9d %-9d %s"
            % (
                i,
                _number_str(number),
                sleeping,
                ring["cqReady"],
                ring["cqOverflow"],
                ring["sqInflight"],
                ring["sqePending"],
                ring["ringFlags"],
            )
        )
        # Decode the unconsumed CQEs on any proc that has them: this names the stuck
        # completion (CANCEL/TIMEOUT/DOORBELL or an IoFuture) and thus which wake path failed.
        if ring["cqReady"] > 0:
            cqes = _read_unconsumed_cqes(proc)
            if cqes:
                for cqe in cqes:
                    print(
                        "         unconsumed cqe: tag=%-20s res=%d more=%d"
                        % (cqe["tag"], cqe["res"], cqe["more"])
                    )


# ── Scheduler state and counter introspection ─────────────────────────────────
#
# Readers for the scheduler-wide state and the Perf simple counter registry.
# Imbalanced counter pairs name the failed hand-off: FiberStarted > FiberStopped
# means an injected fiber never finished, ProxyFiberParked > ProxyFiberWaked means
# an external waiter never got its wake.


def _dump_scheduler_state(sched):
    """Print prefixCount / prefixTotal and prefixOrder (position -> cpu)."""
    # prefixCount is atomic<uint16_t>; read exactly 2 bytes rather than over-reading
    # into the adjacent fields.
    prefix_count = struct.unpack_from(
        "<H", _read(int(sched["prefixCount"].address), 2)
    )[0]
    prefix_total = int(sched["prefixTotal"])
    print("  prefixCount: %d of %d" % (prefix_count, prefix_total))

    order_base = _unique_ptr(sched["prefixOrder"])
    if order_base and prefix_total:
        order = struct.unpack_from(
            "<%dH" % prefix_total, _read(order_base, prefix_total * 2)
        )
        print("  prefixOrder: %s" % " ".join(str(c) for c in order))


def _dump_counter_table(sched, cpu):
    """Print every registered Perf simple counter.  Values are summed across all
    CPUs, or read from a single CPU's slots when @p cpu is not None.  Perf sizes
    its per-CPU arrays with the same getProcessorCount the scheduler stores in
    processorCount."""
    # simpleCounterCount is atomic<uint32_t>; read exactly 4 bytes.
    count_val = gdb.parse_and_eval("silk::Perf::simpleCounterCount")
    slot_count = struct.unpack_from("<I", _read(int(count_val.address), 4))[0]
    if not slot_count:
        print("  no registered counters")
        return

    perf_states_base = _unique_ptr(gdb.parse_and_eval("silk::Perf::processorState"))
    if not perf_states_base:
        print("  Perf not initialized")
        return

    info_type = gdb.lookup_type("silk::Perf::CounterInfo").pointer()
    infos = gdb.Value(
        _unique_ptr(gdb.parse_and_eval("silk::Perf::simpleCounters"))
    ).cast(info_type)

    ps_type = gdb.lookup_type("silk::Perf::ProcessorState").pointer()
    perf_states = gdb.Value(perf_states_base).cast(ps_type)

    cpus = [cpu] if cpu is not None else range(int(sched["processorCount"]))
    slot_bases = [_unique_ptr(perf_states[c]["simpleCounters"]) for c in cpus]

    # SimpleCounter is a single atomic<uint64_t>; its value is the first word.
    counter_size = gdb.lookup_type("silk::Perf::SimpleCounter").sizeof
    for i in range(slot_count):
        total = sum(_u64(base + i * counter_size) for base in slot_bases if base)
        name = _read_c_string(int(infos[i]["name"]))
        print("  %-28s %d" % (name, total))


# ── Commands ──────────────────────────────────────────────────────────────────


class FiberList(gdb.Command):
    """fiber-list [--proxy]

    List all fibers visible in the scheduler's data structures.

    --proxy  Also show proxy fibers (created by getCurrentFiber() on non-fiber
             threads; fiberMain is null since they represent OS threads, not
             fiber workloads).

    Columns: FIBER* (pass to fiber-switchcontext)  STATE  FIBERMAIN address+symbol
    Use 'p *(Fiber*)0xADDR' to inspect all fields of a specific fiber.
    """

    def __init__(self):
        super().__init__("fiber-list", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        show_proxy = "--proxy" in arg

        try:
            sched = _get_scheduler()
        except (RuntimeError, gdb.error) as e:
            print(f"fiber-list: {e}")
            return

        seen = set()

        print(f"  {'FIBER*':<18} {'STATE':<9}  {'FIBERMAIN'}")
        print(f"  {'-'*18} {'-'*9}  {'-'*60}")

        for ptr in _enumerate_fibers(sched, seen, show_proxy=show_proxy):
            print(_format_fiber(ptr))


class FiberSaveContext(gdb.Command):
    """fiber-savecontext

    Save the current GDB thread number and all registers to an in-memory snapshot.
    Must be called before fiber-switchcontext so that fiber-restorecontext can
    return here.

    A new save overwrites the previous one (prints a warning).
    """

    def __init__(self):
        super().__init__("fiber-savecontext", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        global _saved_ctx
        if _saved_ctx is not None:
            print("fiber-savecontext: warning: overwriting previous saved context")

        # Register reads are selected-frame-relative; with an older frame
        # selected (e.g. by crash-dumper.py's silk-frame search) they return
        # that frame's unwound PC/SP, and restoring those would resume the
        # thread mid-stack, abandoning the frames below. Snapshot the newest
        # frame's registers - the thread's true state - then put the caller's
        # frame selection back.
        selected_frame = gdb.selected_frame()
        gdb.newest_frame().select()
        try:
            arch = _arch()
            thread_num = gdb.selected_thread().num
            regs = {r: _get_reg(r) for r in _ALL_REGS[arch]}
        finally:
            selected_frame.select()

        _saved_ctx = {"arch": arch, "thread_num": thread_num, "regs": regs}

        pc_reg = _PC_REG[arch]
        print(
            f"fiber-savecontext: saved (thread {thread_num}, arch={arch}, "
            f"{pc_reg}=0x{regs[pc_reg]:x})"
        )


class FiberRestoreContext(gdb.Command):
    """fiber-restorecontext

    Restore the thread and registers saved by fiber-savecontext.
    """

    def __init__(self):
        super().__init__("fiber-restorecontext", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        global _saved_ctx
        if _saved_ctx is None:
            print(
                "fiber-restorecontext: no saved context (run fiber-savecontext first)"
            )
            return

        # Switch back to the original thread.
        target_num = _saved_ctx["thread_num"]
        for thread in gdb.inferiors()[0].threads():
            if thread.num == target_num:
                thread.switch()
                break
        else:
            print(
                f"fiber-restorecontext: warning: thread {target_num} no longer exists"
            )

        # Restore all registers.
        for reg, value in _saved_ctx["regs"].items():
            _set_reg(reg, value)

        pc_reg = _PC_REG[_saved_ctx["arch"]]
        print(
            f"fiber-restorecontext: restored (thread {target_num}, "
            f"{pc_reg}=0x{_saved_ctx['regs'][pc_reg]:x})"
        )
        gdb.execute("frame 0")


class FiberSwitchContext(gdb.Command):
    """fiber-switchcontext <Fiber*>

    Switch the current GDB register state to the saved context of a SUSPENDED or
    READY fiber.  The fiber is identified by its Fiber* address (as shown by
    fiber-list).

    After this command, 'bt' shows the fiber's call stack.

    For RUNNING fibers (on a scheduler or worker thread) use 'thread N' instead --
    no register manipulation is needed.

    Call fiber-savecontext first so that fiber-restorecontext can return here.
    """

    def __init__(self):
        super().__init__("fiber-switchcontext", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        arg = arg.strip()
        if not arg:
            print("usage: fiber-switchcontext <Fiber*>")
            return
        if _saved_ctx is None:
            print(
                "fiber-switchcontext: warning: no saved context -- "
                "run fiber-savecontext first or fiber-restorecontext will not work"
            )

        try:
            ptr = int(gdb.parse_and_eval(arg))
        except gdb.error as e:
            print(f"fiber-switchcontext: cannot parse address: {e}")
            return

        try:
            fiber = _fiber_val(ptr)
        except gdb.error as e:
            print(f"fiber-switchcontext: cannot read Fiber at 0x{ptr:x}: {e}")
            return

        state = _fiber_state_str(fiber)
        if state not in ("SUSPENDED", "SUSPEND_REQUESTED", "READY"):
            print(
                f"fiber-switchcontext: fiber 0x{ptr:x} is {state} -- "
                f"use 'thread N' for RUNNING fibers"
            )
            return

        fctx = int(fiber["fiberContext"])
        if not fctx:
            print(f"fiber-switchcontext: fiber 0x{ptr:x} has null fiberContext")
            return

        arch = _arch()
        frame_regs = _FRAME_REGS[arch]
        frame_size = _FRAME_SIZE[arch]
        sp_reg = _SP_REG[arch]
        pc_reg = _PC_REG[arch]
        pc_offset = _PC_OFFSET[arch]

        # Read the Boost.Context frame from the fiber's saved stack.
        frame_data = _read(fctx, frame_size)

        # Restore callee-saved registers.
        for reg, offset in frame_regs:
            value = struct.unpack_from("<Q", frame_data, offset)[0]
            _set_reg(reg, value)

        # Restore SP to just above the frame (the fiber's live stack region).
        _set_reg(sp_reg, fctx + frame_size)

        # Set PC.  On aarch64, x30 (lr) holds the resume address; also set pc.
        pc_value = struct.unpack_from("<Q", frame_data, pc_offset)[0]
        if arch == "aarch64":
            _set_reg("pc", pc_value)

        fmain = int(fiber["fiberMain"])
        print(
            f"fiber-switchcontext: switched to 0x{ptr:x} "
            f"(state={state}, {sp_reg}=0x{fctx + frame_size:x}, "
            f"{pc_reg}=0x{pc_value:x}, fiberMain={_resolve_fn(fmain)})"
        )
        gdb.execute("frame 0")


class FiberDumpSleep(gdb.Command):
    """fiber-dump-sleep [cpu]

    Dump the scheduler's sleep state: a per-processor table (sleeping flag,
    wakeup deadline, sleep/cancel queue occupancy) followed, per processor, by
    the SleepFutures held in its sleepTree, sleepQueue and cancelQueue -- read
    straight from those structures, each with its deadline, overdueCycles,
    flags, isSet and waiter.

    A lost sleep wakeup shows up as a sleepTree entry with positive
    overdueCycles (its deadline is already past) that is still un-set.

    With no argument, all processors are shown.  Pass a 0-based processor index
    to restrict the output to one CPU.
    """

    def __init__(self):
        super().__init__("fiber-dump-sleep", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        try:
            cpu = _parse_cpu_arg(arg)
        except ValueError:
            print("fiber-dump-sleep: cpu argument must be an integer")
            return

        try:
            sched = _get_scheduler()
        except (RuntimeError, gdb.error) as error:
            print(f"fiber-dump-sleep: {error}")
            return

        proc_states, count = _processor_states(sched)
        if cpu is not None and not (0 <= cpu < count):
            print(f"fiber-dump-sleep: cpu {cpu} out of range (0..{count - 1})")
            return

        print("===== silk sleep state =====")
        now_estimate = _dump_sleep_table(proc_states, count, cpu)
        _dump_processor_sleepers(proc_states, count, cpu, now_estimate)


class FiberDumpUring(gdb.Command):
    """fiber-dump-uring [cpu]

    Dump the per-processor io_uring SQ/CQ ring state: ready/unconsumed CQEs,
    CQ overflow count, in-flight and pending SQEs, and the kernel SQ flags.
    Any processor with unconsumed CQEs also gets those CQEs decoded
    (CANCEL/TIMEOUT/DOORBELL or an IoFuture), naming the stuck completion.

    The lost-wakeup signature is a parked processor (sleeping=1) with cqReady>0
    or the OVERFLOW flag set: io_uring_enter2 blocked instead of honouring its
    EXT_ARG timeout.

    With no argument, all processors are shown.  Pass a 0-based processor index
    to restrict the output to one CPU.
    """

    def __init__(self):
        super().__init__("fiber-dump-uring", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        try:
            cpu = _parse_cpu_arg(arg)
        except ValueError:
            print("fiber-dump-uring: cpu argument must be an integer")
            return

        try:
            sched = _get_scheduler()
        except (RuntimeError, gdb.error) as error:
            print(f"fiber-dump-uring: {error}")
            return

        proc_states, count = _processor_states(sched)
        if cpu is not None and not (0 <= cpu < count):
            print(f"fiber-dump-uring: cpu {cpu} out of range (0..{count - 1})")
            return

        print("===== silk io_uring state =====")
        _dump_uring_table(proc_states, count, cpu)


class FiberDumpScheduler(gdb.Command):
    """fiber-dump-scheduler

    Dump the scheduler-wide state.
    """

    def __init__(self):
        super().__init__("fiber-dump-scheduler", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        try:
            sched = _get_scheduler()
        except (RuntimeError, gdb.error) as error:
            print(f"fiber-dump-scheduler: {error}")
            return

        print("===== silk scheduler state =====")
        try:
            _dump_scheduler_state(sched)
        except gdb.error as error:
            print(f"fiber-dump-scheduler: {error}")


class FiberDumpCounters(gdb.Command):
    """fiber-dump-counters [cpu]

    Dump every registered Perf simple counter.

    Imbalanced counter pairs name the failed hand-off: FiberStarted >
    FiberStopped means an injected fiber never finished; ProxyFiberParked >
    ProxyFiberWaked means an external waiter never got its wake.

    With no argument, counter values are accumulated across all CPUs.  Pass a
    0-based processor index to show that CPU's own slot values instead.
    """

    def __init__(self):
        super().__init__("fiber-dump-counters", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        try:
            cpu = _parse_cpu_arg(arg)
        except ValueError:
            print("fiber-dump-counters: cpu argument must be an integer")
            return

        try:
            sched = _get_scheduler()
        except (RuntimeError, gdb.error) as error:
            print(f"fiber-dump-counters: {error}")
            return

        count = int(sched["processorCount"])
        if cpu is not None and not (0 <= cpu < count):
            print(f"fiber-dump-counters: cpu {cpu} out of range (0..{count - 1})")
            return

        print("===== silk perf counters =====")
        try:
            _dump_counter_table(sched, cpu)
        except gdb.error as error:
            print(f"fiber-dump-counters: {error}")


# --- Trace ---------------------------------------------------------------------

_TRACE_ARG_TYPES = ["uint", "int", "bool", "enum", "pointer", "fiber", "text", "cpu"]
_TRACE_THREAD_KINDS = ["none", "scheduler", "worker", "external"]
_TRACE_SLOT = 32
_TRACE_CONTINUATION = 0xFFFF
_TRACE_INVALID_PROCESSOR = 1 << 10
# The id page of each of silk's own providers; an event on another page is never a built-in one.
_TRACE_SILK_PAGES = {"Scheduler": 0x0, "Trace": 0xF}
# The 16-bit unsigned arguments of silk's own events that are processor numbers in a binary without the
# cpu type; widths are not.
_TRACE_LEGACY_PROCESSOR_ARGS = {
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
# Pointer arguments that hold a function address.
_TRACE_FUNCTION_ARGS = ("callback", "entry")
_TRACE_ANCHOR = "silk::Tracer::dump(int, silk::Error*)"
_TRACE_ANCHOR_MANGLED = "_ZN4silk6Tracer4dumpEiPNS_5ErrorE"


def _trace_state():
    """Return the silk::Tracer::state gdb.Value; raise when the tracer is not initialized."""
    state = gdb.parse_and_eval("silk::Tracer::state")
    if int(state["buffers"]) == 0:
        raise RuntimeError("the tracer is not initialized")
    return state


def _trace_field(value, name):
    """Return the field name of a gdb.Value, or None when the binary predates it."""
    try:
        return value[name]
    except gdb.error:
        return None


def _trace_providers(state):
    """Yield the silk::TraceProvider gdb.Value of every registered provider."""
    provider_type = gdb.lookup_type("silk::TraceProvider").pointer()
    address = int(_atomic_load(state["providers"]))
    while address:
        provider = gdb.Value(address).cast(provider_type).dereference()
        yield provider
        address = int(provider["next"])


def _trace_schema(state):
    """Return {event id: (name, slot count, [(name, type, lane, shift, bits, enum names)], provider)}."""
    events = {}
    for provider in _trace_providers(state):
        provider_name = provider["name"].string()
        for i in range(int(provider["eventCount"])):
            event = provider["events"][i]
            args = []
            for j in range(int(event["argCount"])):
                arg = event["args"][j]
                type_id = int(arg["type"])
                enum_names = [arg["enumNames"][k].string() for k in range(int(arg["enumCount"]))]
                args.append(
                    [
                        arg["name"].string(),
                        _TRACE_ARG_TYPES[type_id] if type_id < len(_TRACE_ARG_TYPES) else "uint",
                        int(arg["lane"]),
                        int(arg["shift"]),
                        int(arg["bits"]),
                        enum_names,
                    ]
                )
            events[int(event["id"])] = (event["name"].string(), int(event["slotCount"]), args, provider_name)
    # A binary without the cpu type: silk's 16-bit processor arguments use the sentinel all the same.
    if not any(arg[1] == "cpu" for _, _, args, _ in events.values() for arg in args):
        for event_id, (name, _, args, provider_name) in events.items():
            if not _trace_is_builtin(event_id, provider_name):
                continue
            legacy = _TRACE_LEGACY_PROCESSOR_ARGS.get((provider_name, name), ())
            for arg in args:
                if arg[0] in legacy and arg[1] == "uint" and arg[4] == 16:
                    arg[1] = "cpu"
    return events


def _trace_is_builtin(event_id, provider):
    """Return True for an event of silk's own providers on their reserved id page."""
    return _TRACE_SILK_PAGES.get(provider) == event_id >> 12


def _trace_event_id(events, provider, name):
    """Return the id of a built-in event, or None."""
    for event_id, (event_name, _, _, provider_name) in events.items():
        if provider_name == provider and event_name == name and _trace_is_builtin(event_id, provider):
            return event_id
    return None


def _trace_valid_first(write_index, claim_index, capacity):
    """Return the first committed slot of a ring. A writer stopped inside a record may have overwritten
    the slots up to its claim; a binary without claimIndex allows one record of up to two slots."""
    claimed = claim_index if claim_index is not None else write_index + 2
    return min(write_index, max(0, max(write_index, claimed) - capacity))


def _trace_buffers(state):
    """Yield a dict per ring: index, kind, processor, thread id, owner start, words address, slot mask,
    write index and the first committed slot."""
    for index in range(int(state["bufferCount"])):
        buffer = state["buffers"][index]
        write_index = int(_atomic_load(buffer["writeIndex"]))
        claim = _trace_field(buffer, "claimIndex")
        claim_index = int(_atomic_load(claim)) if claim is not None else None
        capacity = int(buffer["slotMask"]) + 1
        yield {
            "index": index,
            "kind": _TRACE_THREAD_KINDS[int(buffer["threadKind"])],
            "processor": int(buffer["processorNumber"]),
            "thread_id": int(buffer["threadId"]),
            "owner_start": int(buffer["ownerStartIndex"]),
            "words": int(buffer["words"]),
            "mask": capacity - 1,
            "write_index": write_index,
            "valid_first": _trace_valid_first(write_index, claim_index, capacity),
        }


def _trace_read_slots(words, mask, first, end):
    """Read slots [first, end) of a ring as a list of four-word tuples."""
    capacity = mask + 1
    data = b""
    index = first
    while index < end:
        position = index & mask
        chunk = min(end - index, capacity - position)
        data += _read(words + position * _TRACE_SLOT, chunk * _TRACE_SLOT)
        index += chunk
    return list(struct.iter_unpack("<QQQQ", data))


def _trace_decode_at(events, slots, i):
    """Decode the record at slots[i]: (cycles, cpu, event id, values, slot count), or None for a continuation
    slot and for a two-slot record whose second slot is missing or not a continuation."""
    cycles, word1, word2, word3 = slots[i]
    event_id = word1 & 0xFFFF
    if event_id == _TRACE_CONTINUATION:
        return None
    _, slot_count, args, _ = events.get(event_id, ("unknown(%d)" % event_id, 1, [], ""))
    lanes = [word1 >> 32, word2, word3, 0, 0, 0]
    if slot_count == 2:
        if i + 1 >= len(slots) or slots[i + 1][1] & 0xFFFF != _TRACE_CONTINUATION:
            return None
        next_word0, _, next_word2, next_word3 = slots[i + 1]
        lanes[3:] = [next_word0, next_word2, next_word3]
    values = []
    for _, arg_type, lane, shift, bits, _ in args:
        value = lanes[lane] >> shift
        if bits < 64:
            value &= (1 << bits) - 1
        if arg_type == "int" and value >= 1 << (bits - 1):
            value -= 1 << bits
        values.append(value)
    return cycles, (word1 >> 16) & 0xFFFF, event_id, values, slot_count


def _trace_decode(events, slots, first, start):
    """Decode slots[start:] of a ring whose slots[0] is write index first into (slot index, cycles, cpu,
    event id, values); return them and the count of two-slot records dropped for a bad second slot."""
    records = []
    dropped = 0
    i = start
    while i < len(slots):
        decoded = _trace_decode_at(events, slots, i)
        if decoded is None:
            if slots[i][1] & 0xFFFF != _TRACE_CONTINUATION:
                dropped += 1
            i += 1
            continue
        cycles, record_cpu, event_id, values, slot_count = decoded
        records.append((first + i, cycles, record_cpu, event_id, values))
        i += slot_count
    return records, dropped


def _trace_owner_label(kind, thread_id, processor):
    return "cpu%d" % processor if kind == "scheduler" else "%s%d" % (kind, thread_id)


class _TraceRingOwners:
    """The owner label of each slot of a ring: the ThreadAttach records split it; slots before the first
    attach belong to the current owner only when it attached before the first valid slot."""

    def __init__(self, ring, attaches, kind_names):
        self.slots = []
        self.labels = []
        self.first_label = "ring%d?" % ring["index"]
        if ring["owner_start"] <= ring["valid_first"] and ring["kind"] != "none":
            self.first_label = _trace_owner_label(ring["kind"], ring["thread_id"], ring["processor"])
        for slot, values in attaches:
            thread_id, processor, kind = values
            kind_name = kind_names[kind].lower() if kind < len(kind_names) else "none"
            self.slots.append(slot)
            self.labels.append(_trace_owner_label(kind_name, thread_id, processor))

    def get_label(self, slot):
        index = bisect.bisect_right(self.slots, slot) - 1
        return self.labels[index] if index >= 0 else self.first_label


def _trace_fiber_name(entry):
    """The short name of a fiber entry function, or None when gdb cannot resolve it."""
    symbol = _trace_resolve(entry)
    if symbol.startswith("0x") or symbol == "null":
        return None
    name = symbol.split(" at ")[0].split(" + ")[0].split("(")[0]
    return "::".join(name.split("::")[-2:])


# Resolved function addresses, by (inferior, program space file, address); cleared when gdb loads or drops
# symbol files, so another core or binary at the same addresses never reuses these names.
_TRACE_SYMBOLS = {}


def _trace_clear_symbols(event):
    _TRACE_SYMBOLS.clear()


gdb.events.new_objfile.connect(_trace_clear_symbols)
gdb.events.clear_objfiles.connect(_trace_clear_symbols)
if hasattr(gdb.events, "free_objfile"):
    gdb.events.free_objfile.connect(_trace_clear_symbols)


def _trace_resolve(address):
    key = (gdb.selected_inferior().num, gdb.current_progspace().filename, address)
    if key not in _TRACE_SYMBOLS:
        _TRACE_SYMBOLS[key] = _resolve_fn(address)
    return _TRACE_SYMBOLS[key]


def _trace_format_fiber(value, names=None):
    counter = value & ((1 << 46) - 1)
    category = value >> 56
    text = "%d:%d" % ((value >> 46) & 0x3FF, counter)
    text += "/c%d" % category if category else ""
    name = names.get(value) if names else None
    return text + ("(%s)" % name if name else "")


def _trace_format_value(arg, value, names=None):
    arg_name, arg_type, _, _, _, enum_names = arg
    if arg_type == "fiber":
        return _trace_format_fiber(value, names)
    if arg_type == "pointer":
        return _trace_resolve(value) if arg_name in _TRACE_FUNCTION_ARGS else "0x%x" % value
    if arg_type == "enum":
        return enum_names[value] if value < len(enum_names) else str(value)
    if arg_type == "bool":
        return "true" if value else "false"
    if arg_type == "text":
        return value.to_bytes(8, "little").rstrip(b"\0").decode("ascii", "replace")
    if arg_type == "cpu" and value == _TRACE_INVALID_PROCESSOR:
        return "-"
    return str(value)


def _trace_format_args(args, values, names):
    """Return "name=value ..." of a record; text parts base0, base1, ... print as one base=text."""
    parts = []
    for arg, value in zip(args, values):
        text = _trace_format_value(arg, value, names)
        if arg[1] == "text":
            base = arg[0].rstrip("0123456789")
            if parts and parts[-1][0] == base and arg[0] != base + "0":
                parts[-1][1] += text
                continue
            parts.append([base, text])
            continue
        parts.append([arg[0], text])
    return " ".join("%s=%s" % (name, text) for name, text in parts)


def _trace_parse_fiber(text):
    """Return the FiberId of a cpu:counter[/cCATEGORY] label; raise ValueError for another text."""
    match = re.fullmatch(r"(\d+):(\d+)(?:/c(\d+))?(?:\(.*\))?", text)
    if not match:
        raise ValueError("fiber %s is not cpu:counter[/cCATEGORY]" % text)
    cpu, counter, category = int(match[1]), int(match[2]), int(match[3] or 0)
    if cpu > 0x3FF or counter >= 1 << 46 or category > 0xFF:
        raise ValueError("fiber %s is out of range" % text)
    return counter | cpu << 46 | category << 56


def _trace_get_capture_cycles(state):
    capture = _trace_field(state, "captureStartCycles")
    return int(capture) if capture is not None else 0


def _dump_trace(last, cpu, fiber):
    state = _trace_state()
    events = _trace_schema(state)
    frequency = int(state["tscFrequency"]) or 1
    capture = _trace_get_capture_cycles(state)
    attach_id = _trace_event_id(events, "Trace", "ThreadAttach")
    create_id = _trace_event_id(events, "Scheduler", "FiberCreate")
    name_id = _trace_event_id(events, "Scheduler", "FiberName")
    kind_names = []
    attach_positions = []
    if attach_id is not None:
        attach_args = [arg[0] for arg in events[attach_id][2]]
        attach_positions = [attach_args.index(name) for name in ("threadId", "processor", "kind")]
        kind_names = events[attach_id][2][attach_positions[2]][5]
    # An older schema has FiberCreate without entry.
    create_positions = []
    if create_id is not None:
        create_args = [arg[0] for arg in events[create_id][2]]
        if "fiber" in create_args and "entry" in create_args:
            create_positions = [create_args.index(name) for name in ("fiber", "entry")]

    merged = []
    names = {}
    dropped = 0
    for ring in _trace_buffers(state):
        first, end = ring["valid_first"], ring["write_index"]
        if first == end:
            continue
        slots = _trace_read_slots(ring["words"], ring["mask"], first, end)
        # Ownership and fiber names come from the whole ring; the records shown from its newest slots,
        # or from the whole ring for a fiber filter.
        attaches = []
        for i, (_, word1, _, _) in enumerate(slots):
            event_id = word1 & 0xFFFF
            if event_id not in (attach_id, create_id, name_id):
                continue
            decoded = _trace_decode_at(events, slots, i)
            if decoded is None:
                continue
            cycles, _, _, values, _ = decoded
            # An attach before the capture start still tells the owner of the records after it.
            if event_id == attach_id:
                attaches.append((first + i, [values[position] for position in attach_positions]))
            elif cycles < capture:
                continue
            elif event_id == create_id:
                if not create_positions:
                    continue
                fiber_id, entry = (values[position] for position in create_positions)
                if fiber_id not in names:
                    names[fiber_id] = (0, _trace_fiber_name(entry))
            else:
                text = _trace_format_args(events[name_id][2], values, None)
                if cycles >= names.get(values[0], (0, None))[0]:
                    names[values[0]] = (cycles, text.partition("name=")[2] or None)
        owners = _TraceRingOwners(ring, attaches, kind_names)
        start = 0 if fiber is not None else max(0, len(slots) - (2 * last + 1))
        records, ring_dropped = _trace_decode(events, slots, first, start)
        dropped += ring_dropped
        for slot, cycles, record_cpu, event_id, values in records:
            if cycles < capture:
                continue
            label = owners.get_label(slot)
            if cpu is not None and label != "cpu%d" % cpu:
                continue
            name, _, args, _ = events.get(event_id, ("unknown(%d)" % event_id, 1, [], ""))
            if fiber is not None and fiber not in [v for a, v in zip(args, values) if a[1] == "fiber"]:
                continue
            merged.append((cycles, label, record_cpu, name, args, values))

    merged.sort(key=lambda record: record[0])
    merged = merged[-last:]
    if not merged:
        print("(no trace records)")
        return

    fiber_names = {value: name for value, (_, name) in names.items() if name}
    newest = merged[-1][0]
    for cycles, label, record_cpu, name, args, values in merged:
        text = _trace_format_args(args, values, fiber_names)
        print("%14.3f us  %-16s @%-3d %-18s %s" % ((cycles - newest) * 1e6 / frequency, label, record_cpu, name, text))
    if dropped:
        print("(%d two-slot records dropped: the second slot is not a continuation)" % dropped)


def _trace_is_anchor(address):
    """Return True when address is Tracer::dump(int, Error *), as far as gdb can name it."""
    try:
        text = gdb.execute("info symbol %d" % address, to_string=True)
    except gdb.error:
        return True
    return "No symbol" in text or "dump(int" in text or _TRACE_ANCHOR_MANGLED in text


def _trace_anchor_address():
    """Return the run-time address of Tracer::dump(int, Error *), the dump's anchor; 0 when gdb has no symbol.
    gdb versions differ in the expressions they resolve: try a typed function pointer, the demangled name and
    the minimal symbol, and keep only an address that names the fd overload."""
    expressions = (
        "(unsigned long)(int (*)(int, silk::Error *))silk::Tracer::dump",
        "(unsigned long)&'%s'" % _TRACE_ANCHOR,
        "(unsigned long)&'%s'" % _TRACE_ANCHOR_MANGLED,
    )
    for expression in expressions:
        try:
            address = int(gdb.parse_and_eval(expression))
        except (gdb.error, RuntimeError, ValueError):
            continue
        if address and _trace_is_anchor(address):
            return address
    try:
        text = gdb.execute("info address %s" % _TRACE_ANCHOR_MANGLED, to_string=True)
        match = re.search(r"\b0x[0-9a-fA-F]+", text)
        if match and _trace_is_anchor(int(match.group(0), 16)):
            return int(match.group(0), 16)
    except gdb.error:
        pass
    return 0


# Slots read from the inferior at a time.
_TRACE_CHUNK_SLOTS = 4096


def _trace_read_ring(ring, keep, scan):
    """Read the slots [write index - capacity, write index) of a ring once, in chunks. Return their bytes
    when keep, and, when scan, the largest TSC of a committed record header: a continuation slot carries no
    TSC, and a record may carry an earlier TSC than the one before it, so every header counts."""
    mask, write_index = ring["mask"], ring["write_index"]
    capacity = mask + 1
    index = write_index - min(write_index, capacity) if keep else ring["valid_first"]
    chunks = []
    newest = 0
    while index < write_index:
        position = index & mask
        count = min(write_index - index, capacity - position, _TRACE_CHUNK_SLOTS)
        data = _read(ring["words"] + position * _TRACE_SLOT, count * _TRACE_SLOT)
        if keep:
            chunks.append(data)
        skip = max(0, ring["valid_first"] - index)
        if scan and skip < count:
            words = memoryview(data).cast("Q")
            headers = zip(words[skip * 4 :: 4], words[skip * 4 + 1 :: 4])
            newest = max(
                [newest] + [cycles for cycles, word1 in headers if word1 & 0xFFFF != _TRACE_CONTINUATION]
            )
        index += count
    return b"".join(chunks), newest


def _trace_get_newest_cycles(rings):
    """Return the largest TSC of any committed record header of any ring."""
    return max([0] + [_trace_read_ring(ring, False, True)[1] for ring in rings])


def _trace_get_history(state):
    """Return the retained history entries, oldest first, the history array and the change count gdb.Value;
    empty when the binary keeps no history."""
    history = _trace_field(state, "maskHistory")
    count = _trace_field(state, "maskChangeCount")
    if history is None or count is None:
        return [], history, count
    size = history.type.range()[1] + 1
    return [history[i % size] for i in range(max(0, int(count) - size), int(count))], history, count


def _trace_has_switch_history(state):
    """Return True when the binary records event switches in its change history."""
    history = _trace_field(state, "maskHistory")
    return history is not None and _trace_field(history[0], "eventId") is not None


def _trace_history_lines(state, newest):
    """Return the mask, switch, snapshot and capture schema lines from the tracer state, oldest change first.
    A history that lost older entries and starts with a switch gets the group mask of that entry first. The
    snapshot is the newest TSC of a record or a history entry: with every thread stopped, nothing comes after
    it. A
    binary without event switch history gets no switch and no snapshot line, so the readout treats its event
    coverage as unknown."""
    entries, history, count = _trace_get_history(state)
    switches = _trace_has_switch_history(state)
    lines = []
    if history is not None and count is not None:
        size = history.type.range()[1] + 1
        count = int(count)
        for i, change in zip(range(max(0, count - size), count), entries):
            cycles = int(change["cycles"])
            newest = max(newest, cycles)
            kind = int(change["kind"]) if switches else 0
            # The TSC by which every thread saw the change, when the binary records it; 0 is unproven.
            published = _trace_field(change, "publishedCycles")
            suffix = " %d" % int(published) if published is not None else ""
            if kind == 0:
                lines.append("mask %d %d%s" % (cycles, int(change["groupMask"]), suffix))
                continue
            if i == count - size:
                # The baseline of a truncated history is no change: it is published at its own TSC.
                baseline = " %d" % cycles if published is not None else ""
                lines.append("mask %d %d%s" % (cycles, int(change["groupMask"]), baseline))
            lines.append("switch %d %d %d%s" % (cycles, int(change["eventId"]), int(kind == 1), suffix))
        if switches and count > size:
            lines.append("history-truncated")
        missing = _trace_field(state, "missingBufferCount")
        if switches and missing is not None and int(_atomic_load(missing)):
            lines.append("missing-buffers %d" % int(_atomic_load(missing)))
        if switches:
            lines.append("snapshot %d" % newest)
    capture = _trace_get_capture_cycles(state)
    if capture:
        lines.append("capture %d" % capture)
    return lines


def _trace_check_stopped(command):
    """Raise in non-stop mode while a thread of the inferior runs: the rings and the history change under a
    running writer. In all-stop mode every thread is stopped whenever a command runs."""
    if not gdb.parameter("non-stop"):
        return
    if any(thread.is_running() for thread in gdb.selected_inferior().threads()):
        raise RuntimeError("%s needs every thread stopped: use all-stop mode, or interrupt every thread" % command)


def _trace_is_core():
    """Return True when the inferior is a core file, which gdb cannot change or call into."""
    connection = getattr(gdb.selected_inferior(), "connection", None)
    if connection is not None:
        return connection.type == "core"
    try:
        return "core dump" in gdb.execute("info target", to_string=True)
    except gdb.error:
        return False


def _trace_read_tsc():
    """Return the inferior's current TSC through an inferior call of silk::Tsc::getCycles, or None when the
    binary has no out-of-line copy of it or the call fails."""
    try:
        return int(gdb.parse_and_eval("silk::Tsc::getCycles()"))
    except (gdb.error, RuntimeError):
        return None


def _trace_record_mask(state, mask):
    """Append a group mask change to the tracer's history, stamped with the inferior's current TSC, read
    through an inferior call, and at least one past both the newest record and the newest history entry:
    every thread is stopped, so every later record is stamped after it. Without the call, the stamp is the
    latter and the change looks earlier than it was. Every field is encoded before the first write to the
    inferior. A binary without a history records nothing."""
    entries, history, count = _trace_get_history(state)
    if history is None:
        return False
    lock = _trace_field(state, "providerLock")
    flag = _trace_field(lock, "flag") if lock is not None else None
    if flag is not None and int(_atomic_load(flag)):
        raise RuntimeError("a thread holds the tracer's providerLock inside a configuration change; resume it first")
    size = history.type.range()[1] + 1
    change = history[int(count) % size]
    newest = max([_trace_get_newest_cycles(list(_trace_buffers(state)))] + [int(entry["cycles"]) for entry in entries])
    cycles = max(newest + 1, _trace_read_tsc() or 0)
    writes = []
    # Every thread is stopped, so every thread sees the new mask when it resumes: published at the stamp.
    fields = (("cycles", cycles), ("groupMask", mask), ("eventId", 0), ("kind", 0), ("publishedCycles", cycles))
    for name, value in fields:
        field = _trace_field(change, name)
        if field is not None:
            writes.append((int(field.address), value.to_bytes(field.type.sizeof, "little")))
    writes.append((int(count.address), (int(count) + 1).to_bytes(count.type.sizeof, "little")))
    inferior = gdb.selected_inferior()
    for address, data in writes:
        inferior.write_memory(address, data)
    return True


def _trace_is_disabled(provider, index):
    """Return True when the switch of the provider's event index is off; False for a binary without switches."""
    disabled = _trace_field(provider, "disabledEvents")
    if disabled is None or not int(disabled):
        return False
    return bool(int(_atomic_load(disabled[index // 64])) >> (index % 64) & 1)


def _save_trace(path):
    """Write the rings in the Tracer::dump format; works on a core, where no code can run."""
    _trace_check_stopped("fiber-trace-save")
    state = _trace_state()
    switches = _trace_has_switch_history(state)
    frequency = int(state["tscFrequency"])
    anchor = state["initializeAnchor"]
    rings = list(_trace_buffers(state))
    # One read of each ring: its bytes, and the newest TSC for the snapshot line when one is written.
    ring_data = [_trace_read_ring(ring, True, switches) for ring in rings]
    newest = max([0] + [ring_newest for _, ring_newest in ring_data])

    with open(path, "wb") as out:
        out.write(b"SILKTRC\0")
        out.write(struct.pack("<II", 1, len(rings)))
        out.write(struct.pack("<Q", frequency))
        out.write(struct.pack("<QQQ", int(anchor["cycles"]), int(anchor["monotonicNs"]), int(anchor["realtimeNs"])))
        out.write(struct.pack("<QQQ", 0, 0, 0))
        out.write(struct.pack("<Q", _trace_anchor_address()))

        lines = []
        for provider in _trace_providers(state):
            lines.append("provider %s %d %d" % (provider["name"].string(), int(provider["idBase"]), int(provider["eventCount"])))
            for i in range(int(provider["groupCount"])):
                group = provider["groups"][i]
                lines.append("group %d %s" % (int(group["bit"]), group["name"].string()))
            for i in range(int(provider["eventCount"])):
                event = provider["events"][i]
                lines.append(
                    "event %d %s %d %d %d"
                    % (int(event["id"]), event["name"].string(), int(event["group"]), int(event["slotCount"]), int(event["argCount"]))
                )
                for j in range(int(event["argCount"])):
                    arg = event["args"][j]
                    line = "arg %s %d %d %d %d" % (
                        arg["name"].string(), int(arg["type"]), int(arg["lane"]), int(arg["shift"]), int(arg["bits"]))
                    enum_names = [arg["enumNames"][k].string() for k in range(int(arg["enumCount"]))]
                    if enum_names:
                        line += " " + ",".join(enum_names)
                    lines.append(line)
                if _trace_is_disabled(provider, i):
                    lines.append("disabled %d" % int(event["id"]))
        lines += _trace_history_lines(state, newest)
        lines.append("end")
        out.write(("\n".join(lines) + "\n").encode())

        for ring, (data, _) in zip(rings, ring_data):
            mask, write_index = ring["mask"], ring["write_index"]
            capacity = mask + 1
            first = write_index - min(write_index, capacity)
            out.write(
                struct.pack(
                    "<QQQQiHBB",
                    first,
                    write_index - first,
                    capacity,
                    ring["owner_start"],
                    ring["thread_id"],
                    ring["processor"],
                    _TRACE_THREAD_KINDS.index(ring["kind"]),
                    0,
                )
            )
            out.write(data)
            out.write(struct.pack("<Q", max(first, ring["valid_first"])))
    print("fiber-trace-save: wrote %s" % path)


class FiberDumpTrace(gdb.Command):
    """fiber-dump-trace [--last N] [--cpu C] [--fiber CPU:COUNTER]

    Print the newest trace records of every thread ring merged by time, newest last (default 50).
    Times are relative to the newest record. Each record names the thread that owned its ring slot,
    fibers print with their FiberName or entry function, and suspend callbacks and entry functions
    print as symbols. --cpu keeps one scheduler thread's records; --fiber keeps the records that name
    the fiber. Works on a live process and on a core.
    """

    def __init__(self):
        super().__init__("fiber-dump-trace", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        last = 50
        cpu = None
        fiber = None
        words = arg.split()
        try:
            for i in range(0, len(words), 2):
                if words[i] == "--last":
                    last = int(words[i + 1])
                    if last <= 0:
                        raise ValueError("--last %d: the count must be positive" % last)
                elif words[i] == "--cpu":
                    cpu = int(words[i + 1])
                elif words[i] == "--fiber":
                    fiber = _trace_parse_fiber(words[i + 1])
                else:
                    raise ValueError(words[i])
        except (ValueError, IndexError) as error:
            print("fiber-dump-trace: bad argument %s" % error)
            return

        try:
            _trace_check_stopped("fiber-dump-trace")
            _dump_trace(last, cpu, fiber)
        except (RuntimeError, gdb.error, gdb.MemoryError) as error:
            print("fiber-dump-trace: %s" % error)


class FiberTraceGroups(gdb.Command):
    """fiber-trace-groups [MASK]

    Print the enabled trace group mask, or set it in a live process with every thread stopped (0 disables
    tracing). Setting it also records the change in the tracer's history, stamped after the newest record,
    so a later dump shows the coverage change.
    """

    def __init__(self):
        super().__init__("fiber-trace-groups", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        try:
            state = _trace_state()
            mask_address = int(state["groupMask"].address)
            if arg.strip():
                mask = int(arg.strip(), 0)
                if not 0 <= mask < 1 << 64:
                    raise ValueError("the mask %s is not a 64-bit unsigned value" % arg.strip())
                if _trace_is_core():
                    raise RuntimeError("a core file cannot be changed; the mask can only be shown")
                _trace_check_stopped("fiber-trace-groups MASK")
                if not _trace_record_mask(state, mask):
                    print("fiber-trace-groups: this binary keeps no group history; dumps cannot show the change")
                gdb.selected_inferior().write_memory(mask_address, struct.pack("<Q", mask))
            print("trace groups: 0x%x" % _u64(mask_address))
        except (RuntimeError, ValueError, gdb.error) as error:
            print("fiber-trace-groups: %s" % error)


class FiberTraceSave(gdb.Command):
    """fiber-trace-save PATH

    Write every trace ring to PATH in the Tracer::dump format, for ./bb trace show / stats / perfetto.
    Each ring's footer cuts the slots a stopped writer may have overwritten.
    """

    def __init__(self):
        super().__init__("fiber-trace-save", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        if not arg.strip():
            print("fiber-trace-save: PATH is required")
            return
        try:
            _save_trace(arg.strip())
        except (RuntimeError, OSError, gdb.error, gdb.MemoryError) as error:
            print("fiber-trace-save: %s" % error)


# ── Register commands ─────────────────────────────────────────────────────────

FiberList()
FiberSaveContext()
FiberSwitchContext()
FiberRestoreContext()
FiberDumpSleep()
FiberDumpUring()
FiberDumpScheduler()
FiberDumpCounters()
FiberDumpTrace()
FiberTraceGroups()
FiberTraceSave()

print("fiber.py loaded -- commands:")
print("  fiber-list [--proxy]")
print("  fiber-savecontext")
print("  fiber-restorecontext")
print("  fiber-switchcontext <Fiber*>")
print("  fiber-dump-sleep [cpu]")
print("  fiber-dump-uring [cpu]")
print("  fiber-dump-scheduler")
print("  fiber-dump-counters [cpu]")
print("  fiber-dump-trace [--last N] [--cpu C] [--fiber CPU:COUNTER]")
print("  fiber-trace-groups [MASK]")
print("  fiber-trace-save PATH")
