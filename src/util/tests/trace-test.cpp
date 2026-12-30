#include <silk/util/trace.h>

#include "trace-reader.h"

#include <silk/util/error.h>

#include <gtest/gtest.h>

#include <atomic>
#include <cstring>
#include <map>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#include <fcntl.h>
#include <unistd.h>

#include <linux/membarrier.h>
#include <sys/mman.h>
#include <sys/syscall.h>

namespace traceapp
{

/** An enum declared without SILK_TRACE_ENUM, as an application's own type. */
enum class Shape : uint8_t
{
    ROUND,
    SQUARE,
};

} // namespace traceapp

/** The names of the application's enum in the dump. */
template <>
struct silk::TraceEnum<traceapp::Shape>
{
    /** Enumerator names, indexed by value. */
    static constexpr const char * NAMES[] = {"ROUND", "SQUARE"};
};

namespace silk
{

SILK_TRACE_ENUM(TraceTestColor, RED, GREEN, BLUE)

// clang-format off
#define TRACE_TEST_GROUPS(GROUP) \
    GROUP(ALPHA, 40) \
    GROUP(BETA, 41)

#define TRACE_TEST_EVENTS(EVENT) \
    EVENT(Empty,    ALPHA, (), ()) \
    EVENT(Small,    ALPHA, (uint16_t, uint16_t, uint64_t), ("left", "right", "value")) \
    EVENT(Sequence, BETA,  (uint64_t), ("sequence")) \
    EVENT(Wide,     BETA,  (uint16_t, uint16_t, uint64_t, uint64_t, uint64_t, uint32_t, uint32_t, TraceTestColor), \
                       ("index", "width", "first", "second", "third", "fourth", "fifth", "color"))
// clang-format on

SILK_TRACE_DECLARE_PROVIDER(TraceTest, 0x1000, TRACE_TEST_GROUPS, TRACE_TEST_EVENTS)

// An event whose argument is an enum named through TraceEnum.
#define TRACE_SHAPE_GROUPS(GROUP) GROUP(SHAPE, 46)
#define TRACE_SHAPE_EVENTS(EVENT) EVENT(Shaped, SHAPE, (traceapp::Shape), ("shape"))
SILK_TRACE_DECLARE_PROVIDER(TraceShape, 0x7000, TRACE_SHAPE_GROUPS, TRACE_SHAPE_EVENTS)

// Providers that clash with TraceTest: the same id page, a page that does not start on a page boundary, and a
// group name that differs only in case.
#define TRACE_CLASH_GROUPS(GROUP) GROUP(GAMMA, 42)
#define TRACE_CLASH_EVENTS(EVENT) EVENT(Clash, GAMMA, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceClash, 0x1000, TRACE_CLASH_GROUPS, TRACE_CLASH_EVENTS)
SILK_TRACE_DECLARE_PROVIDER(TraceMisaligned, 0x1800, TRACE_CLASH_GROUPS, TRACE_CLASH_EVENTS)
// An application provider on a silk group bit, and one that declares a group twice.
#define TRACE_LOW_BIT_GROUPS(GROUP) GROUP(LOWBIT, 7)
#define TRACE_LOW_BIT_EVENTS(EVENT) EVENT(LowBit, LOWBIT, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceLowBit, 0x5000, TRACE_LOW_BIT_GROUPS, TRACE_LOW_BIT_EVENTS)
#define TRACE_TWICE_GROUPS(GROUP) GROUP(TWICE, 50) GROUP(twice, 51)
#define TRACE_TWICE_EVENTS(EVENT) EVENT(Twice, TWICE, (), ()) EVENT(TwiceAgain, twice, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceTwice, 0x6000, TRACE_TWICE_GROUPS, TRACE_TWICE_EVENTS)
#define TRACE_NAME_CLASH_GROUPS(GROUP) GROUP(alpha, 43)
#define TRACE_NAME_CLASH_EVENTS(EVENT) EVENT(NameClash, alpha, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceNameClash, 0x4000, TRACE_NAME_CLASH_GROUPS, TRACE_NAME_CLASH_EVENTS)
// Providers with names the dump schema cannot carry, an event on a group the provider does not declare, a group
// named all, and a second provider named TraceTest.
#define TRACE_BAD_ARG_GROUPS(GROUP) GROUP(BADARG, 47)
#define TRACE_BAD_ARG_EVENTS(EVENT) EVENT(BadArg, BADARG, (uint32_t), ("request id"))
SILK_TRACE_DECLARE_PROVIDER(TraceBadArg, 0x8000, TRACE_BAD_ARG_GROUPS, TRACE_BAD_ARG_EVENTS)
#define TRACE_STRAY_GROUPS(GROUP) GROUP(STRAY, 48)
#define TRACE_STRAY_EVENTS(EVENT) EVENT(Declared, STRAY, (), ()) EVENT(Stray, 49, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceStray, 0x9000, TRACE_STRAY_GROUPS, TRACE_STRAY_EVENTS)
#define TRACE_ALL_GROUPS(GROUP) GROUP(all, 50)
#define TRACE_ALL_EVENTS(EVENT) EVENT(Everything, all, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceAllGroup, 0xA000, TRACE_ALL_GROUPS, TRACE_ALL_EVENTS)
namespace other
{
#define TRACE_SAME_NAME_GROUPS(GROUP) GROUP(SAMENAME, 51)
#define TRACE_SAME_NAME_EVENTS(EVENT) EVENT(SameName, SAMENAME, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceTest, 0xB000, TRACE_SAME_NAME_GROUPS, TRACE_SAME_NAME_EVENTS)
} // namespace other

// Application providers that take silk's provider or group names on application pages and bits.
#define TRACE_SILK_NAME_GROUPS(GROUP) GROUP(SILKNAME, 52)
#define TRACE_SILK_NAME_EVENTS(EVENT) EVENT(SilkName, SILKNAME, (), ())
namespace impostor
{
SILK_TRACE_DECLARE_PROVIDER(Scheduler, 0xC000, TRACE_SILK_NAME_GROUPS, TRACE_SILK_NAME_EVENTS)
} // namespace impostor
#define TRACE_FIBER_GROUP_GROUPS(GROUP) GROUP(fiber, 53)
#define TRACE_FIBER_GROUP_EVENTS(EVENT) EVENT(FiberGroup, fiber, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceFiberGroup, 0xD000, TRACE_FIBER_GROUP_GROUPS, TRACE_FIBER_GROUP_EVENTS)

// Application providers on silk's pages: refused whatever their name.
#define TRACE_SILK_PAGE_GROUPS(GROUP) GROUP(SILKPAGE, 44)
#define TRACE_SILK_PAGE_EVENTS(EVENT) EVENT(SilkPage, SILKPAGE, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceSchedulerPage, 0x0000, TRACE_SILK_PAGE_GROUPS, TRACE_SILK_PAGE_EVENTS)
SILK_TRACE_DECLARE_PROVIDER(TraceTracerPage, 0xF000, TRACE_SILK_PAGE_GROUPS, TRACE_SILK_PAGE_EVENTS)

static constexpr uint64_t ALL_TEST_GROUPS = TraceTest::Empty::GROUP_MASK | TraceTest::Sequence::GROUP_MASK;

class TraceTestFixture : public ::testing::Test
{
protected:
    void TearDown() override;

