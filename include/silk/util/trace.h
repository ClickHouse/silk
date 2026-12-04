#pragma once

#include <silk/util/platform.h>
#include <silk/util/spinlock.h>
#include <silk/util/tsc.h>

#include <atomic>
#include <cstdint>
#include <string_view>
#include <type_traits>
#include <utility>

namespace silk
{

class Error;

/** Decoding of one trace event argument, as the readout tools print it. */
enum class TraceArgType : uint8_t
{
    UINT,
    INT,
    BOOL,
    ENUM,
    POINTER,
    FIBER_ID,
    TEXT,
};

/** One argument of a trace event: its name, type and position in the record. */
struct TraceArgInfo
{
    /** Argument name. */
    const char * name = nullptr;
    /** Enumerator names when type is ENUM, indexed by value; null otherwise. */
    const char * const * enumNames = nullptr;
    /** Number of enumNames. */
    uint8_t enumCount = 0;
    /** How the readout decodes the value. */
    TraceArgType type = TraceArgType::UINT;
    /** Payload lane: 0 is the upper half of record word 1, 1-2 are words 2-3, 3-5 are words 0, 2, 3 of the continuation slot. */
    uint8_t lane = 0;
    /** Bit offset inside the lane. */
    uint8_t shift = 0;
    /** Bit width of the value. */
    uint8_t bits = 0;
};

/** Schema of one trace event. */
struct TraceEventInfo
{
    /** Event name. */
    const char * name = nullptr;
    /** Argument descriptions, argCount entries. */
    const TraceArgInfo * args = nullptr;
    /** Event id stored in the record. */
    uint16_t id = 0;
    /** Group bit that enables the event. */
    uint8_t group = 0;
    /** Number of arguments. */
    uint8_t argCount = 0;
    /** Record slots the event takes: 1 or 2. */
    uint8_t slotCount = 1;
};

/** Name of one trace group bit. */
struct TraceGroupInfo
{
    /** Group name. */
    const char * name = nullptr;
    /** Bit index in the group mask. */
    uint8_t bit = 0;
};

/**
 * Schema of a set of trace events declared together by SILK_TRACE_DECLARE_PROVIDER. A provider owns one page of
 * event ids and a set of group bits; the readout learns every registered provider from the dump.
 */
struct TraceProvider
{
    /** Provider name. */
    const char * name = nullptr;
    /** Events of the provider, eventCount entries. */
    const TraceEventInfo * events = nullptr;
    /** Groups of the provider, groupCount entries. */
    const TraceGroupInfo * groups = nullptr;
    /** First event id of the provider page. */
    uint16_t idBase = 0;
    /** Number of events. */
    uint16_t eventCount = 0;
    /** Number of groups. */
    uint8_t groupCount = 0;
    /** Next registered provider. */
    TraceProvider * next = nullptr;
};

/** Kind of the thread that owns a trace buffer. */
enum class TraceThreadKind : uint8_t
{
    NONE,
    SCHEDULER,
    WORKER,
    EXTERNAL,
};

/**
 * Ring of fixed-size trace records written by exactly one thread. The ring always overwrites the oldest records.
 * A reader on another thread (a snapshot) or in gdb finds the valid records from writeIndex.
 */
struct TraceBuffer
{
    /** Record slot words. */
    static constexpr uint32_t SLOT_WORDS = 4;

    /** Event id of the second slot of a two-slot record. */
    static constexpr uint16_t CONTINUATION_ID = 0xFFFF;

    /** Append a record of slotCount slots; lanes holds the six payload lanes. Called only by the owner thread. */
    void write(uint64_t cycles, uint16_t eventId, const uint64_t * lanes, uint32_t slotCount) noexcept;

    /** Owner-written region. */
    struct alignas(kCacheLineSize)
    {
        /** Number of slots written since the buffer was allocated. */
        std::atomic<uint64_t> writeIndex{};
    };

