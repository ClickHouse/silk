#include <silk/util/trace.h>

#include <silk/util/error.h>
#include <silk/util/scope-guard.h>

#include <algorithm>
#include <bit>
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

#include <linux/membarrier.h>
#include <sys/mman.h>
#include <sys/syscall.h>

namespace silk
{

//
// The tracer's own events.
//

SILK_TRACE_ENUM(TraceThreadKindArg, NONE, SCHEDULER, WORKER, EXTERNAL)

// clang-format off
#define SILK_TRACE_TRACER_GROUPS(GROUP) \
    GROUP(TRACE, 31)

#define SILK_TRACE_TRACER_EVENTS(EVENT) \
    EVENT(ThreadAttach, TRACE, (int32_t, TraceProcessor, TraceThreadKindArg), ("threadId", "processor", "kind"))
// clang-format on

SILK_TRACE_DECLARE_PROVIDER(Trace, 0xF000, SILK_TRACE_TRACER_GROUPS, SILK_TRACE_TRACER_EVENTS)

/** Event id pages that only silk's own providers may use. */
static constexpr uint16_t SCHEDULER_PAGE = 0x0000;
static constexpr uint16_t TRACER_PAGE = 0xF000;

/** Provider and group names of silk's own providers; an application cannot take them, whenever it registers. */
static constexpr const char * SILK_PROVIDER_NAMES[] = {"Scheduler", "Trace"};
static constexpr const char * SILK_GROUP_NAMES[] = {"FIBER", "IO", "SYNC", "SCHED", "WIDTH", "TRACE"};

//
// Thread binding.
//

/** The calling thread's binding; valid while generation matches the tracer's. */
struct TraceThreadState
{
    /** Bound buffer; null when none was free. */
    detail::TraceBuffer * buffer = nullptr;
    /** Tracer generation the binding belongs to; zero = unbound. */
    uint64_t generation = 0;
    /** Set once the thread-exit cleanup returned the buffer; later events of the thread are dropped. */
    bool exited = false;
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
    // A thread-local destructor that runs after this one may still emit: it must not bind a buffer that
    // nothing would return.
    Tracer::detachThread();
    threadState.exited = true;
}

// Always recorded: the readout splits a reused buffer between its owners at this record.
static void writeThreadAttach(int32_t threadId, uint16_t processorNumber, detail::TraceThreadKind kind) noexcept
{
    Trace::ThreadAttach::write(Tsc::getCycles(), threadId, processorNumber, static_cast<TraceThreadKindArg>(kind));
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
    detail::TraceClockAnchor initializeAnchor;
    /** Clock sample taken at the dump. */
    detail::TraceClockAnchor dumpAnchor;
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
    /** detail::TraceThreadKind of the current owner. */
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

        // A write that takes nothing would repeat forever.
        if (!written)
        {
            stream->r = EIO;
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

/** The configuration a dump describes, copied in one providerLock section before anything is written. */
struct TraceDumpConfig
{
    /** Disabled events a dump lists; with more, it says that it could not list them. */
    static constexpr uint32_t MAX_DISABLED_EVENTS = 256;

    /** Head of the provider list; the dump writes the schemas of these providers only. */
    const TraceProvider * providers = nullptr;
    /** The retained history, oldest first. */
    detail::TraceMaskChange changes[detail::TraceState::MASK_HISTORY_SIZE];
    /** Entries in changes. */
    uint32_t changeCount = 0;
    /** Ids of the events switched off. */
    uint16_t disabledEvents[MAX_DISABLED_EVENTS] = {};
    /** Entries in disabledEvents. */
    uint32_t disabledCount = 0;
    /** More events were off than disabledEvents holds. */
    bool disabledOverflow = false;
    /** TSC cycles of the last capture start; zero when none. */
    uint64_t captureStartCycles = 0;
    /** TSC cycles of the copy. */
    uint64_t snapshotCycles = 0;
    /** True when older changes than changes holds were dropped. */
    bool changesLost = false;
    /** Threads that found no free external buffer up to the copy. */
    uint64_t missingBufferCount = 0;
};

static bool isDumpDisabled(const TraceDumpConfig & config, uint16_t eventId) noexcept
{
    for (uint32_t i = 0; i < config.disabledCount; ++i)
    {
        if (config.disabledEvents[i] == eventId)
        {
            return true;
        }
    }
    return false;
}

static void writeDumpSchema(TraceDumpStream * stream, const TraceProvider * provider, const TraceDumpConfig & config) noexcept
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
        const detail::TraceEventInfo & event = provider->events[i];
        writeDumpText(stream, "event");
        writeDumpNumber(stream, event.id);
        writeDumpText(stream, " ");
        writeDumpText(stream, event.name);
        writeDumpNumber(stream, event.group);
        writeDumpNumber(stream, event.slotCount);
        writeDumpNumber(stream, event.argCount);
        writeDumpText(stream, "\n");

        for (uint32_t argIndex = 0; argIndex < event.argCount; ++argIndex)
        {
            const detail::TraceArgInfo & arg = event.args[argIndex];
            writeDumpText(stream, "arg ");
            writeDumpText(stream, arg.name);
            writeDumpNumber(stream, uint32_t(arg.type));
            writeDumpNumber(stream, arg.lane);
            writeDumpNumber(stream, arg.shift);
            writeDumpNumber(stream, arg.bits);

            for (uint32_t enumIndex = 0; enumIndex < arg.enumCount; ++enumIndex)
            {
                writeDumpText(stream, enumIndex ? "," : " ");
                writeDumpText(stream, arg.enumNames[enumIndex]);
            }
            writeDumpText(stream, "\n");
        }

        if (isDumpDisabled(config, event.id))
        {
            writeDumpText(stream, "disabled");
            writeDumpNumber(stream, event.id);
            writeDumpText(stream, "\n");
        }
    }
}

static void writeDumpBuffer(TraceDumpStream * stream, const detail::TraceBuffer * buffer, const TraceFileBuffer & header) noexcept
{
    writeDumpBytes(stream, &header, sizeof(TraceFileBuffer));

    // The owner may overwrite slots during the copy: read each word atomically, and cut the overwritten slots
    // with validFromIndex below.
    uint64_t endIndex = header.firstIndex + header.slotCount;
    for (uint64_t index = header.firstIndex; index < endIndex; ++index)
    {
        uint64_t * slot = &buffer->words[(index & buffer->slotMask) * detail::TraceBuffer::SLOT_WORDS];
        uint64_t words[detail::TraceBuffer::SLOT_WORDS];

        for (uint32_t i = 0; i < detail::TraceBuffer::SLOT_WORDS; ++i)
        {
            words[i] = std::atomic_ref<uint64_t>(slot[i]).load(std::memory_order_relaxed);
        }
        writeDumpBytes(stream, words, sizeof(words));
    }

    // Pairs with the release fence in detail::TraceBuffer::write: a copied word of a record written during the copy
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

static void unmapBuffers(detail::TraceBuffer * buffers, uint32_t count, TraceMemoryCallback * accountUnmapped) noexcept
{
    for (uint32_t i = 0; i < count; ++i)
    {
        uint64_t bytes = (buffers[i].slotMask + 1) * detail::TraceBuffer::SLOT_WORDS * sizeof(uint64_t);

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
    detail::TraceBuffer * buffers = new (std::nothrow) detail::TraceBuffer[count];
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
        uint64_t bytes = slots * detail::TraceBuffer::SLOT_WORDS * sizeof(uint64_t);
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
        buffers[i].words = new (memory) uint64_t[slots * detail::TraceBuffer::SLOT_WORDS];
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

        // Every event starts on in each tracer lifetime.
        for (TraceProvider * provider = state.providers.load(std::memory_order_relaxed); provider; provider = provider->next)
        {
            for (uint32_t word = 0; word <= provider->eventCount / 64; ++word)
            {
                provider->disabledEvents[word].store(0, std::memory_order_relaxed);
            }
        }
    }

    int r = registerSilkProvider(&Trace::provider, error);
    SILK_ASSERT(!r, "could not register the tracer's own events: r=%d", r);

    changeGroups(options.groups, UINT64_MAX, false);
    return 0;
}

void Tracer::destroy() noexcept
{
    state.groupMask.store(0, std::memory_order_relaxed);

    // Retire the pool under the lock: a thread returning its buffer either finished before, or sees the new
    // generation. The callbacks and the unmapping run after the lock is released.
    detail::TraceBuffer * buffers = nullptr;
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
    uint32_t index = 0;
    {
        std::lock_guard lock(state.providerLock);
        uint64_t groupMask = (state.groupMask.load(std::memory_order_relaxed) & ~clearMask) | setMask;
        uint64_t cycles = Tsc::getCycles();

        if (startsCapture)
        {
            state.captureStartCycles = cycles;
        }

        index = state.maskChangeCount;
        recordChange(cycles, groupMask, detail::TraceChangeKind::GROUPS, 0);
        state.groupMask.store(groupMask, std::memory_order_relaxed);
    }

    publishChanges(index, index + 1);
}

// Run a full memory barrier on every thread of the process, so each later load of the group mask or the event
// switches sees the stores before it; false when the kernel offers no way to.
static bool fenceAllThreads() noexcept
{
    static std::atomic<bool> registered{};
    if (!registered.load(std::memory_order_acquire))
    {
        long r = ::syscall(SYS_membarrier, MEMBARRIER_CMD_REGISTER_PRIVATE_EXPEDITED, 0, 0);
        registered.store(r == 0, std::memory_order_release);
    }

    if (registered.load(std::memory_order_acquire))
    {
        long r = ::syscall(SYS_membarrier, MEMBARRIER_CMD_PRIVATE_EXPEDITED, 0, 0);
        if (!r)
        {
            return true;
        }
    }

    long r = ::syscall(SYS_membarrier, MEMBARRIER_CMD_GLOBAL, 0, 0);
    return r == 0;
}

void Tracer::publishChanges(uint32_t first, uint32_t end) noexcept
{
    if (first == end || !fenceAllThreads())
    {
        return;
    }

    uint64_t publishedCycles = Tsc::getCycles();
    std::lock_guard lock(state.providerLock);

    // An entry that newer changes pushed out of the history is gone; a destroy in between reset the count.
    for (uint32_t index = first; index < end && index < state.maskChangeCount; ++index)
    {
        if (state.maskChangeCount - index <= detail::TraceState::MASK_HISTORY_SIZE)
        {
            state.maskHistory[index % detail::TraceState::MASK_HISTORY_SIZE].publishedCycles = publishedCycles;
        }
    }
}

void Tracer::recordChange(uint64_t cycles, uint64_t groupMask, detail::TraceChangeKind kind, uint16_t eventId) noexcept
{
    detail::TraceMaskChange & change = state.maskHistory[state.maskChangeCount % detail::TraceState::MASK_HISTORY_SIZE];
    change.cycles = cycles;
    change.groupMask = groupMask;
    change.publishedCycles = 0;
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

        if (isNameEqual("all", name))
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

            // strtoull also takes a sign and leading spaces; a mask starts with a digit.
            char * end;
            errno = 0;
            uint64_t value = strtoull(number, &end, 0);
            bool parsed = number[0] >= '0' && number[0] <= '9' && errno == 0 && !*end;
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

int Tracer::setEvents(std::string_view names, bool enabled, Error * error) noexcept
{
    uint32_t first = 0;
    uint32_t end = 0;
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
                    switchEvents(name, enabled, false, 0),
                    EINVAL,
                    error,
                    "could not find trace event '%.*s'",
                    int(name.size()),
                    name.data());
            }
        }

