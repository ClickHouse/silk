#include <silk/util/trace.h>

#include <silk/util/error.h>
#include <silk/util/scope-guard.h>

#include <algorithm>
#include <cerrno>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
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
    x(ThreadAttach, TRACE, (int32_t, uint16_t, TraceThreadKindArg), ("threadId", "processor", "kind"))
// clang-format on

SILK_TRACE_DECLARE_PROVIDER(Trace, 0xF000, SILK_TRACE_TRACER_GROUPS, SILK_TRACE_TRACER_EVENTS)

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
    /** Run-time address of Tracer::dump; the readout subtracts its link-time address to symbolize pointers. */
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

static void writeDumpLine(TraceDumpStream * stream, const char * format, ...) noexcept __attribute__((format(printf, 2, 3)));

static void writeDumpLine(TraceDumpStream * stream, const char * format, ...) noexcept
{
    char line[512];
    va_list args;
    va_start(args, format);
    int length = vsnprintf(line, sizeof(line), format, args);
    va_end(args);
    writeDumpBytes(stream, line, std::min<uint64_t>(length, sizeof(line) - 1));
}

static void writeDumpSchema(TraceDumpStream * stream, const TraceProvider * provider) noexcept
{
    writeDumpLine(stream, "provider %s %u %u\n", provider->name, provider->idBase, provider->eventCount);
    for (uint32_t i = 0; i < provider->groupCount; ++i)
    {
        writeDumpLine(stream, "group %u %s\n", provider->groups[i].bit, provider->groups[i].name);
    }

    for (uint32_t i = 0; i < provider->eventCount; ++i)
    {
        const TraceEventInfo & event = provider->events[i];
        writeDumpLine(stream, "event %u %s %u %u %u\n", event.id, event.name, event.group, event.slotCount, event.argCount);
        for (uint32_t j = 0; j < event.argCount; ++j)
        {
            const TraceArgInfo & arg = event.args[j];
            writeDumpLine(stream, "arg %s %u %u %u %u", arg.name, uint32_t(arg.type), arg.lane, arg.shift, arg.bits);
            for (uint32_t k = 0; k < arg.enumCount; ++k)
            {
                writeDumpLine(stream, "%c%s", k ? ',' : ' ', arg.enumNames[k]);
            }
            writeDumpLine(stream, "\n");
        }
    }
}

static void writeDumpBuffer(TraceDumpStream * stream, const TraceBuffer * buffer, const TraceFileBuffer & header) noexcept
{
    writeDumpBytes(stream, &header, sizeof(TraceFileBuffer));

    // The owner may overwrite slots during the copy: read each word atomically, the torn slots are
    // cut off by validFromIndex below.
    uint64_t capacity = buffer->slotMask + 1;
    uint64_t endIndex = header.firstIndex + header.slotCount;
    for (uint64_t index = header.firstIndex; index < endIndex; ++index)
    {
        const std::atomic<uint64_t> * slot = &buffer->words[(index & buffer->slotMask) * TraceBuffer::SLOT_WORDS];
        uint64_t words[TraceBuffer::SLOT_WORDS];
        for (uint32_t i = 0; i < TraceBuffer::SLOT_WORDS; ++i)
        {
            words[i] = slot[i].load(std::memory_order_relaxed);
        }
        writeDumpBytes(stream, words, sizeof(words));
    }

    // Slots below validFromIndex may have been overwritten while they were copied; one record in flight
    // past writeIndex reaches back at most two slots.
    uint64_t afterIndex = buffer->writeIndex.load(std::memory_order_acquire);
    uint64_t validFromIndex = afterIndex + 2 > capacity ? afterIndex + 2 - capacity : 0;
    validFromIndex = std::max(validFromIndex, header.firstIndex);
    writeDumpBytes(stream, &validFromIndex, sizeof(uint64_t));
}

//
// Tracer.
//