    void start(uint32_t slots, uint16_t externalBuffers, uint64_t groups);
    TestDump dump();
};

void TraceTestFixture::TearDown()
{
    Tracer::destroy();
}

void TraceTestFixture::start(uint32_t slots, uint16_t externalBuffers, uint64_t groups)
{
    Tracer::Options options;
    options.externalSlots = slots;
    options.externalBuffers = externalBuffers;
    options.groups = groups;
    Error error;
    int r = Tracer::initialize(options, &error);
    ASSERT_EQ(r, 0);

    r = Tracer::registerProvider(&TraceTest::provider, &error);
    ASSERT_EQ(r, 0);
}

TestDump TraceTestFixture::dump()
{
    return dumpTrace();
}

TEST(TraceLayout, PacksSmallArgumentsIntoTheHeaderLane)
{
    ASSERT_EQ(TraceTest::Small::LAYOUT.slotCount, 1);
    ASSERT_EQ(TraceTest::Small::LAYOUT.placements[0].lane, 0);
    ASSERT_EQ(TraceTest::Small::LAYOUT.placements[0].shift, 0);
    ASSERT_EQ(TraceTest::Small::LAYOUT.placements[1].lane, 0);
    ASSERT_EQ(TraceTest::Small::LAYOUT.placements[1].shift, 16);
    ASSERT_EQ(TraceTest::Small::LAYOUT.placements[2].lane, 1);
}

TEST(TraceLayout, SpillsIntoTheContinuationSlot)
{
    ASSERT_EQ(TraceTest::Wide::LAYOUT.slotCount, 2);
    ASSERT_EQ(TraceTest::Wide::LAYOUT.placements[2].lane, 1);
    ASSERT_EQ(TraceTest::Wide::LAYOUT.placements[3].lane, 2);
    ASSERT_EQ(TraceTest::Wide::LAYOUT.placements[4].lane, 3);
    ASSERT_EQ(TraceTest::Wide::LAYOUT.placements[5].lane, 4);
    ASSERT_EQ(TraceTest::Wide::LAYOUT.placements[6].lane, 4);
    ASSERT_EQ(TraceTest::Wide::LAYOUT.placements[6].shift, 32);
    ASSERT_EQ(TraceTest::Wide::LAYOUT.placements[7].lane, 5);
}

TEST(TraceLayout, PacksTextEightCharactersPerPart)
{
    TraceText first = makeTraceText("transfer-fiber-1", 0);
    TraceText second = makeTraceText("transfer-fiber-1", 1);
    TraceText third = makeTraceText("transfer-fiber-1", 2);
    char decoded[17] = {};
    memcpy(decoded, &first.chars, 8);
    memcpy(decoded + 8, &second.chars, 8);
    ASSERT_STREQ(decoded, "transfer-fiber-1");
    ASSERT_EQ(third.chars, 0u);
    ASSERT_EQ(makeTraceText("ab", 0).chars, uint64_t('a') | uint64_t('b') << 8);
}

TEST(TraceLayout, DescribesArguments)
{
    const detail::TraceArgInfo & color = TraceTest::Wide::ARGS.args[7];
    ASSERT_STREQ(color.name, "color");
    ASSERT_EQ(color.type, detail::TraceArgType::ENUM);
    ASSERT_EQ(color.enumCount, 3);
    ASSERT_STREQ(color.enumNames[2], "BLUE");
    ASSERT_EQ(TraceTest::Wide::ID, 0x1003);
    ASSERT_EQ(TraceTest::Empty::ARG_COUNT, 0u);
}

TEST_F(TraceTestFixture, RecordsEnabledGroupsOnly)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(1024, 4, TraceTest::Small::GROUP_MASK);