        uint64_t cycles = Tsc::getCycles();
        first = state.maskChangeCount;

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
        end = state.maskChangeCount;
    }

    publishChanges(first, end);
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
        if (providerName.empty() || eventName.empty())
        {
            return false;
        }
    }

    // "all" matches even when no provider has events yet.
    bool all = isNameEqual("all", eventName);
    bool found = all && providerName.empty();
    uint64_t groupMask = state.groupMask.load(std::memory_order_relaxed);

    for (TraceProvider * provider = state.providers.load(std::memory_order_relaxed); provider; provider = provider->next)
    {
        // The tracer's own ThreadAttach marks buffer owners and is always recorded.
        if (provider == &Trace::provider || (!providerName.empty() && !isNameEqual(provider->name, providerName)))
        {
            continue;
        }

        for (uint32_t i = 0; i < provider->eventCount; ++i)
        {
            if (!all && !isNameEqual(provider->events[i].name, eventName))
            {
                continue;
            }

            found = true;

            if (!apply)
            {
                continue;
            }

            uint64_t bit = uint64_t(1) << (i % 64);
            uint64_t previous;

            if (enabled)
            {
                previous = provider->disabledEvents[i / 64].fetch_and(~bit, std::memory_order_relaxed);
            }
            else
            {
                previous = provider->disabledEvents[i / 64].fetch_or(bit, std::memory_order_relaxed);
            }

            if (bool(previous & bit) == enabled)
            {
                recordChange(
                    cycles,
                    groupMask,
                    enabled ? detail::TraceChangeKind::EVENT_ON : detail::TraceChangeKind::EVENT_OFF,
                    provider->events[i].id);
            }
        }
    }
    return found;
}