    /** Region written at attach and read by the readout. */
    struct alignas(kCacheLineSize)
    {
        /** Record words, (slotMask + 1) * SLOT_WORDS entries, mmap'd at initialization. */
        std::atomic<uint64_t> * words = nullptr;
        /** Slot count minus one; the slot count is a power of two. */
        uint64_t slotMask = 0;
        /** writeIndex when the current owner attached; older records belong to a previous owner. */
        uint64_t ownerStartIndex = 0;
        /** Kernel thread id of the current owner; zero while free. */
        int32_t threadId = 0;
        /** Processor number of a scheduler thread; kInvalidProcessorNumber otherwise. */
        uint16_t processorNumber = kInvalidProcessorNumber;
        /** Kind of the current owner. */
        TraceThreadKind threadKind = TraceThreadKind::NONE;
        /** Next free external buffer. */
        TraceBuffer * nextFree = nullptr;
    };
};

/** A (TSC, CLOCK_MONOTONIC, CLOCK_REALTIME) sample that maps record timestamps to wall time. */
struct TraceClockAnchor
{
    /** TSC cycles. */
    uint64_t cycles = 0;
    /** CLOCK_MONOTONIC in nanoseconds. */
    uint64_t monotonicNs = 0;
    /** CLOCK_REALTIME in nanoseconds. */
    uint64_t realtimeNs = 0;
};

/** The calling thread's binding; valid while generation matches the tracer's. */
struct TraceThreadState
{
    /** Bound buffer; null when none was free. */
    TraceBuffer * buffer = nullptr;
    /** Tracer generation the binding belongs to; zero = unbound. */
    uint64_t generation = 0;
};

/** Global tracer state. */
struct TraceState
{
    /** Read-mostly line polled by every probe. */
    struct alignas(kCacheLineSize)
    {
        /** Enabled groups. */
        std::atomic<uint64_t> groupMask{};
        /** Incremented by every initialize and destroy; a thread binding of another generation is stale. */
        std::atomic<uint64_t> generation{1};
    };

    /** Cold state: written at initialize and on external attach / detach. */
    struct alignas(kCacheLineSize)
    {
        /** Buffer array: scheduler buffers, worker buffers, external buffers. */
        TraceBuffer * buffers = nullptr;
        /** Number of buffers. */
        uint32_t bufferCount = 0;
        /** Number of scheduler buffers. */
        uint16_t schedulerBuffers = 0;
        /** Number of worker buffers. */
        uint16_t workerBuffers = 0;
        /** Slots per buffer. */
        uint64_t bufferSlots = 0;
        /** Protects freeBuffers and providers. */
        SpinLock lock;
        /** Free external buffers. */
        TraceBuffer * freeBuffers = nullptr;
        /** Registered providers. */
        TraceProvider * providers = nullptr;
        /** Clock sample taken at initialize. */
        TraceClockAnchor initializeAnchor;
        /** Tsc::getFrequency at initialize, for readers of a core. */
        uint64_t tscFrequency = 0;
        /** Threads that found no free external buffer. */
        std::atomic<uint64_t> missingBufferCount{};
    };
};

/**
 * Process-wide in-memory event tracer. Every thread that emits an event writes into its own ring, so a probe takes
 * no lock and no atomic read-modify-write. A probe whose group is disabled costs one relaxed load and a branch.
 * Lifecycle: initialize once before any probe can fire with its group enabled, destroy after the last one.
 */
class Tracer
{
public:
    /** Group bits owned by silk; applications use bits FIRST_APPLICATION_GROUP and above. */
    static constexpr uint8_t FIRST_APPLICATION_GROUP = 32;

    /** Event ids per provider page. */
    static constexpr uint16_t PROVIDER_PAGE_SIZE = 0x1000;

    /** Sizes of the buffer pool. */
    struct Options
    {
        /** Slots per buffer; rounded up to a power of two. */
        uint32_t bufferSlots = 32 * 1024;
        /** Buffers reserved for scheduler threads, indexed by processor number. */
        uint16_t schedulerBuffers = 0;
        /** Buffers reserved for worker threads, indexed by worker number. */
        uint16_t workerBuffers = 0;
        /** Buffers that other threads take on their first event and return at exit. */
        uint16_t externalBuffers = 16;
        /** Initial group mask. */
        uint64_t groups = 0;
    };

    /** Allocate the buffer pool and set the group mask. Returns 0 or ENOMEM. */
    static int initialize(const Options & options, Error * error) noexcept;

    /** Free the buffer pool; every thread must have stopped emitting events. */
    static void destroy() noexcept;

    /** Return true when any group in groupMask is enabled. */
    static bool isEnabled(uint64_t groupMask) noexcept { return state.groupMask.load(std::memory_order_relaxed) & groupMask; }

    /** Return the enabled group mask. */
    static uint64_t getGroups() noexcept { return state.groupMask.load(std::memory_order_relaxed); }