    SILK_TRACE(TraceTest, Small, 7, 9, 123456789);
    SILK_TRACE(TraceTest, Sequence, 1);
    SILK_TRACE(TraceTest, Empty);

    Tracer::setGroups(ALL_TEST_GROUPS);
    SILK_TRACE(TraceTest, Sequence, 2);

    TestDump result = dump();
    const TestBuffer * buffer = findThreadBuffer(result, getThreadId());
    ASSERT_TRUE(buffer);
    ASSERT_EQ(buffer->kind, detail::TraceThreadKind::EXTERNAL);

    // ThreadAttach, Small, Empty, Sequence(2).
    ASSERT_EQ(buffer->records.size(), 4u);
    ASSERT_EQ(buffer->records[1].eventId, TraceTest::Small::ID);
    ASSERT_EQ(buffer->records[1].lanes[0], 7u | (9u << 16));
    ASSERT_EQ(buffer->records[1].lanes[1], 123456789u);
    ASSERT_EQ(buffer->records[2].eventId, TraceTest::Empty::ID);
    ASSERT_EQ(buffer->records[3].eventId, TraceTest::Sequence::ID);
    ASSERT_EQ(buffer->records[3].lanes[1], 2u);
    ASSERT_LE(buffer->records[1].cycles, buffer->records[3].cycles);
    ASSERT_NE(result.schema.find("arg color 3 5 0 8 RED,GREEN,BLUE"), std::string::npos);
}

TEST_F(TraceTestFixture, NamesAnExistingEnum)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(16, 1, TraceShape::Shaped::GROUP_MASK);
    Error error;
    int r = Tracer::registerProvider(&TraceShape::provider, &error);
    ASSERT_EQ(r, 0);

    SILK_TRACE(TraceShape, Shaped, traceapp::Shape::SQUARE);

    TestDump result = dump();
    const TestBuffer * buffer = findThreadBuffer(result, getThreadId());
    ASSERT_TRUE(buffer);
    ASSERT_EQ(buffer->records.size(), 2u);
    ASSERT_EQ(buffer->records[1].eventId, TraceShape::Shaped::ID);
    ASSERT_EQ(buffer->records[1].lanes[0], 1u);
    ASSERT_NE(result.schema.find("arg shape 3 0 0 8 ROUND,SQUARE"), std::string::npos);
}

TEST_F(TraceTestFixture, WrapKeepsTheNewestRecords)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(16, 4, ALL_TEST_GROUPS);

    for (uint64_t i = 0; i < 100; ++i)
    {
        SILK_TRACE(TraceTest, Sequence, i);
        SILK_TRACE(TraceTest, Wide, 1, 2, 3, 4, 5, 6, 7, TraceTestColor::GREEN);
    }

    TestDump result = dump();
    const TestBuffer * buffer = findThreadBuffer(result, getThreadId());
    ASSERT_TRUE(buffer);
    ASSERT_GE(buffer->records.size(), 4u);
    ASSERT_EQ(buffer->records.back().eventId, TraceTest::Wide::ID);
    ASSERT_EQ(buffer->records.back().lanes[5], uint64_t(TraceTestColor::GREEN));
    ASSERT_EQ(buffer->records.back().lanes[4], 6u | (uint64_t(7) << 32));

    // Sequence and Wide alternate: 3 slots per pair, the newest pair is i = 99.
    uint64_t expected = 99;
    for (size_t i = buffer->records.size(); i-- > 0;)
    {
        if (buffer->records[i].eventId == TraceTest::Sequence::ID)
        {
            ASSERT_EQ(buffer->records[i].lanes[1], expected);
            --expected;
        }
    }
    ASSERT_LT(expected, 99u);
}