// True for a name the dump schema and the readout can carry: letters, digits and underscores.
static bool isIdentifier(const char * name) noexcept
{
    if (!name || !*name)
    {
        return false;
    }

    for (const char * character = name; *character; ++character)
    {
        bool allowed = (*character >= 'a' && *character <= 'z') || (*character >= 'A' && *character <= 'Z')
            || (*character >= '0' && *character <= '9') || *character == '_';

        if (!allowed)
        {
            return false;
        }
    }
    return true;
}

// True for an enumerator name: printable, with no space or comma, the separators of the dump schema.
static bool isEnumeratorName(const char * name) noexcept
{
    if (!name || !*name)
    {
        return false;
    }

    for (const char * character = name; *character; ++character)
    {
        if (*character <= ' ' || *character > '~' || *character == ',')
        {
            return false;
        }
    }
    return true;
}

// Check the names of a provider, its groups, events, arguments and enumerators; EINVAL names the first bad one.
static int checkProviderNames(const TraceProvider * provider, Error * error) noexcept
{
    SILK_CHECK_BOOL(isIdentifier(provider->name), EINVAL, error, "the provider name must be letters, digits and underscores");

    for (uint32_t i = 0; i < provider->groupCount; ++i)
    {
        const char * name = provider->groups[i].name;
        SILK_CHECK_BOOL(isIdentifier(name) && !isNameEqual("all", name), EINVAL, error, "bad group name '%s'", name ? name : "");
    }

    for (uint32_t i = 0; i < provider->eventCount; ++i)
    {
        const detail::TraceEventInfo & event = provider->events[i];
        SILK_CHECK_BOOL(isIdentifier(event.name), EINVAL, error, "bad event name '%s'", event.name ? event.name : "");

        for (uint32_t argIndex = 0; argIndex < event.argCount; ++argIndex)
        {
            const detail::TraceArgInfo & arg = event.args[argIndex];
            SILK_CHECK_BOOL(
                isIdentifier(arg.name), EINVAL, error, "event %s has a bad argument name '%s'", event.name, arg.name ? arg.name : "");

            for (uint32_t enumIndex = 0; enumIndex < arg.enumCount; ++enumIndex)
            {
                const char * enumerator = arg.enumNames[enumIndex];
                SILK_CHECK_BOOL(
                    isEnumeratorName(enumerator),
                    EINVAL,
                    error,
                    "argument %s of event %s has a bad enumerator name '%s'",
                    arg.name,
                    event.name,
                    enumerator ? enumerator : "");
            }
        }
    }
    return 0;
}