    /** Enable exactly the groups in groupMask; probes on every thread see the change at their next event. */
    static void setGroups(uint64_t groupMask) noexcept;

    /** Enable the groups in groupMask in addition to the enabled ones. */
    static void enableGroups(uint64_t groupMask) noexcept;

    /** Disable the groups in groupMask, leaving the others as they are. */
    static void disableGroups(uint64_t groupMask) noexcept;

    /**
     * Parse a comma-separated list of group names of the registered providers (case-insensitive), "all", or masks
     * in C notation ("fiber,width,0x100000000") into groupMask. EINVAL names an unknown group.
     */
    static int parseGroups(std::string_view names, uint64_t * groupMask, Error * error) noexcept;

    /**
     * Add a provider's schema to the dump and its group names to parseGroups. Callable at any time, before or
     * after initialize; registering a provider again does nothing. EEXIST when its id page or a group bit is taken.
     */
    static int registerProvider(TraceProvider * provider, Error * error) noexcept;

    /** Bind a reserved buffer to the calling scheduler or worker thread; index is the processor or worker number. */
    static void attachThread(TraceThreadKind kind, uint16_t index) noexcept;

    /** Unbind the calling thread's buffer; an external buffer returns to the pool. */
    static void detachThread() noexcept;

    /** Write every provider schema and every buffer to fd. Safe while other threads emit events. */
    static int dump(int fd, Error * error) noexcept;

    /** Write the dump to a new file at path, replacing an existing one. */
    static int dump(const char * path, Error * error) noexcept;

    /** Return the calling thread's buffer, binding an external one on first use; null when none is free. */
    static TraceBuffer * getThreadBuffer() noexcept;

    /** Return the number of threads that found no free external buffer; their events are dropped. */
    static uint64_t getMissingBufferCount() noexcept { return state.missingBufferCount.load(std::memory_order_relaxed); }

private:
    //
    // Data structures.
    //

    /** Returns an external buffer to the pool at thread exit. */
    struct ThreadSlot
    {
        /** Return the bound external buffer to the pool. */
        ~ThreadSlot() noexcept;
    };

    //
    // Helpers.
    //

    static TraceBuffer * attachExternalThread() noexcept;
    static void bindBuffer(TraceBuffer * buffer, TraceThreadKind kind, uint16_t processorNumber) noexcept;
    static void sampleClockAnchor(TraceClockAnchor * anchor) noexcept;

    //
    // State.
    //

    /** The calling thread's binding. */
    inline static thread_local TraceThreadState threadState;

    inline static TraceState state;
};

//
// Argument encoding.
//

/** Encodes a trace argument of type T into at most 64 bits. Specialize for new argument types. */
template <typename T, typename Enable = void>
struct TraceArg;

/** Unsigned and signed integers. */
template <typename T>
struct TraceArg<T, std::enable_if_t<std::is_integral_v<T> && !std::is_same_v<T, bool>>>
{
    /** Bits the value takes in the record. */
    static constexpr uint8_t BITS = sizeof(T) * 8;
    /** How the readout decodes the value. */
    static constexpr TraceArgType TYPE = std::is_signed_v<T> ? TraceArgType::INT : TraceArgType::UINT;
    /** Enumerator names; none. */
    static constexpr const char * const * ENUM_NAMES = nullptr;
    /** Number of ENUM_NAMES. */
    static constexpr uint8_t ENUM_COUNT = 0;

    /** Return the value zero-extended to 64 bits. */
    static uint64_t encode(T value) noexcept { return static_cast<std::make_unsigned_t<T>>(value); }
};

/** Booleans. */
template <>
struct TraceArg<bool>
{
    /** Bits the value takes in the record. */
    static constexpr uint8_t BITS = 1;
    /** How the readout decodes the value. */
    static constexpr TraceArgType TYPE = TraceArgType::BOOL;
    /** Enumerator names; none. */
    static constexpr const char * const * ENUM_NAMES = nullptr;
    /** Number of ENUM_NAMES. */
    static constexpr uint8_t ENUM_COUNT = 0;