TEST_F(TraceTestFixture, ExitedThreadReturnsItsBuffer)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(256, 1, ALL_TEST_GROUPS);

    int32_t firstThreadId = 0;
    std::thread first(
        [&]
        {
            firstThreadId = getThreadId();
            SILK_TRACE(TraceTest, Sequence, 1);
        });
    first.join();

    int32_t secondThreadId = 0;
    std::thread second(
        [&]
        {
            secondThreadId = getThreadId();
            SILK_TRACE(TraceTest, Sequence, 2);
        });
    second.join();

    // This thread takes the buffer back, so a fourth thread finds none.
    SILK_TRACE(TraceTest, Sequence, 3);
    std::thread fourth([] { SILK_TRACE(TraceTest, Sequence, 4); });
    fourth.join();
    ASSERT_EQ(Tracer::getMissingBufferCount(), 1u);

    TestDump result = dump();
    ASSERT_EQ(result.buffers.size(), 1u);
    const TestBuffer & buffer = result.buffers[0];
    ASSERT_EQ(buffer.kind, detail::TraceThreadKind::EXTERNAL);
    ASSERT_EQ(buffer.threadId, getThreadId());
    ASSERT_EQ(buffer.records.size(), 6u);
    int32_t owners[] = {firstThreadId, secondThreadId, getThreadId()};
    for (uint32_t i = 0; i < 3; ++i)
    {
        ASSERT_EQ(buffer.records[2 * i].eventId, 0xF000);
        ASSERT_EQ(int32_t(buffer.records[2 * i].lanes[0] & 0xFFFFFFFF), owners[i]);
        ASSERT_EQ(buffer.records[2 * i + 1].lanes[1], i + 1);
    }
}

/** A thread-local object whose destructor emits an event after the tracer's exit cleanup. */
struct TraceLateWriter
{
    /** Emit an event at thread exit. */
    ~TraceLateWriter() noexcept;
};

TraceLateWriter::~TraceLateWriter() noexcept
{
    SILK_TRACE(TraceTest, Sequence, 2);
}

TEST_F(TraceTestFixture, ThreadExitDropsLaterEvents)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(16, 1, ALL_TEST_GROUPS);

    std::thread writer(
        []
        {
            // Constructed before the first probe, so it is destroyed after the cleanup that returns the ring.
            static thread_local TraceLateWriter lateWriter;
            SILK_UNUSED(lateWriter);
            SILK_TRACE(TraceTest, Sequence, 1);
        });
    writer.join();

    // The ring went back to the pool and stayed there: this thread takes it.
    SILK_TRACE(TraceTest, Sequence, 3);
    ASSERT_EQ(Tracer::getMissingBufferCount(), 0u);
    TestDump result = dump();
    const TestBuffer * buffer = findThreadBuffer(result, getThreadId());
    ASSERT_TRUE(buffer);
}

TEST_F(TraceTestFixture, ExitedThreadStaysTheOwnerOfItsBuffer)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(16, 1, ALL_TEST_GROUPS);

    // The thread wraps its ring, so its ThreadAttach is gone, and exits before the dump.
    int32_t writerThreadId = 0;
    std::thread writer(
        [&]
        {
            writerThreadId = getThreadId();
            for (uint64_t sequence = 0; sequence < 64; ++sequence)
            {
                SILK_TRACE(TraceTest, Sequence, sequence);
            }
        });
    writer.join();

    TestDump result = dump();
    ASSERT_EQ(result.buffers.size(), 1u);
    ASSERT_EQ(result.buffers[0].threadId, writerThreadId);
    ASSERT_EQ(result.buffers[0].kind, detail::TraceThreadKind::EXTERNAL);
    ASSERT_EQ(result.buffers[0].records.size(), 16u);
}

TEST_F(TraceTestFixture, SnapshotWhileWriting)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(64, 2, ALL_TEST_GROUPS);

    std::atomic<bool> stop{};
    std::atomic<bool> started{};
    std::atomic<bool> pauseRequested{};
    std::atomic<bool> paused{};
    int32_t writerThreadId = 0;
    std::thread writer(
        [&]
        {
            writerThreadId = getThreadId();
            uint64_t sequence = 0;
            for (; !stop.load(std::memory_order_relaxed); ++sequence)
            {
                if (pauseRequested.load(std::memory_order_acquire))
                {
                    paused.store(true, std::memory_order_release);
                    while (pauseRequested.load(std::memory_order_acquire))
                    {
                        cpuPause();
                    }
                    paused.store(false, std::memory_order_release);
                }

                SILK_TRACE(TraceTest, Sequence, sequence);
                // Every field of a two-slot record carries the sequence: a torn copy shows mixed values.
                uint32_t low = uint32_t(sequence);
                SILK_TRACE(TraceTest, Wide, 1, 2, sequence, sequence, sequence, low, low, TraceTestColor::BLUE);
                if (sequence == 1000)
                {
                    started.store(true, std::memory_order_release);
                }
            }
        });

    while (!started.load(std::memory_order_acquire))
    {
        cpuPause();
    }

    // Most copies race the writer, which may overwrite the whole ring during a copy; every tenth copy is taken
    // with the writer paused, so it must keep two-slot records.
    uint64_t pausedWideRecords = 0;
    for (uint32_t i = 0; i < 200; ++i)
    {
        bool pause = i % 10 == 0;
        if (pause)
        {
            pauseRequested.store(true, std::memory_order_release);
            while (!paused.load(std::memory_order_acquire))
            {
                cpuPause();
            }
        }

        TestDump result = dump();
        if (pause)
        {
            pauseRequested.store(false, std::memory_order_release);
        }
        const TestBuffer * buffer = findThreadBuffer(result, writerThreadId);
        ASSERT_TRUE(buffer);
        ASSERT_EQ(buffer->badRecords, 0u);
        for (const TestRecord & record : buffer->records)
        {
            pausedWideRecords += pause && record.eventId == TraceTest::Wide::ID;
        }
        uint64_t previousSequence = UINT64_MAX;
        for (const TestRecord & record : buffer->records)
        {
            if (record.eventId == TraceTest::Wide::ID)
            {
                ASSERT_EQ(record.lanes[2], record.lanes[1]);
                ASSERT_EQ(record.lanes[3], record.lanes[1]);
                ASSERT_EQ(record.lanes[4], (record.lanes[1] & 0xFFFFFFFF) | ((record.lanes[1] & 0xFFFFFFFF) << 32));
                ASSERT_EQ(record.lanes[5], uint64_t(TraceTestColor::BLUE));
                continue;
            }

            ASSERT_EQ(record.eventId, TraceTest::Sequence::ID);
            if (previousSequence != UINT64_MAX)
            {
                ASSERT_EQ(record.lanes[1], previousSequence + 1);
            }
            previousSequence = record.lanes[1];
        }
    }

    stop.store(true, std::memory_order_relaxed);
    writer.join();

    // The checks above ran on retained two-slot records, not only on empty copies: a paused ring of 64 slots keeps
    // at least 20 records of each kind.
    ASSERT_GE(pausedWideRecords, 20u * 20u);
}

