#pragma once

#include <silk/util/platform.h>
#include <silk/util/spinlock.h>
#include <silk/util/tsc.h>

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <iterator>
#include <string_view>
#include <type_traits>
#include <utility>

namespace silk
{

class Error;
class FiberScheduler;

namespace detail
{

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
    PROCESSOR,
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

} // namespace detail

/**
 * Schema of a set of trace events declared together by SILK_TRACE_DECLARE_PROVIDER. A provider owns one page of
 * event ids and a set of group bits; the readout learns every registered provider from the dump. A registered
 * provider and the strings it points to must stay valid for the life of the process.
 */
struct TraceProvider
{
    /** Provider name. */
    const char * name = nullptr;
    /** Events of the provider, eventCount entries. */
    const detail::TraceEventInfo * events = nullptr;
    /** Groups of the provider, groupCount entries. */
    const detail::TraceGroupInfo * groups = nullptr;
    /** One bit per event, set while Tracer::setEvents keeps the event off; eventCount / 64 + 1 words. */
    std::atomic<uint64_t> * disabledEvents = nullptr;
    /** First event id of the provider page. */
    uint16_t idBase = 0;
    /** Number of events. */
    uint16_t eventCount = 0;
    /** Number of groups. */
    uint8_t groupCount = 0;
    /** Next registered provider; set before the provider is published. */
    TraceProvider * next = nullptr;
};

namespace detail
{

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
 * Before a record the writer raises claimIndex, after it writeIndex; a reader on another thread, in gdb or in a
 * core keeps the slots in [max(writeIndex, claimIndex) - capacity, writeIndex).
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
        /** Number of slots completely written since the buffer was allocated. */
        std::atomic<uint64_t> writeIndex{};
        /** Number of slots written or being written; ahead of writeIndex while a record is in flight. */
        std::atomic<uint64_t> claimIndex{};
    };

    /** Region written at attach and read by the readout. */
    struct alignas(kCacheLineSize)
    {
        /** Record words, (slotMask + 1) * SLOT_WORDS entries, mapped at initialization; accessed atomically. */
        uint64_t * words = nullptr;
        /** Slot count minus one; the slot count is a power of two. */
        uint64_t slotMask = 0;
        /** writeIndex when the last owner attached; older records belong to a previous owner. */
        uint64_t ownerStartIndex = 0;
        /** Kernel thread id of the last owner, kept after it detaches so its records keep their owner. */
        int32_t threadId = 0;
        /** Processor number of a scheduler thread; kInvalidProcessorNumber otherwise. */
        uint16_t processorNumber = kInvalidProcessorNumber;
        /** Kind of the last owner. */
        TraceThreadKind threadKind = TraceThreadKind::NONE;
        /** True while a thread owns the buffer. */
        bool bound = false;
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

/** What a TraceMaskChange records. */
enum class TraceChangeKind : uint8_t
{
    GROUPS,
    EVENT_ON,
    EVENT_OFF,
};

/** One change of what is recorded, kept so the readout knows which events covered which time. */
struct TraceMaskChange
{
    /** TSC cycles of the change. */
    uint64_t cycles = 0;
    /** Group mask from then on; the unchanged mask for an event switch. */
    uint64_t groupMask = 0;
    /**
     * TSC cycles after every thread of the process was made to see the change: a probe that checks its group or
     * switch later sees the new state. Zero until then, or when the process could not be fenced.
     */
    uint64_t publishedCycles = 0;
    /** Event id of an EVENT_ON or EVENT_OFF change. */
    uint16_t eventId = 0;
    /** A group mask change, or the switch of one event. */
    TraceChangeKind kind = TraceChangeKind::GROUPS;
};

} // namespace detail

/** Called with the address and size of a ring mapping after it is mapped and before it is unmapped. */
using TraceMemoryCallback = void(void * address, size_t size) noexcept;

namespace detail
{

/** Global tracer state. */
struct TraceState
{
    /** Group mask changes and event switches kept for the dump; older changes are dropped. */
    static constexpr uint32_t MASK_HISTORY_SIZE = 256;

    /** Read-mostly line polled by every probe. */
    struct alignas(kCacheLineSize)
    {
        /** Enabled groups. */
        std::atomic<uint64_t> groupMask{};
        /** Incremented by every initialize and destroy; a thread binding of another generation is stale. */
        std::atomic<uint64_t> generation{1};
    };