    /** Return 1 for true, 0 for false. */
    static uint64_t encode(bool value) noexcept { return value; }
};

/** Enums declared with SILK_TRACE_ENUM. */
template <typename T>
struct TraceArg<T, std::enable_if_t<std::is_enum_v<T>>>
{
    /** Bits the value takes in the record. */
    static constexpr uint8_t BITS = sizeof(T) * 8;
    /** How the readout decodes the value. */
    static constexpr TraceArgType TYPE = TraceArgType::ENUM;
    /** Enumerator names, indexed by value. */
    static constexpr const char * const * ENUM_NAMES = getTraceEnumNames(T{});
    /** Number of ENUM_NAMES. */
    static constexpr uint8_t ENUM_COUNT = getTraceEnumCount(T{});

    /** Return the underlying value. */
    static uint64_t encode(T value) noexcept { return static_cast<std::make_unsigned_t<std::underlying_type_t<T>>>(value); }
};

/** Pointers, printed in hex. */
template <typename T>
struct TraceArg<T *>
{
    /** Bits the value takes in the record. */
    static constexpr uint8_t BITS = 64;
    /** How the readout decodes the value. */
    static constexpr TraceArgType TYPE = TraceArgType::POINTER;
    /** Enumerator names; none. */
    static constexpr const char * const * ENUM_NAMES = nullptr;
    /** Number of ENUM_NAMES. */
    static constexpr uint8_t ENUM_COUNT = 0;

    /** Return the address. */
    static uint64_t encode(T * value) noexcept { return reinterpret_cast<uintptr_t>(value); }
};

/**
 * Eight characters of text as one trace argument. An event carries a longer text as several TraceText arguments
 * named base0, base1, ...; the readout joins them into one string named base.
 */
struct TraceText
{
    /** The characters, the first one in the low byte; unused bytes are zero. */
    uint64_t chars = 0;
};

/** Return part (0, 1, ...) of text as eight characters for a TraceText argument. */
inline TraceText makeTraceText(std::string_view text, uint32_t part) noexcept
{
    TraceText result;
    for (uint32_t i = 0; i < 8 && part * 8 + i < text.size(); ++i)
    {
        result.chars |= uint64_t(uint8_t(text[part * 8 + i])) << (8 * i);
    }
    return result;
}

/** Short text. */
template <>
struct TraceArg<TraceText>
{
    /** Bits the value takes in the record. */
    static constexpr uint8_t BITS = 64;
    /** How the readout decodes the value. */
    static constexpr TraceArgType TYPE = TraceArgType::TEXT;
    /** Enumerator names; none. */
    static constexpr const char * const * ENUM_NAMES = nullptr;
    /** Number of ENUM_NAMES. */
    static constexpr uint8_t ENUM_COUNT = 0;

    /** Return the characters. */
    static uint64_t encode(TraceText text) noexcept { return text.chars; }
};

/** Payload lanes of a record. */
static constexpr uint32_t TRACE_LANE_COUNT = 6;

/** Capacity of each payload lane in bits: the upper half of word 1, then five whole words. */
static constexpr uint8_t TRACE_LANE_BITS[TRACE_LANE_COUNT] = {32, 64, 64, 64, 64, 64};

/** Position of one argument in the payload lanes. */
struct TracePlacement
{
    /** Lane index. */
    uint8_t lane = 0;
    /** Bit offset in the lane. */
    uint8_t shift = 0;
};

/** First-fit placement of ArgCount arguments of the given widths into the payload lanes. */
template <uint32_t ArgCount>
struct TraceLayout
{
    /** Compute the placement of each argument from its width in bits. */
    constexpr explicit TraceLayout(const uint8_t * bits) noexcept;

    /** Placement of each argument; one dummy entry when ArgCount is zero. */
    TracePlacement placements[ArgCount ? ArgCount : 1] = {};
    /** Record slots the event takes. */
    uint8_t slotCount = 1;
    /** False when the arguments do not fit two slots. */
    bool fits = true;
};

/** Compile-time description of one event: id, group and argument types given as a function type void(Args...). */
template <uint16_t Id, uint8_t Group, typename Signature>
struct TraceEvent;

/** Instantiated by SILK_TRACE_DECLARE_PROVIDER for each event. */
template <uint16_t Id, uint8_t Group, typename... Args>
struct TraceEvent<Id, Group, void(Args...)>
{
    /** Event id stored in the record. */
    static constexpr uint16_t ID = Id;
    /** Group bit that enables the event. */
    static constexpr uint8_t GROUP = Group;
    /** Mask of GROUP for Tracer::isEnabled. */
    static constexpr uint64_t GROUP_MASK = uint64_t(1) << Group;
    /** Number of arguments. */
    static constexpr uint32_t ARG_COUNT = sizeof...(Args);
    /** Width of each argument in bits. */
    static constexpr uint8_t BITS[ARG_COUNT ? ARG_COUNT : 1] = {TraceArg<Args>::BITS...};
    /** Placement of the arguments in the record. */
    static constexpr TraceLayout<ARG_COUNT> LAYOUT{BITS};
    static_assert(LAYOUT.fits, "trace event arguments do not fit two record slots");