TEST_F(TraceTestFixture, RegisterProviderRejectsATakenPage)
{
    start(16, 1, 0);

    Error error;
    int r = Tracer::registerProvider(&TraceClash::provider, &error);
    ASSERT_EQ(r, EEXIST);

    Error misalignedError;
    r = Tracer::registerProvider(&TraceMisaligned::provider, &misalignedError);
    ASSERT_EQ(r, EINVAL);

    Error nameError;
    r = Tracer::registerProvider(&TraceNameClash::provider, &nameError);
    ASSERT_EQ(r, EEXIST);

    Error lowBitError;
    r = Tracer::registerProvider(&TraceLowBit::provider, &lowBitError);
    ASSERT_EQ(r, EINVAL);

    Error twiceError;
    r = Tracer::registerProvider(&TraceTwice::provider, &twiceError);
    ASSERT_EQ(r, EINVAL);

    Error schedulerPageError;
    r = Tracer::registerProvider(&TraceSchedulerPage::provider, &schedulerPageError);
    ASSERT_EQ(r, EINVAL);
    Error tracerPageError;
    r = Tracer::registerProvider(&TraceTracerPage::provider, &tracerPageError);
    ASSERT_EQ(r, EINVAL);

    Error badArgError;
    r = Tracer::registerProvider(&TraceBadArg::provider, &badArgError);
    ASSERT_EQ(r, EINVAL);
    Error strayError;
    r = Tracer::registerProvider(&TraceStray::provider, &strayError);
    ASSERT_EQ(r, EINVAL);
    Error allError;
    r = Tracer::registerProvider(&TraceAllGroup::provider, &allError);
    ASSERT_EQ(r, EINVAL);
    Error sameNameError;
    r = Tracer::registerProvider(&other::TraceTest::provider, &sameNameError);
    ASSERT_EQ(r, EEXIST);

    // Silk's names are refused even before silk's providers register.
    Error silkNameError;
    r = Tracer::registerProvider(&impostor::Scheduler::provider, &silkNameError);
    ASSERT_EQ(r, EINVAL);
    Error silkGroupError;
    r = Tracer::registerProvider(&TraceFiberGroup::provider, &silkGroupError);
    ASSERT_EQ(r, EINVAL);

    // Registering the same provider again does nothing.
    r = Tracer::registerProvider(&TraceTest::provider, &error);
    ASSERT_EQ(r, 0);
}

// clang-format off
#define TRACE_EARLY_GROUPS(GROUP) GROUP(EARLY, 45)
#define TRACE_EARLY_EVENTS(EVENT) EVENT(EarlyEvent, EARLY, (uint32_t), ("value"))
// clang-format on
SILK_TRACE_DECLARE_PROVIDER(TraceEarly, 0x3000, TRACE_EARLY_GROUPS, TRACE_EARLY_EVENTS)

TEST(TraceProvider, RegistersBeforeInitialize)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif
    Error error;
    int r = Tracer::registerProvider(&TraceEarly::provider, &error);
    ASSERT_EQ(r, 0);

    Tracer::Options options;
    options.externalSlots = 64;
    options.externalBuffers = 1;
    r = Tracer::initialize(options, &error);
    ASSERT_EQ(r, 0);

    uint64_t mask;
    r = Tracer::parseGroups("early", &mask, &error);
    ASSERT_EQ(r, 0);
    Tracer::setGroups(mask);
    SILK_TRACE(TraceEarly, EarlyEvent, 42);

    TestDump result = dumpTrace();
    Tracer::destroy();

    ASSERT_NE(result.schema.find("provider TraceEarly"), std::string::npos);
    const TestBuffer * buffer = findThreadBuffer(result, getThreadId());
    ASSERT_TRUE(buffer);
    ASSERT_EQ(buffer->records.back().eventId, TraceEarly::EarlyEvent::ID);
}