    /** Buffer pool: written at initialize, destroy and on thread attach / detach, under poolLock. */
    struct alignas(kCacheLineSize)
    {
        /** Serializes the pool, buffer ownership and destroy. */
        SpinLock poolLock;
        /** Buffer array: scheduler buffers, worker buffers, external buffers. */
        TraceBuffer * buffers = nullptr;
        /** Number of buffers. */
        uint32_t bufferCount = 0;
        /** Number of scheduler buffers. */
        uint16_t schedulerBuffers = 0;
        /** Number of worker buffers. */
        uint16_t workerBuffers = 0;
        /** Free external buffers. */
        TraceBuffer * freeBuffers = nullptr;
        /** Called before each ring is unmapped; null for none. */
        TraceMemoryCallback * accountUnmapped = nullptr;
        /** Threads that found no free external buffer. */
        std::atomic<uint64_t> missingBufferCount{};
    };

    /** Providers and group mask history: written on registration and mask changes, under providerLock. */
    struct alignas(kCacheLineSize)
    {
        /** Serializes registration, name lookup and the mask history. */
        SpinLock providerLock;
        /** Registered providers, newest first; readers traverse it without the lock. */
        std::atomic<TraceProvider *> providers{};
        /** The last MASK_HISTORY_SIZE changes, a ring indexed by maskChangeCount. */
        TraceMaskChange maskHistory[MASK_HISTORY_SIZE];
        /** Changes since initialize. */
        uint32_t maskChangeCount = 0;
        /** TSC cycles of the last Tracer::startCapture; zero when none. */
        uint64_t captureStartCycles = 0;
        /** Clock sample taken at initialize. */
        TraceClockAnchor initializeAnchor;
        /** Tsc::getFrequency at initialize, for readers of a core. */
        uint64_t tscFrequency = 0;
    };
};

/**
 * Process-wide in-memory event tracer. Every thread that emits an event writes into its own ring, so a probe takes
 * no lock and no atomic read-modify-write. A probe whose group is disabled costs one relaxed load and a branch.
 * Requires silk::initialize (the TSC frequency). Lifecycle: initialize once, destroy after the last probe and the
 * last dump have finished.
 */
template <uint16_t Id, uint8_t Group, typename Signature>
struct TraceEvent;

} // namespace detail

class Tracer
{
public:
    /** False when the probes are compiled out (SILK_TRACE=OFF). */
#if defined(SILK_TRACE_DISABLED)
    static constexpr bool COMPILED = false;
#else
    static constexpr bool COMPILED = true;
#endif

    /** Group bits owned by silk; applications use bits FIRST_APPLICATION_GROUP and above. */
    static constexpr uint8_t FIRST_APPLICATION_GROUP = 32;

    /** Event ids per provider page; a provider's idBase is a multiple of it. */
    static constexpr uint16_t PROVIDER_PAGE_SIZE = 0x1000;

    /** Sizes of the buffer pool and the initial group mask. */
    struct Options
    {
        /** Slots per scheduler thread ring; rounded up to a power of two. */
        uint32_t schedulerSlots = 32 * 1024;
        /** Slots per worker thread ring; rounded up to a power of two. */
        uint32_t workerSlots = 4 * 1024;
        /** Slots per external thread ring; rounded up to a power of two. */
        uint32_t externalSlots = 4 * 1024;
        /** Buffers reserved for scheduler threads, indexed by processor number. */
        uint16_t schedulerBuffers = 0;
        /** Buffers reserved for worker threads, indexed by worker number. */
        uint16_t workerBuffers = 0;
        /** Buffers that other threads take on their first event and return at exit. */
        uint16_t externalBuffers = 16;
        /** Initial group mask. */
        uint64_t groups = 0;
        /** Called after each ring is mapped; null for none. */
        TraceMemoryCallback * accountMapped = nullptr;
        /** Called before each ring is unmapped; null for none. */
        TraceMemoryCallback * accountUnmapped = nullptr;
    };

    /** Allocate the buffer pool and set the group mask. Returns 0, ENOMEM, or the errno of a failed mapping. */
    static int initialize(const Options & options, Error * error) noexcept;

    /** Free the buffer pool; every probe and every dump must have finished. */
    static void destroy() noexcept;

    /** Return true when any group in groupMask is enabled. */
    static bool isEnabled(uint64_t groupMask) noexcept;

