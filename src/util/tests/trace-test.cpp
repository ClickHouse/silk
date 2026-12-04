#include <silk/util/trace.h>

#include "trace-reader.h"

#include <silk/util/error.h>

#include <gtest/gtest.h>

#include <atomic>
#include <cstring>
#include <map>
#include <string>
#include <thread>
#include <vector>

#include <unistd.h>

#include <sys/mman.h>

namespace silk
{

SILK_TRACE_ENUM(TraceTestColor, RED, GREEN, BLUE)

// clang-format off
#define TRACE_TEST_GROUPS(x) \
    x(ALPHA, 40) \
    x(BETA, 41)

#define TRACE_TEST_EVENTS(x) \
    x(Empty,    ALPHA, (), ()) \
    x(Small,    ALPHA, (uint16_t, uint16_t, uint64_t), ("left", "right", "value")) \
    x(Sequence, BETA,  (uint64_t), ("sequence")) \
    x(Wide,     BETA,  (uint16_t, uint16_t, uint64_t, uint64_t, uint64_t, uint32_t, uint32_t, TraceTestColor), \
                       ("index", "width", "first", "second", "third", "fourth", "fifth", "color"))
// clang-format on

SILK_TRACE_DECLARE_PROVIDER(TraceTest, 0x1000, TRACE_TEST_GROUPS, TRACE_TEST_EVENTS)

// Providers that clash with TraceTest: the same id page, a page that does not start on a page boundary, and a
// group name that differs only in case.
#define TRACE_CLASH_GROUPS(x) x(GAMMA, 42)
#define TRACE_CLASH_EVENTS(x) x(Clash, GAMMA, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceClash, 0x1000, TRACE_CLASH_GROUPS, TRACE_CLASH_EVENTS)
SILK_TRACE_DECLARE_PROVIDER(TraceMisaligned, 0x1800, TRACE_CLASH_GROUPS, TRACE_CLASH_EVENTS)
#define TRACE_NAME_CLASH_GROUPS(x) x(alpha, 43)
#define TRACE_NAME_CLASH_EVENTS(x) x(NameClash, alpha, (), ())
SILK_TRACE_DECLARE_PROVIDER(TraceNameClash, 0x4000, TRACE_NAME_CLASH_GROUPS, TRACE_NAME_CLASH_EVENTS)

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
    const TraceArgInfo & color = TraceTest::Wide::ARGS.args[7];
    ASSERT_STREQ(color.name, "color");
    ASSERT_EQ(color.type, TraceArgType::ENUM);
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
    ASSERT_EQ(buffer->kind, TraceThreadKind::EXTERNAL);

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
    ASSERT_EQ(buffer.kind, TraceThreadKind::EXTERNAL);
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

TEST_F(TraceTestFixture, SnapshotWhileWriting)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    start(64, 2, ALL_TEST_GROUPS);

    std::atomic<bool> stop{};
    std::atomic<bool> started{};
    int32_t writerThreadId = 0;
    std::thread writer(
        [&]
        {
            writerThreadId = getThreadId();
            uint64_t sequence = 0;
            for (; !stop.load(std::memory_order_relaxed); ++sequence)
            {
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

    for (uint32_t i = 0; i < 200; ++i)
    {
        TestDump result = dump();
        const TestBuffer * buffer = findThreadBuffer(result, writerThreadId);
        ASSERT_TRUE(buffer);
        ASSERT_EQ(buffer->badRecords, 0u);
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

    // Registering the same provider again does nothing.
    r = Tracer::registerProvider(&TraceTest::provider, &error);
    ASSERT_EQ(r, 0);
}

// clang-format off
#define TRACE_EARLY_GROUPS(x) x(EARLY, 45)
#define TRACE_EARLY_EVENTS(x) x(EarlyEvent, EARLY, (uint32_t), ("value"))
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

    uint64_t mask = 0;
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
    uint64_t mask = 0;
    int r = Tracer::parseGroups("alpha,BETA", &mask, &error);
    ASSERT_EQ(r, 0);
    ASSERT_EQ(mask, TraceTest::Empty::GROUP_MASK | TraceTest::Sequence::GROUP_MASK);

    r = Tracer::parseGroups("alpha,0x5", &mask, &error);
    ASSERT_EQ(r, 0);
    ASSERT_EQ(mask, TraceTest::Empty::GROUP_MASK | 0x5);

    r = Tracer::parseGroups("all", &mask, &error);
    ASSERT_EQ(r, 0);
    ASSERT_EQ(mask, UINT64_MAX);

    Error unknownError;
    r = Tracer::parseGroups("alpha,nosuchgroup", &mask, &unknownError);
    ASSERT_EQ(r, EINVAL);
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

    Error unknownError;
    r = Tracer::setEvents("NoSuchEvent", false, &unknownError);
    ASSERT_EQ(r, EINVAL);

    TestDump result = dump();
    const TestBuffer * buffer = findThreadBuffer(result, getThreadId());
    ASSERT_TRUE(buffer);

    // ThreadAttach, Small, Sequence(2).
    ASSERT_EQ(buffer->records.size(), 3u);
    ASSERT_EQ(buffer->records[1].eventId, TraceTest::Small::ID);
    ASSERT_EQ(buffer->records[2].eventId, TraceTest::Sequence::ID);
    ASSERT_EQ(buffer->records[2].lanes[1], 2u);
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
        sscanf(result.schema.c_str() + position, "mask %llu %llu", &cycles, &mask);
        maskCycles.push_back(cycles);
        masks.push_back(mask);
        ++position;
    }
    position = result.schema.find("capture ");
    ASSERT_NE(position, std::string::npos);
    unsigned long long cycles;
    sscanf(result.schema.c_str() + position, "capture %llu", &cycles);
    captureCycles = cycles;

    uint64_t small = TraceTest::Small::GROUP_MASK;
    uint64_t sequence = TraceTest::Sequence::GROUP_MASK;
    std::vector<uint64_t> expected = {small, small | sequence, sequence, 0};
    ASSERT_EQ(masks, expected);
    ASSERT_EQ(captureCycles, maskCycles[2]);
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
