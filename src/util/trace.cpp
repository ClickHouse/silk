#include <silk/util/trace.h>

#include <silk/util/error.h>
#include <silk/util/scope-guard.h>

#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <new>

#include <fcntl.h>
#include <strings.h>
#include <time.h>
#include <unistd.h>

#include <sys/mman.h>

namespace silk
{

//
// The tracer's own events.
//

SILK_TRACE_ENUM(TraceThreadKindArg, NONE, SCHEDULER, WORKER, EXTERNAL)

// clang-format off
#define SILK_TRACE_TRACER_GROUPS(x) \
    x(TRACE, 31)

#define SILK_TRACE_TRACER_EVENTS(x) \
    x(ThreadAttach, TRACE, (int32_t, TraceProcessor, TraceThreadKindArg), ("threadId", "processor", "kind"))
// clang-format on

SILK_TRACE_DECLARE_PROVIDER(Trace, 0xF000, SILK_TRACE_TRACER_GROUPS, SILK_TRACE_TRACER_EVENTS)

/** Event id pages that only silk's own providers may use. */
static constexpr uint16_t SCHEDULER_PAGE = 0x0000;
static constexpr uint16_t TRACER_PAGE = 0xF000;

//
// Thread binding.
//

/** The calling thread's binding; valid while generation matches the tracer's. */
struct TraceThreadState
{
    /** Bound buffer; null when none was free. */
    TraceBuffer * buffer = nullptr;
    /** Tracer generation the binding belongs to; zero = unbound. */
    uint64_t generation = 0;
};

/** The calling thread's binding. Read only behind the out-of-line Tracer::getThreadBuffer. */
static constinit thread_local TraceThreadState threadState;

/** Returns an external buffer to the pool at thread exit. */
struct TraceThreadSlot
{
    /** Return the bound external buffer to the pool. */
    ~TraceThreadSlot() noexcept;
};

TraceThreadSlot::~TraceThreadSlot() noexcept
{
    Tracer::detachThread();
}

//
// Dump file layout.
//

/** Leading block of a dump file; the schema text and the buffers follow. */
struct TraceFileHeader
{
    /** "SILKTRC" and a zero byte. */
    char magic[8] = {'S', 'I', 'L', 'K', 'T', 'R', 'C', 0};
    /** Layout version. */
    uint32_t version = 1;
    /** Number of buffer blocks after the schema. */
    uint32_t bufferCount = 0;
    /** TSC frequency in Hz. */
    uint64_t tscFrequency = 0;
    /** Clock sample taken at initialize. */
    TraceClockAnchor initializeAnchor;
    /** Clock sample taken at the dump. */
    TraceClockAnchor dumpAnchor;
    /** Run-time address of Tracer::dump(int, Error *); the readout subtracts its link-time address to symbolize pointers. */
    uint64_t anchorAddress = 0;
};

/** Header of one buffer block; slotCount * 32 bytes of records and a uint64_t validFromIndex follow. */
struct TraceFileBuffer
{
    /** Index of the first slot written to the file. */
    uint64_t firstIndex = 0;
    /** Number of slots written to the file. */
    uint64_t slotCount = 0;
    /** Ring capacity in slots. */
    uint64_t capacity = 0;
    /** writeIndex when the current owner attached. */
    uint64_t ownerStartIndex = 0;
    /** Kernel thread id of the current owner; zero when free. */
    int32_t threadId = 0;
    /** Processor number of a scheduler thread. */
    uint16_t processorNumber = 0;
    /** TraceThreadKind of the current owner. */
    uint8_t threadKind = 0;
    /** Padding. */
    uint8_t reserved = 0;
};

/** Buffered writer for the dump. */
struct TraceDumpStream
{
    /** Staging bytes. */
    char data[4096];
    /** Used staging bytes. */
    uint32_t size = 0;
    /** Destination. */
    int fd = -1;
    /** First write error; later writes are skipped. */
    int r = 0;
};

static void flushDumpStream(TraceDumpStream * stream) noexcept
{
    uint32_t offset = 0;
    while (offset < stream->size && !stream->r)
    {
        ssize_t written = ::write(stream->fd, stream->data + offset, stream->size - offset);
        if (written < 0)
        {
            if (errno != EINTR)
            {
                stream->r = errno;
            }
            continue;
        }
        offset += written;
    }
    stream->size = 0;
}

static void writeDumpBytes(TraceDumpStream * stream, const void * bytes, uint64_t size) noexcept
{
    const char * source = static_cast<const char *>(bytes);
    while (size)
    {
        if (stream->size == sizeof(stream->data))
        {
            flushDumpStream(stream);
        }

        uint64_t chunk = std::min<uint64_t>(size, sizeof(stream->data) - stream->size);
        memcpy(stream->data + stream->size, source, chunk);
        stream->size += chunk;
        source += chunk;
        size -= chunk;
    }
}

static void writeDumpText(TraceDumpStream * stream, const char * text) noexcept
{
    writeDumpBytes(stream, text, strlen(text));
}

static void writeDumpNumber(TraceDumpStream * stream, uint64_t value) noexcept
{
    char digits[24];
    int length = snprintf(digits, sizeof(digits), " %lu", static_cast<unsigned long>(value));
    writeDumpBytes(stream, digits, length);
}

static void writeDumpSchema(TraceDumpStream * stream, const TraceProvider * provider) noexcept
{
    writeDumpText(stream, "provider ");
    writeDumpText(stream, provider->name);
    writeDumpNumber(stream, provider->idBase);
    writeDumpNumber(stream, provider->eventCount);
    writeDumpText(stream, "\n");

    for (uint32_t i = 0; i < provider->groupCount; ++i)
    {
        writeDumpText(stream, "group");
        writeDumpNumber(stream, provider->groups[i].bit);
        writeDumpText(stream, " ");
        writeDumpText(stream, provider->groups[i].name);
        writeDumpText(stream, "\n");
    }

    for (uint32_t i = 0; i < provider->eventCount; ++i)
    {
        const TraceEventInfo & event = provider->events[i];
        writeDumpText(stream, "event");
        writeDumpNumber(stream, event.id);
        writeDumpText(stream, " ");
        writeDumpText(stream, event.name);
        writeDumpNumber(stream, event.group);
        writeDumpNumber(stream, event.slotCount);
        writeDumpNumber(stream, event.argCount);
        writeDumpText(stream, "\n");

        for (uint32_t j = 0; j < event.argCount; ++j)
        {
            const TraceArgInfo & arg = event.args[j];
            writeDumpText(stream, "arg ");
            writeDumpText(stream, arg.name);
            writeDumpNumber(stream, uint32_t(arg.type));
            writeDumpNumber(stream, arg.lane);
            writeDumpNumber(stream, arg.shift);
            writeDumpNumber(stream, arg.bits);
            for (uint32_t k = 0; k < arg.enumCount; ++k)
            {
                writeDumpText(stream, k ? "," : " ");
                writeDumpText(stream, arg.enumNames[k]);
            }
            writeDumpText(stream, "\n");
        }

        // Read without the lock: the history taken after the schemas records every switch that this read can miss.
        if ((provider->disabledEvents[i / 64].load(std::memory_order_relaxed) >> (i % 64)) & 1)
        {
            writeDumpText(stream, "disabled");
            writeDumpNumber(stream, event.id);
            writeDumpText(stream, "\n");
        }
    }
}

static void writeDumpBuffer(TraceDumpStream * stream, const TraceBuffer * buffer, const TraceFileBuffer & header) noexcept
{
    writeDumpBytes(stream, &header, sizeof(TraceFileBuffer));

    // The owner may overwrite slots during the copy: read each word atomically, and cut the overwritten slots
    // with validFromIndex below.
    uint64_t endIndex = header.firstIndex + header.slotCount;
    for (uint64_t index = header.firstIndex; index < endIndex; ++index)
    {
        uint64_t * slot = &buffer->words[(index & buffer->slotMask) * TraceBuffer::SLOT_WORDS];
        uint64_t words[TraceBuffer::SLOT_WORDS];
        for (uint32_t i = 0; i < TraceBuffer::SLOT_WORDS; ++i)
        {
            words[i] = std::atomic_ref<uint64_t>(slot[i]).load(std::memory_order_relaxed);
        }
        writeDumpBytes(stream, words, sizeof(words));
    }

    // Pairs with the release fence in TraceBuffer::write: a copied word of a record written during the copy
    // makes that record's claim visible here, and the claim cuts every slot it may have overwritten.
    std::atomic_thread_fence(std::memory_order_acquire);
    uint64_t claimedIndex = buffer->claimIndex.load(std::memory_order_relaxed);
    uint64_t capacity = header.capacity;
    uint64_t validFromIndex = claimedIndex > capacity ? claimedIndex - capacity : 0;
    validFromIndex = std::max(validFromIndex, header.firstIndex);
    writeDumpBytes(stream, &validFromIndex, sizeof(uint64_t));
}

//
// Tracer.
//

static void unmapBuffers(TraceBuffer * buffers, uint32_t count, TraceMemoryCallback * accountUnmapped) noexcept
{
    for (uint32_t i = 0; i < count; ++i)
    {
        uint64_t bytes = (buffers[i].slotMask + 1) * TraceBuffer::SLOT_WORDS * sizeof(uint64_t);
        if (accountUnmapped)
        {
            accountUnmapped(buffers[i].words, bytes);
        }
        ::munmap(buffers[i].words, bytes);
    }
}

int Tracer::initialize(const Options & options, Error * error) noexcept
{
    SILK_ASSERT(!state.buffers, "the tracer is already initialized");

    uint32_t count = options.schedulerBuffers + options.workerBuffers + options.externalBuffers;
    TraceBuffer * buffers = new (std::nothrow) TraceBuffer[count];
    SILK_CHECK_BOOL(buffers, ENOMEM, error, "could not allocate %u trace buffers", count);

    // Anonymous zero pages: a ring costs memory only as its owner writes it, on the owner's NUMA node.
    for (uint32_t i = 0; i < count; ++i)
    {
        uint32_t requested = options.externalSlots;
        if (i < options.schedulerBuffers)
        {
            requested = options.schedulerSlots;
        }
        else if (i < options.schedulerBuffers + options.workerBuffers)
        {
            requested = options.workerSlots;
        }

        uint64_t slots = std::bit_ceil(std::max<uint64_t>(requested, 16));
        uint64_t bytes = slots * TraceBuffer::SLOT_WORDS * sizeof(uint64_t);
        void * memory = ::mmap(nullptr, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE, -1, 0);
        if (memory == MAP_FAILED)
        {
            int r = errno;
            unmapBuffers(buffers, i, options.accountUnmapped);
            delete[] buffers;
            SILK_RETURN_ERROR(r, error, "could not map trace buffer %u of %lu bytes", i, static_cast<unsigned long>(bytes));
        }

        if (options.accountMapped)
        {
            options.accountMapped(memory, bytes);
        }

        // Starts the lifetime of the words without touching the zero pages.
        buffers[i].words = new (memory) uint64_t[slots * TraceBuffer::SLOT_WORDS];
        buffers[i].slotMask = slots - 1;
    }

    {
        std::lock_guard lock(state.poolLock);
        for (uint32_t i = options.schedulerBuffers + options.workerBuffers; i < count; ++i)
        {
            buffers[i].nextFree = state.freeBuffers;
            state.freeBuffers = &buffers[i];
        }

        state.buffers = buffers;
        state.bufferCount = count;
        state.schedulerBuffers = options.schedulerBuffers;
        state.workerBuffers = options.workerBuffers;
        state.accountUnmapped = options.accountUnmapped;
        state.missingBufferCount.store(0, std::memory_order_relaxed);
        state.generation.fetch_add(1, std::memory_order_relaxed);
    }

    {
        std::lock_guard lock(state.providerLock);
        sampleClockAnchor(&state.initializeAnchor);
        state.tscFrequency = Tsc::getFrequency();
        state.maskChangeCount = 0;
        state.captureStartCycles = 0;
    }

    int r = registerProvider(&Trace::provider, error);
    SILK_ASSERT(!r, "could not register the tracer's own events: r=%d", r);

    changeGroups(options.groups, UINT64_MAX, false);
    return 0;
}

void Tracer::destroy() noexcept
{
    state.groupMask.store(0, std::memory_order_relaxed);

    // Retire the pool under the lock: a thread returning its buffer either finished before, or sees the new
    // generation. The callbacks and the unmapping run after the lock is released.
    TraceBuffer * buffers = nullptr;
    uint32_t count = 0;
    TraceMemoryCallback * accountUnmapped = nullptr;
    {
        std::lock_guard lock(state.poolLock);
        if (!state.buffers)
        {
            return;
        }

        state.generation.fetch_add(1, std::memory_order_relaxed);
        buffers = std::exchange(state.buffers, nullptr);
        count = std::exchange(state.bufferCount, 0);
        accountUnmapped = state.accountUnmapped;
        state.freeBuffers = nullptr;
    }

    unmapBuffers(buffers, count, accountUnmapped);
    delete[] buffers;
}

void Tracer::setGroups(uint64_t groupMask) noexcept
{
    changeGroups(groupMask, UINT64_MAX, false);
}

void Tracer::enableGroups(uint64_t groupMask) noexcept
{
    changeGroups(groupMask, 0, false);
}

void Tracer::disableGroups(uint64_t groupMask) noexcept
{
    changeGroups(0, groupMask, false);
}

void Tracer::startCapture(uint64_t groupMask) noexcept
{
    changeGroups(groupMask, UINT64_MAX, true);
}

void Tracer::stopCapture() noexcept
{
    changeGroups(0, UINT64_MAX, false);
}

void Tracer::changeGroups(uint64_t setMask, uint64_t clearMask, bool startsCapture) noexcept
{
    std::lock_guard lock(state.providerLock);
    uint64_t groupMask = (state.groupMask.load(std::memory_order_relaxed) & ~clearMask) | setMask;
    uint64_t cycles = Tsc::getCycles();
    if (startsCapture)
    {
        state.captureStartCycles = cycles;
    }

    recordChange(cycles, groupMask, TraceChangeKind::GROUPS, 0);
    state.groupMask.store(groupMask, std::memory_order_relaxed);
}

void Tracer::recordChange(uint64_t cycles, uint64_t groupMask, TraceChangeKind kind, uint16_t eventId) noexcept
{
    TraceMaskChange & change = state.maskHistory[state.maskChangeCount % TraceState::MASK_HISTORY_SIZE];
    change.cycles = cycles;
    change.groupMask = groupMask;
    change.eventId = eventId;
    change.kind = kind;
    ++state.maskChangeCount;
}

static bool isNameEqual(const char * name, std::string_view other) noexcept
{
    return strlen(name) == other.size() && !strncasecmp(name, other.data(), other.size());
}

int Tracer::parseGroups(std::string_view names, uint64_t * groupMask, Error * error) noexcept
{
    uint64_t mask = 0;
    while (!names.empty())
    {
        size_t comma = names.find(',');
        std::string_view name = names.substr(0, comma);
        names = comma == std::string_view::npos ? std::string_view() : names.substr(comma + 1);
        if (name.empty())
        {
            continue;
        }

        if (name == "all")
        {
            mask = UINT64_MAX;
            continue;
        }

        bool found = false;
        for (TraceProvider * provider = state.providers.load(std::memory_order_acquire); provider && !found; provider = provider->next)
        {
            for (uint32_t i = 0; i < provider->groupCount && !found; ++i)
            {
                if (isNameEqual(provider->groups[i].name, name))
                {
                    mask |= uint64_t(1) << provider->groups[i].bit;
                    found = true;
                }
            }
        }

        if (!found)
        {
            char number[24] = {};
            SILK_CHECK_BOOL(
                name.size() < sizeof(number), EINVAL, error, "could not parse trace group '%.*s'", int(name.size()), name.data());
            memcpy(number, name.data(), name.size());

            char * end = nullptr;
            errno = 0;
            uint64_t value = strtoull(number, &end, 0);
            bool parsed = errno == 0 && end != number && !*end;
            SILK_CHECK_BOOL(
                parsed,
                EINVAL,
                error,
                "could not parse trace group '%.*s': not a registered group name, all, or a mask",
                int(name.size()),
                name.data());
            mask |= value;
        }
    }

    *groupMask = mask;
    return 0;
}

bool Tracer::switchEvents(std::string_view name, bool enabled, bool apply, uint64_t cycles) noexcept
{
    std::string_view providerName;
    std::string_view eventName = name;
    size_t dot = name.find('.');
    if (dot != std::string_view::npos)
    {
        providerName = name.substr(0, dot);
        eventName = name.substr(dot + 1);
    }

    bool found = false;
    for (TraceProvider * provider = state.providers.load(std::memory_order_relaxed); provider; provider = provider->next)
    {
        // The tracer's own ThreadAttach marks buffer owners and is always recorded.
        if (provider == &Trace::provider || (!providerName.empty() && !isNameEqual(provider->name, providerName)))
        {
            continue;
        }

        for (uint32_t i = 0; i < provider->eventCount; ++i)
        {
            if (name != "all" && !isNameEqual(provider->events[i].name, eventName))
            {
                continue;
            }

            found = true;
            if (!apply)
            {
                continue;
            }

            uint64_t bit = uint64_t(1) << (i % 64);
            uint64_t previous = enabled ? provider->disabledEvents[i / 64].fetch_and(~bit, std::memory_order_relaxed)
                                        : provider->disabledEvents[i / 64].fetch_or(bit, std::memory_order_relaxed);
            if (bool(previous & bit) == enabled)
            {
                recordChange(
                    cycles,
                    state.groupMask.load(std::memory_order_relaxed),
                    enabled ? TraceChangeKind::EVENT_ON : TraceChangeKind::EVENT_OFF,
                    provider->events[i].id);
            }
        }
    }
    return found;
}

int Tracer::setEvents(std::string_view names, bool enabled, Error * error) noexcept
{
    std::lock_guard lock(state.providerLock);

    // Check every name first, so a bad list changes nothing.
    for (std::string_view rest = names; !rest.empty();)
    {
        size_t comma = rest.find(',');
        std::string_view name = rest.substr(0, comma);
        rest = comma == std::string_view::npos ? std::string_view() : rest.substr(comma + 1);
        if (!name.empty())
        {
            SILK_CHECK_BOOL(
                switchEvents(name, enabled, false, 0), EINVAL, error, "could not find trace event '%.*s'", int(name.size()), name.data());
        }
    }

    uint64_t cycles = Tsc::getCycles();
    for (std::string_view rest = names; !rest.empty();)
    {
        size_t comma = rest.find(',');
        std::string_view name = rest.substr(0, comma);
        rest = comma == std::string_view::npos ? std::string_view() : rest.substr(comma + 1);
        if (!name.empty())
        {
            switchEvents(name, enabled, true, cycles);
        }
    }
    return 0;
}

int Tracer::registerProvider(TraceProvider * provider, Error * error) noexcept
{
    std::lock_guard lock(state.providerLock);

    TraceProvider * head = state.providers.load(std::memory_order_relaxed);
    for (TraceProvider * other = head; other; other = other->next)
    {
        if (other == provider)
        {
            return 0;
        }
    }

    uint16_t page = provider->idBase;
    SILK_CHECK_BOOL(
        page % PROVIDER_PAGE_SIZE == 0 && provider->eventCount < PROVIDER_PAGE_SIZE,
        EINVAL,
        error,
        "could not register trace provider %s: idBase %u is not a page start or %u events overflow the page",
        provider->name,
        page,
        provider->eventCount);
    SILK_CHECK_BOOL(
        (page != SCHEDULER_PAGE || !strcmp(provider->name, "Scheduler")) && (page != TRACER_PAGE || !strcmp(provider->name, "Trace")),
        EEXIST,
        error,
        "could not register trace provider %s: event id page %u belongs to silk",
        provider->name,
        page);

    bool silkProvider = page == SCHEDULER_PAGE || page == TRACER_PAGE;
    for (uint32_t i = 0; i < provider->groupCount; ++i)
    {
        uint8_t bit = provider->groups[i].bit;
        SILK_CHECK_BOOL(
            bit < 64 && (silkProvider || bit >= FIRST_APPLICATION_GROUP),
            EINVAL,
            error,
            "could not register trace provider %s: group bit %u is out of range",
            provider->name,
            bit);

        for (uint32_t j = 0; j < i; ++j)
        {
            SILK_CHECK_BOOL(
                bit != provider->groups[j].bit && !isNameEqual(provider->groups[i].name, provider->groups[j].name),
                EINVAL,
                error,
                "could not register trace provider %s: group %s is declared twice",
                provider->name,
                provider->groups[i].name);
        }
    }

    for (TraceProvider * other = head; other; other = other->next)
    {
        SILK_CHECK_BOOL(
            other->idBase != page,
            EEXIST,
            error,
            "could not register trace provider %s: event id page %u is taken by %s",
            provider->name,
            page,
            other->name);

        for (uint32_t i = 0; i < provider->groupCount; ++i)
        {
            for (uint32_t j = 0; j < other->groupCount; ++j)
            {
                SILK_CHECK_BOOL(
                    provider->groups[i].bit != other->groups[j].bit && !isNameEqual(provider->groups[i].name, other->groups[j].name),
                    EEXIST,
                    error,
                    "could not register trace provider %s: group %s (bit %u) clashes with a group of %s",
                    provider->name,
                    provider->groups[i].name,
                    provider->groups[i].bit,
                    other->name);
            }
        }
    }

    provider->next = head;
    state.providers.store(provider, std::memory_order_release);
    return 0;
}

void Tracer::attachThread(TraceThreadKind kind, uint16_t index) noexcept
{
    // A thread that emitted events before its attach holds an external buffer; return it.
    detachThread();

    TraceBuffer * buffer = nullptr;
    {
        std::lock_guard lock(state.poolLock);
        if (!state.buffers)
        {
            return;
        }

        SILK_ASSERT(
            kind == TraceThreadKind::SCHEDULER || kind == TraceThreadKind::WORKER,
            "only scheduler and worker threads have reserved buffers");
        uint32_t limit = kind == TraceThreadKind::SCHEDULER ? state.schedulerBuffers : state.workerBuffers;
        SILK_ASSERT(index < limit, "no reserved trace buffer %u for this thread kind", index);

        buffer = &state.buffers[kind == TraceThreadKind::SCHEDULER ? index : state.schedulerBuffers + index];
        SILK_ASSERT(buffer->threadKind == TraceThreadKind::NONE, "reserved trace buffer %u is already bound", index);
    }

    bindBuffer(buffer, kind, kind == TraceThreadKind::SCHEDULER ? index : kInvalidProcessorNumber);
}

void Tracer::detachThread() noexcept
{
    TraceBuffer * buffer = std::exchange(threadState.buffer, nullptr);
    uint64_t generation = std::exchange(threadState.generation, 0);
    if (!buffer)
    {
        return;
    }

    // The generation is checked under the pool lock that destroy holds, so a buffer is never returned to a
    // freed pool.
    std::lock_guard lock(state.poolLock);
    if (generation != state.generation.load(std::memory_order_relaxed))
    {
        return;
    }

    buffer->threadId = 0;
    if (buffer->threadKind == TraceThreadKind::EXTERNAL)
    {
        buffer->nextFree = state.freeBuffers;
        state.freeBuffers = buffer;
    }
    buffer->threadKind = TraceThreadKind::NONE;
}

// Out of line, so the thread-local address is computed anew at each event and never kept across a suspension.
__attribute__((noinline)) TraceBuffer * Tracer::getThreadBuffer() noexcept
{
    if (threadState.generation != state.generation.load(std::memory_order_relaxed)) [[unlikely]]
    {
        return attachExternalThread();
    }
    return threadState.buffer;
}

TraceBuffer * Tracer::attachExternalThread() noexcept
{
    static thread_local TraceThreadSlot threadSlot;
    SILK_UNUSED(threadSlot);

    TraceBuffer * buffer = nullptr;
    uint64_t generation = 0;
    {
        std::lock_guard lock(state.poolLock);
        if (!state.buffers)
        {
            return nullptr;
        }

        generation = state.generation.load(std::memory_order_relaxed);
        buffer = state.freeBuffers;
        if (buffer)
        {
            state.freeBuffers = buffer->nextFree;
        }
    }

    if (!buffer)
    {
        threadState = TraceThreadState{nullptr, generation};
        state.missingBufferCount.fetch_add(1, std::memory_order_relaxed);
        return nullptr;
    }

    bindBuffer(buffer, TraceThreadKind::EXTERNAL, kInvalidProcessorNumber);
    return buffer;
}

void Tracer::bindBuffer(TraceBuffer * buffer, TraceThreadKind kind, uint16_t processorNumber) noexcept
{
    int32_t threadId = getThreadId();

    {
        std::lock_guard lock(state.poolLock);
        buffer->ownerStartIndex = buffer->writeIndex.load(std::memory_order_relaxed);
        buffer->threadId = threadId;
        buffer->processorNumber = processorNumber;
        buffer->threadKind = kind;
        threadState = TraceThreadState{buffer, state.generation.load(std::memory_order_relaxed)};
    }

    // Always recorded: the readout splits a reused buffer between its owners at this record.
    Trace::ThreadAttach::write(Tsc::getCycles(), threadId, processorNumber, static_cast<TraceThreadKindArg>(kind));
}

void Tracer::sampleClockAnchor(TraceClockAnchor * anchor) noexcept
{
    timespec monotonic;
    timespec realtime;
    ::clock_gettime(CLOCK_MONOTONIC, &monotonic);
    anchor->cycles = Tsc::getCycles();
    ::clock_gettime(CLOCK_REALTIME, &realtime);
    anchor->monotonicNs = monotonic.tv_sec * 1'000'000'000ull + monotonic.tv_nsec;
    anchor->realtimeNs = realtime.tv_sec * 1'000'000'000ull + realtime.tv_nsec;
}

int Tracer::dump(const char * path, Error * error) noexcept
{
    int fd = ::open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0)
    {
        int r = errno;
        SILK_RETURN_ERROR(r, error, "could not create the trace dump %s", path);
    }