int Tracer::initialize(const Options & options, Error * error) noexcept
{
    SILK_ASSERT(!state.buffers, "the tracer is already initialized");

    uint64_t slots = std::bit_ceil(std::max<uint64_t>(options.bufferSlots, 16));
    uint32_t count = options.schedulerBuffers + options.workerBuffers + options.externalBuffers;

    TraceBuffer * buffers = new (std::nothrow) TraceBuffer[count];
    SILK_CHECK_BOOL(buffers, ENOMEM, error, "could not allocate %u trace buffers", count);

    // Anonymous zero pages: a ring costs memory only as its owner writes it, on the owner's NUMA node.
    uint64_t bytes = slots * TraceBuffer::SLOT_WORDS * sizeof(uint64_t);
    for (uint32_t i = 0; i < count; ++i)
    {
        void * words = ::mmap(nullptr, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE, -1, 0);
        if (words == MAP_FAILED)
        {
            int r = errno;
            for (uint32_t j = 0; j < i; ++j)
            {
                ::munmap(buffers[j].words, bytes);
            }
            delete[] buffers;
            SILK_RETURN_ERROR(r, error, "could not map trace buffer %u of %lu bytes", i, static_cast<unsigned long>(bytes));
        }

        buffers[i].words = static_cast<std::atomic<uint64_t> *>(words);
        buffers[i].slotMask = slots - 1;
    }

    for (uint32_t i = options.schedulerBuffers + options.workerBuffers; i < count; ++i)
    {
        buffers[i].nextFree = state.freeBuffers;
        state.freeBuffers = &buffers[i];
    }

    state.buffers = buffers;
    state.bufferCount = count;
    state.schedulerBuffers = options.schedulerBuffers;
    state.workerBuffers = options.workerBuffers;
    state.bufferSlots = slots;
    state.missingBufferCount.store(0, std::memory_order_relaxed);
    sampleClockAnchor(&state.initializeAnchor);
    state.tscFrequency = Tsc::getFrequency();

    int r = registerProvider(&Trace::provider, error);
    SILK_ASSERT(!r, "could not register the tracer's own events: r=%d", r);

    state.generation.fetch_add(1, std::memory_order_relaxed);
    state.groupMask.store(options.groups, std::memory_order_relaxed);
    return 0;
}

void Tracer::destroy() noexcept
{
    if (!state.buffers)
    {
        return;
    }

    state.groupMask.store(0, std::memory_order_relaxed);
    state.generation.fetch_add(1, std::memory_order_relaxed);

    uint64_t bytes = state.bufferSlots * TraceBuffer::SLOT_WORDS * sizeof(uint64_t);
    for (uint32_t i = 0; i < state.bufferCount; ++i)
    {
        ::munmap(state.buffers[i].words, bytes);
    }

    delete[] std::exchange(state.buffers, nullptr);
    state.bufferCount = 0;
    state.freeBuffers = nullptr;
}

void Tracer::setGroups(uint64_t groupMask) noexcept
{
    state.groupMask.store(groupMask, std::memory_order_relaxed);
}

void Tracer::enableGroups(uint64_t groupMask) noexcept
{
    state.groupMask.fetch_or(groupMask, std::memory_order_relaxed);
}

void Tracer::disableGroups(uint64_t groupMask) noexcept
{
    state.groupMask.fetch_and(~groupMask, std::memory_order_relaxed);
}