TEST_F(TraceTestFixture, ParsesGroupNames)
{
    start(16, 1, 0);

    Error error;
    uint64_t mask;
    int r = Tracer::parseGroups("alpha,BETA", &mask, &error);
    ASSERT_EQ(r, 0);
    ASSERT_EQ(mask, TraceTest::Empty::GROUP_MASK | TraceTest::Sequence::GROUP_MASK);

    r = Tracer::parseGroups("alpha,0x5", &mask, &error);
    ASSERT_EQ(r, 0);
    ASSERT_EQ(mask, TraceTest::Empty::GROUP_MASK | 0x5);

    r = Tracer::parseGroups("ALL", &mask, &error);
    ASSERT_EQ(r, 0);
    ASSERT_EQ(mask, UINT64_MAX);

    Error unknownError;
    r = Tracer::parseGroups("alpha,nosuchgroup", &mask, &unknownError);
    ASSERT_EQ(r, EINVAL);

    // A mask is digits: strtoull alone would take "-1" as all bits.
    Error negativeError;
    r = Tracer::parseGroups("-1", &mask, &negativeError);
    ASSERT_EQ(r, EINVAL);
    Error spaceError;
    r = Tracer::parseGroups(" 5", &mask, &spaceError);
    ASSERT_EQ(r, EINVAL);
}

TEST_F(TraceTestFixture, SwitchesEventsByProviderAndName)
{
    start(16, 1, 0);

    Error error;
    int r = Tracer::setEvents("ALL", false, &error);
    ASSERT_EQ(r, 0);
    ASSERT_FALSE(TraceTest::Small::isEventEnabled());
    r = Tracer::setEvents("all", true, &error);
    ASSERT_EQ(r, 0);
    ASSERT_TRUE(TraceTest::Small::isEventEnabled());

    // An empty provider or event name around the dot names nothing.
    Error emptyProviderError;
    r = Tracer::setEvents(".Small", false, &emptyProviderError);
    ASSERT_EQ(r, EINVAL);
    Error emptyEventError;
    r = Tracer::setEvents("TraceTest.", false, &emptyEventError);
    ASSERT_EQ(r, EINVAL);
    ASSERT_TRUE(TraceTest::Small::isEventEnabled());
}

TEST(TraceDump, LeavesTheFileAloneWithoutATracer)
{
    char path[] = "/tmp/silk-trace-test-XXXXXX";
    int fd = ::mkstemp(path);
    ASSERT_GE(fd, 0);
    ssize_t written = ::write(fd, "keep", 4);
    ASSERT_EQ(written, 4);
    ::close(fd);

    Error error;
    int r = Tracer::dump(path, &error);
    ASSERT_EQ(r, EINVAL);

    char contents[8] = {};
    fd = ::open(path, O_RDONLY);
    ASSERT_GE(fd, 0);
    ssize_t bytesRead = ::read(fd, contents, sizeof(contents));
    ::close(fd);
    ::unlink(path);
    ASSERT_EQ(bytesRead, 4);
    ASSERT_EQ(std::string_view(contents, 4), "keep");
}

TEST_F(TraceTestFixture, EnablesAndDisablesGroups)
{
    start(16, 1, TraceTest::Empty::GROUP_MASK);

    Tracer::enableGroups(TraceTest::Sequence::GROUP_MASK);
    ASSERT_EQ(Tracer::getGroups(), TraceTest::Empty::GROUP_MASK | TraceTest::Sequence::GROUP_MASK);

    Tracer::disableGroups(TraceTest::Empty::GROUP_MASK);
    ASSERT_EQ(Tracer::getGroups(), TraceTest::Sequence::GROUP_MASK);
}

TEST_F(TraceTestFixture, ExternalThreadExitsAfterDestroy)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif
    start(64, 2, ALL_TEST_GROUPS);

    // The thread takes an external ring, then outlives a destroy and a new initialize before it exits.
    std::atomic<int> step{};
    std::thread thread(
        [&]
        {
            SILK_TRACE(TraceTest, Sequence, 1);
            step.store(1, std::memory_order_release);
            while (step.load(std::memory_order_acquire) != 2)
            {
                cpuPause();
            }
            SILK_TRACE(TraceTest, Sequence, 2);
        });

    while (step.load(std::memory_order_acquire) != 1)
    {
        cpuPause();
    }
    Tracer::destroy();
    start(64, 1, ALL_TEST_GROUPS);
    step.store(2, std::memory_order_release);
    thread.join();

    // The exited thread returned the ring of the new pool; this thread can take it.
    SILK_TRACE(TraceTest, Sequence, 3);
    ASSERT_EQ(Tracer::getMissingBufferCount(), 0u);
    TestDump result = dump();
    const TestBuffer * buffer = findThreadBuffer(result, getThreadId());
    ASSERT_TRUE(buffer);
    ASSERT_EQ(buffer->records.back().lanes[1], 3u);
}