int Tracer::registerProvider(TraceProvider * provider, Error * error) noexcept
{
    return addProvider(provider, false, error);
}

int Tracer::registerSilkProvider(TraceProvider * provider, Error * error) noexcept
{
    return addProvider(provider, true, error);
}

int Tracer::addProvider(TraceProvider * provider, bool silkProvider, Error * error) noexcept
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
        silkProvider || (page != SCHEDULER_PAGE && page != TRACER_PAGE),
        EINVAL,
        error,
        "could not register trace provider %s: event id page %u belongs to silk",
        provider->name,
        page);

    int r = checkProviderNames(provider, error);
    SILK_CHECK_ERROR(r, error, "could not register trace provider %s", provider->name);

    // Silk's names are reserved before its providers register, so registration order does not matter.
    for (const char * name : SILK_PROVIDER_NAMES)
    {
        SILK_CHECK_BOOL(
            silkProvider || !isNameEqual(name, provider->name),
            EINVAL,
            error,
            "could not register trace provider %s: the name belongs to silk",
            provider->name);
    }

    for (uint32_t i = 0; i < provider->groupCount; ++i)
    {
        bool reserved = false;
        for (const char * name : SILK_GROUP_NAMES)
        {
            reserved = reserved || isNameEqual(name, provider->groups[i].name);
        }

        SILK_ASSERT(!silkProvider || reserved, "silk trace group %s is missing from the reserved names", provider->groups[i].name);
        SILK_CHECK_BOOL(
            silkProvider || !reserved,
            EINVAL,
            error,
            "could not register trace provider %s: group name %s belongs to silk",
            provider->name,
            provider->groups[i].name);
    }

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

        for (uint32_t earlier = 0; earlier < i; ++earlier)
        {
            SILK_CHECK_BOOL(
                bit != provider->groups[earlier].bit && !isNameEqual(provider->groups[i].name, provider->groups[earlier].name),
                EINVAL,
                error,
                "could not register trace provider %s: group %s is declared twice",
                provider->name,
                provider->groups[i].name);
        }
    }

    for (uint32_t i = 0; i < provider->eventCount; ++i)
    {
        bool declared = false;
        for (uint32_t group = 0; group < provider->groupCount && !declared; ++group)
        {
            declared = provider->events[i].group == provider->groups[group].bit;
        }

        SILK_CHECK_BOOL(
            declared,
            EINVAL,
            error,
            "could not register trace provider %s: event %s uses a group bit %u the provider does not declare",
            provider->name,
            provider->events[i].name,
            provider->events[i].group);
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
        SILK_CHECK_BOOL(
            !isNameEqual(other->name, provider->name),
            EEXIST,
            error,
            "could not register trace provider %s: the name is taken",
            provider->name);

        for (uint32_t i = 0; i < provider->groupCount; ++i)
        {
            for (uint32_t otherGroup = 0; otherGroup < other->groupCount; ++otherGroup)
            {
                SILK_CHECK_BOOL(
                    provider->groups[i].bit != other->groups[otherGroup].bit
                        && !isNameEqual(provider->groups[i].name, other->groups[otherGroup].name),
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

void Tracer::attachThread(detail::TraceThreadKind kind, uint16_t index) noexcept
{
    // A thread that emitted events before its attach holds an external buffer; return it.
    detachThread();

    int32_t threadId = getThreadId();
    uint16_t processorNumber = kind == detail::TraceThreadKind::SCHEDULER ? index : kInvalidProcessorNumber;
    {
        // Checked and bound in one section, so destroy cannot retire the pool in between.
        std::lock_guard lock(state.poolLock);

        if (!state.buffers)
        {
            return;
        }

        SILK_ASSERT(
            kind == detail::TraceThreadKind::SCHEDULER || kind == detail::TraceThreadKind::WORKER,
            "only scheduler and worker threads have reserved buffers");

        // A tracer the application initialized may reserve fewer buffers; the thread then takes an external one.
        uint32_t limit = kind == detail::TraceThreadKind::SCHEDULER ? state.schedulerBuffers : state.workerBuffers;
        if (index >= limit)
        {
            return;
        }

        detail::TraceBuffer * buffer = &state.buffers[kind == detail::TraceThreadKind::SCHEDULER ? index : state.schedulerBuffers + index];
        SILK_ASSERT(!buffer->bound, "reserved trace buffer %u is already bound", index);
        bindBuffer(buffer, kind, processorNumber, threadId);
    }

    writeThreadAttach(threadId, processorNumber, kind);
}

void Tracer::detachThread() noexcept
{
    detail::TraceBuffer * buffer = std::exchange(threadState.buffer, nullptr);
    uint64_t generation = std::exchange(threadState.generation, 0);

    if (!buffer)
    {
        return;
    }

    // The generation is checked under the pool lock that destroy holds, so a buffer is never returned to a
    // freed pool.
    std::lock_guard lock(state.poolLock);
    uint64_t currentGeneration = state.generation.load(std::memory_order_relaxed);

    if (generation != currentGeneration)
    {
        return;
    }

    // The owner fields stay until the next bind, so the records of an owner that exited keep their owner.
    buffer->bound = false;

    if (buffer->threadKind == detail::TraceThreadKind::EXTERNAL)
    {
        buffer->nextFree = state.freeBuffers;
        state.freeBuffers = buffer;
    }
}

// Out of line, so the thread-local address is computed anew at each event and never kept across a suspension.
__attribute__((noinline)) detail::TraceBuffer * Tracer::getThreadBuffer() noexcept
{
    uint64_t generation = state.generation.load(std::memory_order_relaxed);
    if (threadState.generation != generation) [[unlikely]]
    {
        return attachExternalThread();
    }
    return threadState.buffer;
}

detail::TraceBuffer * Tracer::attachExternalThread() noexcept
{
    // Checked before threadSlot is touched: after the exit cleanup it is already destroyed.
    if (threadState.exited)
    {
        return nullptr;
    }

    static thread_local TraceThreadSlot threadSlot;
    SILK_UNUSED(threadSlot);

    int32_t threadId = getThreadId();
    detail::TraceBuffer * buffer = nullptr;
    {
        std::lock_guard lock(state.poolLock);

        if (!state.buffers)
        {
            return nullptr;
        }

        buffer = state.freeBuffers;
        if (!buffer)
        {
            uint64_t generation = state.generation.load(std::memory_order_relaxed);
            threadState = TraceThreadState{nullptr, generation};
        }
        else
        {
            state.freeBuffers = buffer->nextFree;
            bindBuffer(buffer, detail::TraceThreadKind::EXTERNAL, kInvalidProcessorNumber, threadId);
        }
    }

    if (!buffer)
    {
        state.missingBufferCount.fetch_add(1, std::memory_order_relaxed);
        return nullptr;
    }

    writeThreadAttach(threadId, kInvalidProcessorNumber, detail::TraceThreadKind::EXTERNAL);
    return buffer;
}

void Tracer::bindBuffer(detail::TraceBuffer * buffer, detail::TraceThreadKind kind, uint16_t processorNumber, int32_t threadId) noexcept
{
    buffer->ownerStartIndex = buffer->writeIndex.load(std::memory_order_relaxed);
    buffer->threadId = threadId;
    buffer->processorNumber = processorNumber;
    buffer->threadKind = kind;
    buffer->bound = true;
    uint64_t generation = state.generation.load(std::memory_order_relaxed);
    threadState = TraceThreadState{buffer, generation};
}

void Tracer::sampleClockAnchor(detail::TraceClockAnchor * anchor) noexcept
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
    // Before the open, so a failed dump leaves an existing file as it was.
    SILK_CHECK_BOOL(state.buffers, EINVAL, error, "could not dump the trace to %s: the tracer is not initialized", path);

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

// Kept even where nothing calls it: gdb and the readout use its address as the anchor of a dump.
__attribute__((used)) int Tracer::dump(int fd, Error * error) noexcept
{
    SILK_CHECK_BOOL(state.buffers, EINVAL, error, "could not dump the trace: the tracer is not initialized");

    // Short locked copies; no lock is held while writing to fd. Providers, switches and history are copied
    // together, so every switch in the history names a provider in the file: setting a switch and registering a
    // provider take the same lock.
    TraceFileHeader header;
    TraceDumpConfig config;
    {
        std::lock_guard lock(state.providerLock);
        config.snapshotCycles = Tsc::getCycles();
        header.tscFrequency = state.tscFrequency;
        header.initializeAnchor = state.initializeAnchor;
        config.providers = state.providers.load(std::memory_order_relaxed);
        uint32_t first = state.maskChangeCount > detail::TraceState::MASK_HISTORY_SIZE
            ? state.maskChangeCount - detail::TraceState::MASK_HISTORY_SIZE
            : 0;

        config.changesLost = first > 0;
        config.missingBufferCount = state.missingBufferCount.load(std::memory_order_relaxed);

        for (uint32_t i = first; i < state.maskChangeCount; ++i)
        {
            config.changes[config.changeCount++] = state.maskHistory[i % detail::TraceState::MASK_HISTORY_SIZE];
        }
        for (const TraceProvider * provider = config.providers; provider; provider = provider->next)
        {
            for (uint32_t i = 0; i < provider->eventCount; ++i)
            {
                uint64_t disabledWord = provider->disabledEvents[i / 64].load(std::memory_order_relaxed);
                if (!((disabledWord >> (i % 64)) & 1))
                {
                    continue;
                }
                if (config.disabledCount == TraceDumpConfig::MAX_DISABLED_EVENTS)
                {
                    config.disabledOverflow = true;
                    break;
                }
                config.disabledEvents[config.disabledCount++] = provider->events[i].id;
            }
        }
        config.captureStartCycles = state.captureStartCycles;
    }

    header.bufferCount = state.bufferCount;
    sampleClockAnchor(&header.dumpAnchor);
    int (*anchor)(int, Error *) noexcept = &Tracer::dump;
    header.anchorAddress = reinterpret_cast<uintptr_t>(anchor);

    TraceDumpStream stream;
    stream.fd = fd;
    writeDumpBytes(&stream, &header, sizeof(TraceFileHeader));

    // Registered providers are never unlinked and each is complete before it is published.
    for (const TraceProvider * provider = config.providers; provider; provider = provider->next)
    {
        writeDumpSchema(&stream, provider, config);
    }
    if (config.disabledOverflow)
    {
        writeDumpText(&stream, "disabled-overflow\n");
    }

    // A history that lost its oldest entries starts with the group mask of the oldest one it kept.
    if (config.changeCount && config.changes[0].kind != detail::TraceChangeKind::GROUPS)
    {
        // A baseline, not a change: it is published at its own time.
        writeDumpText(&stream, "mask");
        writeDumpNumber(&stream, config.changes[0].cycles);
        writeDumpNumber(&stream, config.changes[0].groupMask);
        writeDumpNumber(&stream, config.changes[0].cycles);
        writeDumpText(&stream, "\n");
    }
    for (uint32_t i = 0; i < config.changeCount; ++i)
    {
        const detail::TraceMaskChange & change = config.changes[i];
        if (change.kind != detail::TraceChangeKind::GROUPS)
        {
            writeDumpText(&stream, "switch");
            writeDumpNumber(&stream, change.cycles);
            writeDumpNumber(&stream, change.eventId);
            writeDumpNumber(&stream, uint32_t(change.kind == detail::TraceChangeKind::EVENT_ON));
            writeDumpNumber(&stream, change.publishedCycles);
        }
        else
        {
            writeDumpText(&stream, "mask");
            writeDumpNumber(&stream, change.cycles);
            writeDumpNumber(&stream, change.groupMask);
            writeDumpNumber(&stream, change.publishedCycles);
        }
        writeDumpText(&stream, "\n");
    }

    // Changes older than the history and threads that found no free buffer leave gaps the readout must know of.
    if (config.changesLost)
    {
        writeDumpText(&stream, "history-truncated\n");
    }
    if (config.missingBufferCount)
    {
        writeDumpText(&stream, "missing-buffers");
        writeDumpNumber(&stream, config.missingBufferCount);
        writeDumpText(&stream, "\n");
    }

    // The configuration is known up to here; the readout treats the coverage after it as unknown.
    writeDumpText(&stream, "snapshot");
    writeDumpNumber(&stream, config.snapshotCycles);
    writeDumpText(&stream, "\n");

    if (config.captureStartCycles)
    {
        writeDumpText(&stream, "capture");
        writeDumpNumber(&stream, config.captureStartCycles);
        writeDumpText(&stream, "\n");
    }
    writeDumpText(&stream, "end\n");

    for (uint32_t i = 0; i < header.bufferCount; ++i)
    {
        detail::TraceBuffer * buffer = &state.buffers[i];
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