    /** Return the enabled group mask. */
    static uint64_t getGroups() noexcept;

    /** Enable exactly the groups in groupMask; probes on every thread see the change at their next event. */
    static void setGroups(uint64_t groupMask) noexcept;

    /** Enable the groups in groupMask in addition to the enabled ones. */
    static void enableGroups(uint64_t groupMask) noexcept;

    /** Disable the groups in groupMask, leaving the others as they are. */
    static void disableGroups(uint64_t groupMask) noexcept;

    /** Start a capture: enable exactly groupMask; the readout ignores the records written before this call. */
    static void startCapture(uint64_t groupMask) noexcept;

    /** Stop a capture: disable every group, so the rings keep the capture for a dump. */
    static void stopCapture() noexcept;

    /**
     * Parse a comma-separated list of group names of the registered providers (case-insensitive), "all", or masks
     * in C notation ("fiber,width,0x100000000") into groupMask. EINVAL names an unknown group or a bad number.
     */
    static int parseGroups(std::string_view names, uint64_t * groupMask, Error * error) noexcept;

    /**
     * Turn events on or off inside their enabled groups: a comma-separated list of event names, each "Event" or
     * "Provider.Event", or "all" (case-insensitive). Every event starts on at initialize. The tracer's own
     * ThreadAttach is always recorded. EINVAL names an unknown event, and then nothing changes.
     */
    static int setEvents(std::string_view names, bool enabled, Error * error) noexcept;

    /**
     * Add a provider's schema to the dump and its group names to parseGroups. Callable at any time, before or
     * after initialize; registering a provider again does nothing. EINVAL when its idBase is not a page start, its
     * events overflow the page or it is one of silk's pages 0x0000 and 0xF000, a group bit is out of range (an
     * application uses bits FIRST_APPLICATION_GROUP to 63) or it declares a group twice; EEXIST when its page, a
     * group bit or a group name is taken. Silk's provider and group names are refused even before silk registers.
     */
    static int registerProvider(TraceProvider * provider, Error * error) noexcept;

    /** Write every provider schema and every buffer to fd. Safe while other threads emit events. */
    static int dump(int fd, Error * error) noexcept;

    /** Write the dump to a new file at path, replacing an existing one. */
    static int dump(const char * path, Error * error) noexcept;

    /** Return the number of threads that found no free external buffer; their events are dropped. */
    static uint64_t getMissingBufferCount() noexcept;

private:
    template <uint16_t Id, uint8_t Group, typename Signature>
    friend struct detail::TraceEvent;
    friend class FiberScheduler;
    friend struct TraceThreadSlot;

    //
    // Thread binding (the scheduler and the event writers).
    //

    /**
     * Bind the reserved buffer of a scheduler (index = processor) or worker (index = worker number) thread; without
     * one, the thread takes an external buffer at its first event.
     */
    static void attachThread(detail::TraceThreadKind kind, uint16_t index) noexcept;

    /** Unbind the calling thread's buffer; an external buffer returns to the pool. */
    static void detachThread() noexcept;

    /** Return the calling thread's buffer, binding an external one on first use; null when none is free. */
    static detail::TraceBuffer * getThreadBuffer() noexcept;

    //
    // Helpers.
    //

    /** Bind a free external buffer to the calling thread. */
    static detail::TraceBuffer * attachExternalThread() noexcept;

    /** Make the calling thread, threadId, the owner of buffer; poolLock is held. */
    static void bindBuffer(detail::TraceBuffer * buffer, detail::TraceThreadKind kind, uint16_t processorNumber, int32_t threadId) noexcept;

    /** Register one of silk's own providers, which may use silk's pages and group bits. */
    static int registerSilkProvider(TraceProvider * provider, Error * error) noexcept;

    /** Register a provider; silkProvider allows silk's pages and group bits. */
    static int addProvider(TraceProvider * provider, bool silkProvider, Error * error) noexcept;

    /** Set the mask to (mask & ~clearMask) | setMask atomically with its history entry. */
    static void changeGroups(uint64_t setMask, uint64_t clearMask, bool startsCapture) noexcept;

    /** Add an entry to the history; providerLock is held. */
    static void recordChange(uint64_t cycles, uint64_t groupMask, detail::TraceChangeKind kind, uint16_t eventId) noexcept;