int Tracer::parseGroups(std::string_view names, uint64_t * groupMask, Error * error) noexcept
{
    state.lock.lock();
    SILK_SCOPE_EXIT
    {
        state.lock.unlock();
    };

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
        for (TraceProvider * provider = state.providers; provider && !found; provider = provider->next)
        {
            for (uint32_t i = 0; i < provider->groupCount; ++i)
            {
                const char * groupName = provider->groups[i].name;
                if (strlen(groupName) == name.size() && !strncasecmp(groupName, name.data(), name.size()))
                {
                    mask |= uint64_t(1) << provider->groups[i].bit;
                    found = true;
                    break;
                }
            }
        }

        if (!found)
        {
            char * end = nullptr;
            char number[24] = {};
            memcpy(number, name.data(), std::min(name.size(), sizeof(number) - 1));
            uint64_t value = strtoull(number, &end, 0);
            SILK_CHECK_BOOL(
                name.size() < sizeof(number) && end && !*end && end != number,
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

int Tracer::registerProvider(TraceProvider * provider, Error * error) noexcept
{
    state.lock.lock();
    SILK_SCOPE_EXIT
    {
        state.lock.unlock();
    };

    for (TraceProvider * other = state.providers; other; other = other->next)
    {
        if (other == provider)
        {
            return 0;
        }
    }

    for (TraceProvider * other = state.providers; other; other = other->next)
    {
        SILK_CHECK_BOOL(
            other->idBase / PROVIDER_PAGE_SIZE != provider->idBase / PROVIDER_PAGE_SIZE,
            EEXIST,
            error,
            "could not register trace provider %s: event id page %u is taken by %s",
            provider->name,
            provider->idBase,
            other->name);

        for (uint32_t i = 0; i < provider->groupCount; ++i)
        {
            for (uint32_t j = 0; j < other->groupCount; ++j)
            {
                SILK_CHECK_BOOL(
                    provider->groups[i].bit != other->groups[j].bit,
                    EEXIST,
                    error,
                    "could not register trace provider %s: group bit %u is taken by %s",
                    provider->name,
                    provider->groups[i].bit,
                    other->name);
            }
        }
    }

    provider->next = state.providers;
    state.providers = provider;
    return 0;
}

void Tracer::attachThread(TraceThreadKind kind, uint16_t index) noexcept
{
    if (!state.buffers)
    {
        return;
    }

    uint32_t bufferIndex = kind == TraceThreadKind::SCHEDULER ? index : state.schedulerBuffers + index;
    SILK_ASSERT(bufferIndex < state.schedulerBuffers + state.workerBuffers, "no reserved trace buffer for this thread");

    // A thread that emitted events before its attach holds an external buffer; return it.
    detachThread();

    TraceBuffer * buffer = &state.buffers[bufferIndex];
    bindBuffer(buffer, kind, kind == TraceThreadKind::SCHEDULER ? index : kInvalidProcessorNumber);
}

void Tracer::detachThread() noexcept
{
    TraceBuffer * buffer = threadState.buffer;
    bool current = threadState.generation == state.generation.load(std::memory_order_relaxed);
    threadState = TraceThreadState{};

    if (!buffer || !current)
    {
        return;
    }

    state.lock.lock();
    buffer->threadId = 0;
    if (buffer->threadKind == TraceThreadKind::EXTERNAL)
    {
        buffer->nextFree = state.freeBuffers;
        state.freeBuffers = buffer;
    }
    buffer->threadKind = TraceThreadKind::NONE;
    state.lock.unlock();
}

Tracer::ThreadSlot::~ThreadSlot() noexcept
{
    Tracer::detachThread();
}

TraceBuffer * Tracer::attachExternalThread() noexcept
{
    static thread_local ThreadSlot threadSlot;
    SILK_UNUSED(threadSlot);

    if (!state.buffers)
    {
        return nullptr;
    }

    state.lock.lock();
    TraceBuffer * buffer = state.freeBuffers;
    if (buffer)
    {
        state.freeBuffers = buffer->nextFree;
    }
    state.lock.unlock();

    if (!buffer)
    {
        threadState = TraceThreadState{nullptr, state.generation.load(std::memory_order_relaxed)};
        state.missingBufferCount.fetch_add(1, std::memory_order_relaxed);
        return nullptr;
    }

    bindBuffer(buffer, TraceThreadKind::EXTERNAL, kInvalidProcessorNumber);
    return buffer;
}

void Tracer::bindBuffer(TraceBuffer * buffer, TraceThreadKind kind, uint16_t processorNumber) noexcept
{
    int32_t threadId = getThreadId();

    state.lock.lock();
    buffer->ownerStartIndex = buffer->writeIndex.load(std::memory_order_relaxed);
    buffer->threadId = threadId;
    buffer->processorNumber = processorNumber;
    buffer->threadKind = kind;
    state.lock.unlock();

    threadState = TraceThreadState{buffer, state.generation.load(std::memory_order_relaxed)};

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
    ::close(fd);
    SILK_CHECK_ERROR(r, error, "could not write the trace dump %s", path);
    return 0;
}

int Tracer::dump(int fd, Error * error) noexcept
{
    SILK_CHECK_BOOL(state.buffers, EINVAL, error, "could not dump the trace: the tracer is not initialized");

    TraceFileHeader header;
    header.bufferCount = state.bufferCount;
    header.tscFrequency = state.tscFrequency;
    header.initializeAnchor = state.initializeAnchor;
    sampleClockAnchor(&header.dumpAnchor);
    int (*anchor)(int, Error *) noexcept = &Tracer::dump;
    header.anchorAddress = reinterpret_cast<uintptr_t>(anchor);

    TraceDumpStream stream;
    stream.fd = fd;
    writeDumpBytes(&stream, &header, sizeof(TraceFileHeader));

    state.lock.lock();
    for (TraceProvider * provider = state.providers; provider; provider = provider->next)
    {
        writeDumpSchema(&stream, provider);
    }
    writeDumpLine(&stream, "end\n");

    for (uint32_t i = 0; i < state.bufferCount; ++i)
    {
        TraceBuffer * buffer = &state.buffers[i];
        uint64_t capacity = buffer->slotMask + 1;
        uint64_t endIndex = buffer->writeIndex.load(std::memory_order_acquire);

        TraceFileBuffer bufferHeader;
        bufferHeader.firstIndex = endIndex > capacity ? endIndex - capacity : 0;
        bufferHeader.slotCount = endIndex - bufferHeader.firstIndex;
        bufferHeader.capacity = capacity;
        bufferHeader.ownerStartIndex = buffer->ownerStartIndex;
        bufferHeader.threadId = buffer->threadId;
        bufferHeader.processorNumber = buffer->processorNumber;
        bufferHeader.threadKind = uint8_t(buffer->threadKind);
        writeDumpBuffer(&stream, buffer, bufferHeader);
    }
    state.lock.unlock();

    flushDumpStream(&stream);
    SILK_CHECK_ERROR(stream.r, error, "could not write the trace dump");
    return 0;
}

} // namespace silk