    int r = dump(fd, error);
    if (::close(fd) && !r)
    {
        r = errno;
        SILK_RETURN_ERROR(r, error, "could not close the trace dump %s", path);
    }
    SILK_CHECK_ERROR(r, error, "could not write the trace dump %s", path);
    return 0;
}

int Tracer::dump(int fd, Error * error) noexcept
{
    SILK_CHECK_BOOL(state.buffers, EINVAL, error, "could not dump the trace: the tracer is not initialized");

    // Short locked snapshots; no lock is held while writing to fd.
    TraceFileHeader header;
    TraceMaskChange masks[TraceState::MASK_HISTORY_SIZE];
    uint32_t maskCount = 0;
    uint64_t captureStartCycles = 0;
    uint64_t snapshotCycles = 0;
    {
        std::lock_guard lock(state.providerLock);
        header.tscFrequency = state.tscFrequency;
        header.initializeAnchor = state.initializeAnchor;
    }

    header.bufferCount = state.bufferCount;
    sampleClockAnchor(&header.dumpAnchor);
    int (*anchor)(int, Error *) noexcept = &Tracer::dump;
    header.anchorAddress = reinterpret_cast<uintptr_t>(anchor);

    TraceDumpStream stream;
    stream.fd = fd;
    writeDumpBytes(&stream, &header, sizeof(TraceFileHeader));

    // Registered providers are never unlinked and each is complete before it is published.
    for (TraceProvider * provider = state.providers.load(std::memory_order_acquire); provider; provider = provider->next)
    {
        writeDumpSchema(&stream, provider);
    }

    // The history after the schemas, so it covers every event switch the schemas show.
    {
        std::lock_guard lock(state.providerLock);
        snapshotCycles = Tsc::getCycles();
        uint32_t first = state.maskChangeCount > TraceState::MASK_HISTORY_SIZE ? state.maskChangeCount - TraceState::MASK_HISTORY_SIZE : 0;
        for (uint32_t i = first; i < state.maskChangeCount; ++i)
        {
            masks[maskCount++] = state.maskHistory[i % TraceState::MASK_HISTORY_SIZE];
        }
        captureStartCycles = state.captureStartCycles;
    }

    for (uint32_t i = 0; i < maskCount; ++i)
    {
        if (masks[i].kind != TraceChangeKind::GROUPS)
        {
            writeDumpText(&stream, "switch");
            writeDumpNumber(&stream, masks[i].cycles);
            writeDumpNumber(&stream, masks[i].eventId);
            writeDumpNumber(&stream, uint32_t(masks[i].kind == TraceChangeKind::EVENT_ON));
        }
        else
        {
            writeDumpText(&stream, "mask");
            writeDumpNumber(&stream, masks[i].cycles);
            writeDumpNumber(&stream, masks[i].groupMask);
        }
        writeDumpText(&stream, "\n");
    }

    // Changes after this point are not in the history above; the readout treats the coverage after it as unknown.
    writeDumpText(&stream, "snapshot");
    writeDumpNumber(&stream, snapshotCycles);
    writeDumpText(&stream, "\n");
    if (captureStartCycles)
    {
        writeDumpText(&stream, "capture");
        writeDumpNumber(&stream, captureStartCycles);
        writeDumpText(&stream, "\n");
    }
    writeDumpText(&stream, "end\n");

    for (uint32_t i = 0; i < header.bufferCount; ++i)
    {
        TraceBuffer * buffer = &state.buffers[i];
        uint64_t capacity = buffer->slotMask + 1;

        // The owner and the end of its records together: a new owner binds under the same lock.
        TraceFileBuffer bufferHeader;
        uint64_t endIndex = 0;
        {
            std::lock_guard lock(state.poolLock);
            bufferHeader.ownerStartIndex = buffer->ownerStartIndex;
            bufferHeader.threadId = buffer->threadId;
            bufferHeader.processorNumber = buffer->processorNumber;
            bufferHeader.threadKind = uint8_t(buffer->threadKind);
            endIndex = buffer->writeIndex.load(std::memory_order_acquire);
        }

        bufferHeader.firstIndex = endIndex > capacity ? endIndex - capacity : 0;
        bufferHeader.slotCount = endIndex - bufferHeader.firstIndex;
        bufferHeader.capacity = capacity;
        writeDumpBuffer(&stream, buffer, bufferHeader);
    }

    flushDumpStream(&stream);
    SILK_CHECK_ERROR(stream.r, error, "could not write the trace dump");
    return 0;
}

} // namespace silk