    /**
     * Make every thread see the changes recorded as history entries [first, end), then stamp them published. Called
     * without providerLock, since the fence can take milliseconds.
     */
    static void publishChanges(uint32_t first, uint32_t end) noexcept;

    /**
     * Find the events of one name of a setEvents list, and with apply switch them and record each switch that
     * changes an event; providerLock is held. Return false when the name matches no event.
     */
    static bool switchEvents(std::string_view name, bool enabled, bool apply, uint64_t cycles) noexcept;

    /** Sample the TSC and the two clocks. */
    static void sampleClockAnchor(detail::TraceClockAnchor * anchor) noexcept;

    //
    // State.
    //

    /** The process-wide state. */
    inline static detail::TraceState state;
};

//
// Argument encoding.
//

/**
 * Enumerator names of enum T in the dump, indexed by value from zero. For an enum declared elsewhere, specialize it in
 * namespace silk with a static constexpr NAMES array (or a std::span over an existing table):
 *
 *   template <>
 *   struct silk::TraceEnum<app::Priority>
 *   {
 *       static constexpr const char * NAMES[] = {"LOW", "HIGH"};
 *   };
 *
 * SILK_TRACE_ENUM declares a new enum and provides its names. The names must live as long as the process.
 */
template <typename T>
struct TraceEnum
{
    /** The names SILK_TRACE_ENUM declared for T. */
    static constexpr const auto & NAMES = silkTraceEnumNames(T{});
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

/** A processor number as a trace argument; the readout prints kInvalidProcessorNumber as none. */
struct TraceProcessor
{
    /** Wrap a processor number; implicit, so probes pass a uint16_t. */
    constexpr TraceProcessor(uint16_t number) noexcept;

    /** The processor number. */
    uint16_t number = kInvalidProcessorNumber;
};

namespace detail
{

/** True when no name has an explicit value ("A = 1"), which SILK_TRACE_ENUM cannot index. */
template <size_t N>
constexpr bool areTraceEnumNamesPlain(const char * const (&names)[N]) noexcept
{
    for (const char * name : names)
    {
        for (const char * c = name; *c; ++c)
        {
            if (*c == '=')
            {
                return false;
            }
        }
    }
    return true;
}

/** Encodes a trace argument of type T into at most 64 bits; the set of argument types is closed. */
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
    static uint64_t encode(T value) noexcept;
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
    static uint64_t encode(bool value) noexcept;
};

/** Enums with names from TraceEnum. */
template <typename T>
struct TraceArg<T, std::enable_if_t<std::is_enum_v<T>>>
{
    static_assert(
        std::size(TraceEnum<T>::NAMES) > 0 && std::size(TraceEnum<T>::NAMES) <= 255, "a trace enum has 1 to 255 enumerator names");

    /** Bits the value takes in the record. */
    static constexpr uint8_t BITS = sizeof(T) * 8;
    /** How the readout decodes the value. */
    static constexpr TraceArgType TYPE = TraceArgType::ENUM;
    /** Enumerator names, indexed by value. */
    static constexpr const char * const * ENUM_NAMES = std::data(TraceEnum<T>::NAMES);
    /** Number of ENUM_NAMES. */
    static constexpr uint8_t ENUM_COUNT = std::size(TraceEnum<T>::NAMES);

    /** Return the underlying value. */
    static uint64_t encode(T value) noexcept;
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
    static uint64_t encode(T * value) noexcept;
};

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
    static uint64_t encode(TraceText text) noexcept;
};

/** Processor numbers. */
template <>
struct TraceArg<TraceProcessor>
{
    /** Bits the value takes in the record. */
    static constexpr uint8_t BITS = 16;
    /** How the readout decodes the value. */
    static constexpr TraceArgType TYPE = TraceArgType::PROCESSOR;
    /** Enumerator names; none. */
    static constexpr const char * const * ENUM_NAMES = nullptr;
    /** Number of ENUM_NAMES. */
    static constexpr uint8_t ENUM_COUNT = 0;

    /** Return the number. */
    static uint64_t encode(TraceProcessor processor) noexcept;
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
    /** Encode each argument into its lane. */
    template <size_t... I>
    static void pack(std::index_sequence<I...>, uint64_t * lanes, Args... args) noexcept;