TEST_F(TraceTestFixture, StaleBindingExitsWithoutTouchingTheNewPool)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif
    start(64, 2, ALL_TEST_GROUPS);

    // The thread binds a ring of the first pool and exits after destroy and a new initialize, still holding
    // that binding: its exit must not return the freed ring to the new pool.
    std::atomic<int> step{};
    std::thread thread(
        [&]
        {
            SILK_TRACE(TraceTest, Sequence, 1);
            step.store(1, std::memory_order_release);
            while (step.load(std::memory_order_acquire) != 2)
            {
                cpuPause();
            }
        });

    while (step.load(std::memory_order_acquire) != 1)
    {
        cpuPause();
    }
    Tracer::destroy();
    start(64, 1, ALL_TEST_GROUPS);
    step.store(2, std::memory_order_release);
    thread.join();

    // The new pool has exactly one ring: this thread takes it, the next thread finds none.
    SILK_TRACE(TraceTest, Sequence, 2);
    std::thread other([] { SILK_TRACE(TraceTest, Sequence, 3); });
    other.join();
    ASSERT_EQ(Tracer::getMissingBufferCount(), 1u);
}

TEST_F(TraceTestFixture, TurnsSingleEventsOff)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif
    start(64, 1, ALL_TEST_GROUPS);

    Error error;
    int r = Tracer::setEvents("Sequence,TraceTest.Empty", false, &error);
    ASSERT_EQ(r, 0);
    SILK_TRACE(TraceTest, Sequence, 1);
    SILK_TRACE(TraceTest, Empty);
    SILK_TRACE(TraceTest, Small, 1, 2, 3);

    r = Tracer::setEvents("all", true, &error);
    ASSERT_EQ(r, 0);
    SILK_TRACE(TraceTest, Sequence, 2);

    // A list with an unknown name changes nothing; the tracer's ThreadAttach cannot be switched off.
    Error unknownError;
    r = Tracer::setEvents("Sequence,NoSuchEvent", false, &unknownError);
    ASSERT_EQ(r, EINVAL);
    ASSERT_TRUE(TraceTest::Sequence::isEventEnabled());
    Error attachError;
    r = Tracer::setEvents("Trace.ThreadAttach", false, &attachError);
    ASSERT_EQ(r, EINVAL);

    // Switching an event that is already in that state records nothing.
    r = Tracer::setEvents("Small", false, &error);
    ASSERT_EQ(r, 0);
    r = Tracer::setEvents("Small", false, &error);
    ASSERT_EQ(r, 0);

    TestDump result = dump();
    r = Tracer::setEvents("all", true, &error);
    ASSERT_EQ(r, 0);
    const TestBuffer * buffer = findThreadBuffer(result, getThreadId());
    ASSERT_TRUE(buffer);

    // ThreadAttach, Small, Sequence(2).
    ASSERT_EQ(buffer->records.size(), 3u);
    ASSERT_EQ(buffer->records[1].eventId, TraceTest::Small::ID);
    ASSERT_EQ(buffer->records[2].eventId, TraceTest::Sequence::ID);
    ASSERT_EQ(buffer->records[2].lanes[1], 2u);

    // One history entry per event whose switch changed: list order, then declaration order for all.
    std::vector<std::pair<unsigned, unsigned>> switches;
    for (size_t position = 0; (position = result.schema.find("\nswitch ", position)) != std::string::npos; ++position)
    {
        unsigned long long cycles;
        unsigned eventId;
        unsigned enabled;
        int parsed = sscanf(result.schema.c_str() + position, "\nswitch %llu %u %u", &cycles, &eventId, &enabled);
        ASSERT_EQ(parsed, 3);
        switches.emplace_back(eventId, enabled);
    }
    std::vector<std::pair<unsigned, unsigned>> expected = {
        {TraceTest::Sequence::ID, 0},
        {TraceTest::Empty::ID, 0},
        {TraceTest::Empty::ID, 1},
        {TraceTest::Sequence::ID, 1},
        {TraceTest::Small::ID, 0},
    };
    ASSERT_EQ(switches, expected);
    ASSERT_NE(result.schema.find("\ndisabled " + std::to_string(TraceTest::Small::ID) + "\n"), std::string::npos);
    ASSERT_EQ(result.schema.find("\ndisabled " + std::to_string(TraceTest::Sequence::ID) + "\n"), std::string::npos);
}