    /** Encode the arguments and append the record to the calling thread's buffer. */
    static void write(uint64_t cycles, Args... args) noexcept;

    /** Fill infos, one entry per argument, from the argument names. */
    static constexpr void describe(const char * const * names, TraceArgInfo * infos) noexcept;

private:
    template <size_t... I>
    static void pack(std::index_sequence<I...>, uint64_t * lanes, Args... args) noexcept;

    template <size_t... I>
    static constexpr void describeArgs(std::index_sequence<I...>, const char * const * names, TraceArgInfo * infos) noexcept;
};

/** Argument schema table of one event, computed at compile time. */
template <typename Event, uint32_t ArgCount>
struct TraceArgTable
{
    /** Build the table from the argument names. */
    constexpr explicit TraceArgTable(const char * const * names) noexcept;

    /** One entry per argument. */
    TraceArgInfo args[ArgCount ? ArgCount : 1] = {};
};

//
// Inline definitions.
//

inline void TraceBuffer::write(uint64_t cycles, uint16_t eventId, const uint64_t * lanes, uint32_t slotCount) noexcept
{
    uint64_t index = writeIndex.load(std::memory_order_relaxed);
    uint64_t cpu = getCurrentProcessor();
    std::atomic<uint64_t> * slot = &words[(index & slotMask) * SLOT_WORDS];
    uint64_t header = eventId | (cpu << 16) | (lanes[0] << 32);
    slot[0].store(cycles, std::memory_order_relaxed);
    slot[1].store(header, std::memory_order_relaxed);
    slot[2].store(lanes[1], std::memory_order_relaxed);
    slot[3].store(lanes[2], std::memory_order_relaxed);

    if (slotCount == 2)
    {
        slot = &words[((index + 1) & slotMask) * SLOT_WORDS];
        slot[0].store(lanes[3], std::memory_order_relaxed);
        slot[1].store(CONTINUATION_ID, std::memory_order_relaxed);
        slot[2].store(lanes[4], std::memory_order_relaxed);
        slot[3].store(lanes[5], std::memory_order_relaxed);
    }

    writeIndex.store(index + slotCount, std::memory_order_release);
}

inline TraceBuffer * Tracer::getThreadBuffer() noexcept
{
    if (threadState.generation != state.generation.load(std::memory_order_relaxed)) [[unlikely]]
    {
        return attachExternalThread();
    }
    return threadState.buffer;
}

template <uint32_t ArgCount>
constexpr TraceLayout<ArgCount>::TraceLayout(const uint8_t * bits) noexcept
{
    uint8_t used[TRACE_LANE_COUNT] = {};
    for (uint32_t i = 0; i < ArgCount; ++i)
    {
        placements[i].lane = 0xFF;
        for (uint8_t lane = 0; lane < TRACE_LANE_COUNT; ++lane)
        {
            if (TRACE_LANE_BITS[lane] - used[lane] >= bits[i])
            {
                placements[i].lane = lane;
                placements[i].shift = used[lane];
                used[lane] += bits[i];
                break;
            }
        }

        if (placements[i].lane == 0xFF)
        {
            fits = false;
        }
        else if (placements[i].lane >= 3)
        {
            slotCount = 2;
        }
    }
}

template <uint16_t Id, uint8_t Group, typename... Args>
void TraceEvent<Id, Group, void(Args...)>::write(uint64_t cycles, Args... args) noexcept
{
    TraceBuffer * buffer = Tracer::getThreadBuffer();
    if (!buffer) [[unlikely]]
    {
        return;
    }

    uint64_t lanes[TRACE_LANE_COUNT] = {};
    pack(std::index_sequence_for<Args...>{}, lanes, args...);
    buffer->write(cycles, ID, lanes, LAYOUT.slotCount);
}

template <uint16_t Id, uint8_t Group, typename... Args>
constexpr void TraceEvent<Id, Group, void(Args...)>::describe(const char * const * names, TraceArgInfo * infos) noexcept
{
    describeArgs(std::index_sequence_for<Args...>{}, names, infos);
}

template <uint16_t Id, uint8_t Group, typename... Args>
template <size_t... I>
void TraceEvent<Id, Group, void(Args...)>::pack(std::index_sequence<I...>, uint64_t * lanes, Args... args) noexcept
{
    ((lanes[LAYOUT.placements[I].lane] |= TraceArg<Args>::encode(args) << LAYOUT.placements[I].shift), ...);
}

template <uint16_t Id, uint8_t Group, typename... Args>
template <size_t... I>
constexpr void
TraceEvent<Id, Group, void(Args...)>::describeArgs(std::index_sequence<I...>, const char * const * names, TraceArgInfo * infos) noexcept
{
    ((infos[I] = TraceArgInfo{
          names[I],
          TraceArg<Args>::ENUM_NAMES,
          TraceArg<Args>::ENUM_COUNT,
          TraceArg<Args>::TYPE,
          LAYOUT.placements[I].lane,
          LAYOUT.placements[I].shift,
          BITS[I]}),
     ...);
}

template <typename Event, uint32_t ArgCount>
constexpr TraceArgTable<Event, ArgCount>::TraceArgTable(const char * const * names) noexcept
{
    Event::describe(names, args);
}

} // namespace silk