    /** Fill infos for each argument. */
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

} // namespace detail


//
// Inline definitions.
//

inline bool Tracer::isEnabled(uint64_t groupMask) noexcept
{
    if constexpr (!COMPILED)
    {
        return false;
    }
    return state.groupMask.load(std::memory_order_relaxed) & groupMask;
}

inline uint64_t Tracer::getGroups() noexcept
{
    return state.groupMask.load(std::memory_order_relaxed);
}

inline uint64_t Tracer::getMissingBufferCount() noexcept
{
    return state.missingBufferCount.load(std::memory_order_relaxed);
}

constexpr TraceProcessor::TraceProcessor(uint16_t number) noexcept
    : number(number)
{
}

namespace detail
{

inline void TraceBuffer::write(uint64_t cycles, uint16_t eventId, const uint64_t * lanes, uint32_t slotCount) noexcept
{
    uint64_t index = writeIndex.load(std::memory_order_relaxed);
    uint64_t endIndex = index + slotCount;
    uint64_t cpu = getCurrentProcessor();
    uint64_t header = eventId | (cpu << 16) | (lanes[0] << 32);

    // Claim before overwriting: a reader that sees any word of this record after its acquire fence also sees the
    // claim, and drops the overwritten slots.
    claimIndex.store(endIndex, std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_release);

    uint64_t * slot = &words[(index & slotMask) * SLOT_WORDS];
    std::atomic_ref<uint64_t>(slot[0]).store(cycles, std::memory_order_relaxed);
    std::atomic_ref<uint64_t>(slot[1]).store(header, std::memory_order_relaxed);
    std::atomic_ref<uint64_t>(slot[2]).store(lanes[1], std::memory_order_relaxed);
    std::atomic_ref<uint64_t>(slot[3]).store(lanes[2], std::memory_order_relaxed);

    if (slotCount == 2)
    {
        slot = &words[((index + 1) & slotMask) * SLOT_WORDS];
        std::atomic_ref<uint64_t>(slot[0]).store(lanes[3], std::memory_order_relaxed);
        std::atomic_ref<uint64_t>(slot[1]).store(CONTINUATION_ID, std::memory_order_relaxed);
        std::atomic_ref<uint64_t>(slot[2]).store(lanes[4], std::memory_order_relaxed);
        std::atomic_ref<uint64_t>(slot[3]).store(lanes[5], std::memory_order_relaxed);
    }

    writeIndex.store(endIndex, std::memory_order_release);
}

template <typename T>
uint64_t TraceArg<T, std::enable_if_t<std::is_integral_v<T> && !std::is_same_v<T, bool>>>::encode(T value) noexcept
{
    return static_cast<std::make_unsigned_t<T>>(value);
}

inline uint64_t TraceArg<bool>::encode(bool value) noexcept
{
    return value;
}

template <typename T>
uint64_t TraceArg<T, std::enable_if_t<std::is_enum_v<T>>>::encode(T value) noexcept
{
    return static_cast<std::make_unsigned_t<std::underlying_type_t<T>>>(value);
}

template <typename T>
uint64_t TraceArg<T *>::encode(T * value) noexcept
{
    return reinterpret_cast<uintptr_t>(value);
}

inline uint64_t TraceArg<TraceText>::encode(TraceText text) noexcept
{
    return text.chars;
}

inline uint64_t TraceArg<TraceProcessor>::encode(TraceProcessor processor) noexcept
{
    return processor.number;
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

} // namespace detail

} // namespace silk

/**
 * Declare an enum usable as a trace argument; the readout prints its enumerator names. The enumerators take no
 * explicit values. For an enum declared elsewhere, specialize silk::TraceEnum instead.
 *
 *   SILK_TRACE_ENUM(EnqueueKind, LOCAL, MIGRATE)
 */
#define SILK_TRACE_ENUM(name, ...) \
    enum class name : uint8_t \
    { \
        __VA_ARGS__ \
    }; \
    inline constexpr const char * name##TraceNames[] = {SILK_TRACE_ENUM_NAMES(__VA_ARGS__)}; \
    static_assert(silk::detail::areTraceEnumNamesPlain(name##TraceNames), "SILK_TRACE_ENUM takes enumerators without values"); \
    constexpr const auto & silkTraceEnumNames(name) noexcept \
    { \
        return name##TraceNames; \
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
#define SILK_TRACE_DESCRIBE_GROUP(name, bit) silk::detail::TraceGroupInfo{#name, bit},
#define SILK_TRACE_EVENT_INDEX(name, group, types, names) name##Index,
#define SILK_TRACE_SIGNATURE(...) void(__VA_ARGS__)
#define SILK_TRACE_NAME_ARRAY(...) {__VA_ARGS__ __VA_OPT__(, ) nullptr}
#define SILK_TRACE_DECLARE_EVENT(name, group, types, names) \
    using name##Event = silk::detail::TraceEvent<ID_BASE + name##Index, group, SILK_TRACE_SIGNATURE types>; \
    struct name : name##Event \
    { \
        static constexpr const char * NAMES[] = SILK_TRACE_NAME_ARRAY names; \
        static_assert(sizeof(NAMES) / sizeof(NAMES[0]) == ARG_COUNT + 1, "trace event names and types differ in count"); \
        static constexpr silk::detail::TraceArgTable<name##Event, ARG_COUNT> ARGS{NAMES}; \
        static bool isEventEnabled() noexcept \
        { \
            return !((disabledEvents[name##Index / 64].load(std::memory_order_relaxed) >> (name##Index % 64)) & 1); \
        } \
    };
#define SILK_TRACE_DESCRIBE_EVENT(name, group, types, names) \
    silk::detail::TraceEventInfo{#name, name::ARGS.args, name::ID, name::GROUP, name::ARG_COUNT, name::LAYOUT.slotCount},

/**
 * Declare a trace provider in a namespace of its own: an event-id page, groups and events. Each event line is
 * EVENT(Name, group, (argument types), ("argument names")) and each group line GROUP(name, bit); an event without
 * arguments takes (), ().
 *
 *   #define MY_GROUPS(GROUP) GROUP(REQUEST, 32)
 *   #define MY_EVENTS(EVENT) \
 *       EVENT(RequestStart, REQUEST, (uint64_t, uint32_t), ("request", "size"))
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
    inline std::atomic<uint64_t> disabledEvents[EVENT_COUNT / 64 + 1]{}; \
    eventList(SILK_TRACE_DECLARE_EVENT) inline constexpr silk::detail::TraceEventInfo events[] = {eventList(SILK_TRACE_DESCRIBE_EVENT)}; \
    inline constexpr silk::detail::TraceGroupInfo groups[] = {groupList(SILK_TRACE_DESCRIBE_GROUP)}; \
    inline silk::TraceProvider provider{ \
        #name, events, groups, disabledEvents, ID_BASE, EVENT_COUNT, static_cast<uint8_t>(sizeof(groups) / sizeof(groups[0])), nullptr}; \
    }

#if defined(SILK_TRACE_DISABLED)
// Every probe compiles to nothing; the arguments stay type-checked and referenced but are never evaluated.
#    define SILK_TRACE_IS_ENABLED(provider, event) false
#    define SILK_TRACE_WRITE(cycles, provider, event, ...) \
        do \
        { \
            if constexpr (false) \
            { \
                provider::event::write((cycles)__VA_OPT__(, ) __VA_ARGS__); \
            } \
        } while (0)
#else
/** True when the group of event is enabled and the event is not turned off. */
#    define SILK_TRACE_IS_ENABLED(provider, event) \
        (silk::Tracer::isEnabled(provider::event::GROUP_MASK) && provider::event::isEventEnabled())
/** Write event unconditionally, at cycles; for a probe that tested SILK_TRACE_IS_ENABLED itself. */
#    define SILK_TRACE_WRITE(cycles, provider, event, ...) provider::event::write((cycles)__VA_OPT__(, ) __VA_ARGS__)
#endif

/** Emit event of provider with the given arguments when it is enabled; the arguments are evaluated only then. */
#define SILK_TRACE(provider, event, ...) \
    do \
    { \
        if (SILK_TRACE_IS_ENABLED(provider, event)) [[unlikely]] \
        { \
            SILK_TRACE_WRITE(silk::Tsc::getCycles(), provider, event __VA_OPT__(, ) __VA_ARGS__); \
        } \
    } while (0)

/** SILK_TRACE with a TSC value the caller already read. */
#define SILK_TRACE_AT(cycles, provider, event, ...) \
    do \
    { \
        if (SILK_TRACE_IS_ENABLED(provider, event)) [[unlikely]] \
        { \
            SILK_TRACE_WRITE(cycles, provider, event __VA_OPT__(, ) __VA_ARGS__); \
        } \
    } while (0)