TEST_F(TraceTestFixture, DumpsTheMaskHistoryAndTheCapture)
{
    start(64, 1, TraceTest::Small::GROUP_MASK);

    Tracer::enableGroups(TraceTest::Sequence::GROUP_MASK);
    Tracer::startCapture(TraceTest::Sequence::GROUP_MASK);
    Tracer::stopCapture();
    ASSERT_EQ(Tracer::getGroups(), 0u);

    TestDump result = dump();
    std::vector<uint64_t> masks;
    uint64_t captureCycles = 0;
    std::vector<uint64_t> maskCycles;
    size_t position = 0;
    while ((position = result.schema.find("mask ", position)) != std::string::npos)
    {
        unsigned long long cycles;
        unsigned long long mask;
        unsigned long long published;
        int parsed = sscanf(result.schema.c_str() + position, "mask %llu %llu %llu", &cycles, &mask, &published);
        ASSERT_EQ(parsed, 3);

        // The change is published after every thread was fenced, so no earlier than the change itself; zero only
        // where the kernel cannot fence the process.
        long supported = ::syscall(SYS_membarrier, MEMBARRIER_CMD_QUERY, 0, 0);
        if (supported > 0)
        {
            ASSERT_GE(published, cycles);
        }
        else
        {
            ASSERT_EQ(published, 0u);
        }
        maskCycles.push_back(cycles);
        masks.push_back(mask);
        ++position;
    }
    position = result.schema.find("capture ");
    ASSERT_NE(position, std::string::npos);
    unsigned long long cycles;
    int parsed = sscanf(result.schema.c_str() + position, "capture %llu", &cycles);
    ASSERT_EQ(parsed, 1);
    captureCycles = cycles;

    uint64_t small = TraceTest::Small::GROUP_MASK;
    uint64_t sequence = TraceTest::Sequence::GROUP_MASK;
    std::vector<uint64_t> expected = {small, small | sequence, sequence, 0};
    ASSERT_EQ(masks, expected);
    ASSERT_EQ(captureCycles, maskCycles[2]);
}

TEST_F(TraceTestFixture, StartsEveryEventOnAtInitialize)
{
    start(16, 1, 0);
    Error error;
    int r = Tracer::setEvents("Small", false, &error);
    ASSERT_EQ(r, 0);
    ASSERT_FALSE(TraceTest::Small::isEventEnabled());

    Tracer::destroy();
    start(16, 1, 0);
    ASSERT_TRUE(TraceTest::Small::isEventEnabled());
}

TEST_F(TraceTestFixture, DumpsTheLostHistoryAndTheMissingBuffers)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(16, 1, ALL_TEST_GROUPS);

    // This thread takes the only external buffer, so the next thread finds none.
    SILK_TRACE(TraceTest, Empty);
    std::thread other([] { SILK_TRACE(TraceTest, Empty); });
    other.join();

    Error error;
    for (uint32_t i = 0; i <= detail::TraceState::MASK_HISTORY_SIZE; ++i)
    {
        int r = Tracer::setEvents("Small", i % 2 == 1, &error);
        ASSERT_EQ(r, 0);
    }

    TestDump result = dump();
    int r = Tracer::setEvents("all", true, &error);
    ASSERT_EQ(r, 0);
    ASSERT_NE(result.schema.find("\nhistory-truncated\n"), std::string::npos);
    ASSERT_NE(result.schema.find("\nmissing-buffers 1\n"), std::string::npos);
}

TEST_F(TraceTestFixture, KeepsTheGroupMaskOfATruncatedHistory)
{
    start(64, 1, TraceTest::Small::GROUP_MASK);

    // More switches than the history keeps: the dump starts the retained history with the group mask then.
    Error error;
    for (uint32_t i = 0; i < detail::TraceState::MASK_HISTORY_SIZE; ++i)
    {
        int r = Tracer::setEvents("Small", i % 2 == 1, &error);
        ASSERT_EQ(r, 0);
    }

    TestDump result = dump();
    int r = Tracer::setEvents("all", true, &error);
    ASSERT_EQ(r, 0);

    size_t mask = result.schema.find("\nmask ");
    size_t firstSwitch = result.schema.find("\nswitch ");
    ASSERT_NE(mask, std::string::npos);
    ASSERT_NE(firstSwitch, std::string::npos);
    ASSERT_LT(mask, firstSwitch);
    ASSERT_EQ(result.schema.find("\nmask ", mask + 1), std::string::npos);

    unsigned long long maskCycles;
    unsigned long long groups;
    int parsed = sscanf(result.schema.c_str() + mask, "\nmask %llu %llu", &maskCycles, &groups);
    ASSERT_EQ(parsed, 2);
    unsigned long long switchCycles;
    parsed = sscanf(result.schema.c_str() + firstSwitch, "\nswitch %llu", &switchCycles);
    ASSERT_EQ(parsed, 1);
    ASSERT_EQ(groups, TraceTest::Small::GROUP_MASK);
    ASSERT_EQ(maskCycles, switchCycles);
}

TEST(TraceBufferSizes, SizesRingsPerThreadKind)
{
    Tracer::Options options;
    options.schedulerSlots = 64;
    options.workerSlots = 32;
    options.externalSlots = 16;
    options.schedulerBuffers = 1;
    options.workerBuffers = 1;
    options.externalBuffers = 1;
    Error error;
    int r = Tracer::initialize(options, &error);
    ASSERT_EQ(r, 0);

    TestDump result = dumpTrace();
    Tracer::destroy();
    ASSERT_EQ(result.buffers.size(), 3u);
    ASSERT_EQ(result.buffers[0].capacity, 64u);
    ASSERT_EQ(result.buffers[1].capacity, 32u);
    ASSERT_EQ(result.buffers[2].capacity, 16u);
}

TEST_F(TraceTestFixture, RejectsAnOverflowingMask)
{
    start(16, 1, 0);

    Error error;
    uint64_t mask = 7;
    int r = Tracer::parseGroups("0x1ffffffffffffffff", &mask, &error);
    ASSERT_EQ(r, EINVAL);
    ASSERT_EQ(mask, 7u);
}

} // namespace silk