/** Strip one pair of parentheses. */
#define SILK_TRACE_UNPAREN(...) __VA_ARGS__

/**
 * Declare an enum usable as a trace argument; the readout prints its enumerator names.
 *
 *   SILK_TRACE_ENUM(EnqueueKind, LOCAL, MIGRATE)
 */
#define SILK_TRACE_ENUM(name, ...) \
    enum class name : uint8_t \
    { \
        __VA_ARGS__ \
    }; \
    inline constexpr const char * name##TraceNames[] = {SILK_TRACE_ENUM_NAMES(__VA_ARGS__)}; \
    constexpr const char * const * getTraceEnumNames(name) noexcept \
    { \
        return name##TraceNames; \
    } \
    constexpr uint8_t getTraceEnumCount(name) noexcept \
    { \
        return sizeof(name##TraceNames) / sizeof(name##TraceNames[0]); \
    }

#define SILK_TRACE_STRINGIFY_ONE(x) #x,
#define SILK_TRACE_ENUM_NAMES(...) SILK_TRACE_FOR_EACH(SILK_TRACE_STRINGIFY_ONE, __VA_ARGS__)

#define SILK_TRACE_FOR_EACH(macro, ...) __VA_OPT__(SILK_TRACE_EXPAND(SILK_TRACE_FOR_EACH_HELPER(macro, __VA_ARGS__)))
#define SILK_TRACE_FOR_EACH_HELPER(macro, first, ...) \
    macro(first) __VA_OPT__(SILK_TRACE_FOR_EACH_AGAIN SILK_TRACE_PARENS(macro, __VA_ARGS__))
#define SILK_TRACE_FOR_EACH_AGAIN() SILK_TRACE_FOR_EACH_HELPER
#define SILK_TRACE_PARENS ()
#define SILK_TRACE_EXPAND(...) SILK_TRACE_EXPAND4(SILK_TRACE_EXPAND4(SILK_TRACE_EXPAND4(SILK_TRACE_EXPAND4(__VA_ARGS__))))
#define SILK_TRACE_EXPAND4(...) SILK_TRACE_EXPAND3(SILK_TRACE_EXPAND3(SILK_TRACE_EXPAND3(SILK_TRACE_EXPAND3(__VA_ARGS__))))
#define SILK_TRACE_EXPAND3(...) SILK_TRACE_EXPAND2(SILK_TRACE_EXPAND2(SILK_TRACE_EXPAND2(SILK_TRACE_EXPAND2(__VA_ARGS__))))
#define SILK_TRACE_EXPAND2(...) SILK_TRACE_EXPAND1(SILK_TRACE_EXPAND1(SILK_TRACE_EXPAND1(SILK_TRACE_EXPAND1(__VA_ARGS__))))
#define SILK_TRACE_EXPAND1(...) __VA_ARGS__

#define SILK_TRACE_DECLARE_GROUP(name, bit) static constexpr uint8_t name = bit;
#define SILK_TRACE_DESCRIBE_GROUP(name, bit) silk::TraceGroupInfo{#name, bit},
#define SILK_TRACE_EVENT_INDEX(name, group, types, names) name##Index,
#define SILK_TRACE_SIGNATURE(...) void(__VA_ARGS__)
#define SILK_TRACE_NAME_ARRAY(...) {__VA_ARGS__ __VA_OPT__(, ) nullptr}
#define SILK_TRACE_DECLARE_EVENT(name, group, types, names) \
    using name##Event = silk::TraceEvent<ID_BASE + name##Index, group, SILK_TRACE_SIGNATURE types>; \
    struct name : name##Event \
    { \
        static constexpr const char * NAMES[] = SILK_TRACE_NAME_ARRAY names; \
        static_assert(sizeof(NAMES) / sizeof(NAMES[0]) == ARG_COUNT + 1, "trace event names and types differ in count"); \
        static constexpr silk::TraceArgTable<name##Event, ARG_COUNT> ARGS{NAMES}; \
    };
#define SILK_TRACE_DESCRIBE_EVENT(name, group, types, names) \
    silk::TraceEventInfo{#name, name::ARGS.args, name::ID, name::GROUP, name::ARG_COUNT, name::LAYOUT.slotCount},

/**
 * Declare a trace provider in a namespace of its own: an event-id page, groups and events. Each event line is
 * x(Name, GROUP, (argument types), ("argument names")); an event without arguments takes (), ().
 *
 *   #define MY_GROUPS(x) x(REQUEST, 32)
 *   #define MY_EVENTS(x) \
 *       x(RequestStart, REQUEST, (uint64_t, uint32_t), ("request", "size"))
 *   SILK_TRACE_DECLARE_PROVIDER(MyApp, 0x1000, MY_GROUPS, MY_EVENTS)
 *
 *   SILK_TRACE(MyApp, RequestStart, requestId, size);
 *
 * Register the provider with Tracer::registerProvider(&MyApp::provider, error) before the first dump.
 */
#define SILK_TRACE_DECLARE_PROVIDER(name, idBase, groupList, eventList) \
    namespace name \
    { \
    static constexpr uint16_t ID_BASE = idBase; \
    groupList(SILK_TRACE_DECLARE_GROUP) enum : uint16_t { eventList(SILK_TRACE_EVENT_INDEX) EVENT_COUNT }; \
    eventList(SILK_TRACE_DECLARE_EVENT) inline constexpr silk::TraceEventInfo events[] = {eventList(SILK_TRACE_DESCRIBE_EVENT)}; \
    inline constexpr silk::TraceGroupInfo groups[] = {groupList(SILK_TRACE_DESCRIBE_GROUP)}; \
    inline silk::TraceProvider provider{ \
        #name, events, groups, ID_BASE, EVENT_COUNT, static_cast<uint8_t>(sizeof(groups) / sizeof(groups[0])), nullptr}; \
    }

#if defined(SILK_TRACE_DISABLED)
// The arguments stay type-checked and referenced but are never evaluated.
#    define SILK_TRACE(provider, event, ...) \
        do \
        { \
            if constexpr (false) \
            { \
                provider::event::write(0 __VA_OPT__(, ) __VA_ARGS__); \
            } \
        } while (0)
#    define SILK_TRACE_AT(cycles, provider, event, ...) \
        do \
        { \
            if constexpr (false) \
            { \
                provider::event::write((cycles)__VA_OPT__(, ) __VA_ARGS__); \
            } \
        } while (0)
#else
/** Emit event of provider with the given arguments when its group is enabled; the arguments are evaluated only then. */
#    define SILK_TRACE(provider, event, ...) \
        do \
        { \
            if (silk::Tracer::isEnabled(provider::event::GROUP_MASK)) [[unlikely]] \
            { \
                provider::event::write(silk::Tsc::getCycles() __VA_OPT__(, ) __VA_ARGS__); \
            } \
        } while (0)
/** SILK_TRACE with a TSC value the caller already read. */
#    define SILK_TRACE_AT(cycles, provider, event, ...) \
        do \
        { \
            if (silk::Tracer::isEnabled(provider::event::GROUP_MASK)) [[unlikely]] \
            { \
                provider::event::write((cycles)__VA_OPT__(, ) __VA_ARGS__); \
            } \
        } while (0)
#endif
