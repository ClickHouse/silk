#include <silk/util/trace.h>

#include "fibers/trace-events.h"
#include "util/tests/trace-reader.h"

#include <silk/fibers/fiber.h>
#include <silk/fibers/trace.h>

#include <gtest/gtest.h>

#include <algorithm>
#include <cstring>
#include <vector>

#include <unistd.h>

// An application provider as an application declares it: outside namespace silk, its own id page and group
// bit, a FiberId argument.
SILK_TRACE_ENUM(RequestKind, READ, WRITE)

// clang-format off
#define APP_TRACE_GROUPS(GROUP) GROUP(REQUEST, 32)
#define APP_TRACE_EVENTS(EVENT) \
    EVENT(RequestStart, REQUEST, (uint64_t, RequestKind), ("request", "kind")) \
    EVENT(RequestDone,  REQUEST, (uint64_t, uint32_t, silk::FiberId), ("request", "bytes", "owner"))
// clang-format on
SILK_TRACE_DECLARE_PROVIDER(App, 0x1000, APP_TRACE_GROUPS, APP_TRACE_EVENTS)

namespace silk
{

/** A decoded record that names a fiber in its first argument. */
struct FiberRecord
{
    uint64_t cycles = 0;
    uint16_t eventId = 0;
    uint64_t lanes[detail::TRACE_LANE_COUNT] = {};
};

template <typename Event>
static uint64_t decodeArg(const uint64_t * lanes, uint32_t index)
{
    detail::TracePlacement placement = Event::LAYOUT.placements[index];
    uint64_t value = lanes[placement.lane] >> placement.shift;
    return Event::BITS[index] == 64 ? value : value & ((uint64_t(1) << Event::BITS[index]) - 1);
}

static bool isFiberEvent(uint16_t eventId)
{
    return eventId == Scheduler::FiberCreate::ID || eventId == Scheduler::FiberEnqueue::ID || eventId == Scheduler::FiberRun::ID
        || eventId == Scheduler::FiberSwitchOut::ID || eventId == Scheduler::FiberSteal::ID || eventId == Scheduler::FiberStop::ID;
}

static std::vector<FiberRecord> collectFiberRecords(const TestDump & dump, FiberId fiberId)
{
    std::vector<FiberRecord> records;
    for (const TestBuffer & buffer : dump.buffers)
    {
        for (const TestRecord & record : buffer.records)
        {
            // Every fiber event carries the FiberId as its first argument, in lane 1.
            if (isFiberEvent(record.eventId) && record.lanes[1] == fiberId.raw)
            {
                FiberRecord fiberRecord;
                fiberRecord.cycles = record.cycles;
                fiberRecord.eventId = record.eventId;
                std::copy(record.lanes, record.lanes + detail::TRACE_LANE_COUNT, fiberRecord.lanes);
                records.push_back(fiberRecord);
            }
        }
    }

    std::sort(
        records.begin(), records.end(), [](const FiberRecord & left, const FiberRecord & right) { return left.cycles < right.cycles; });
    return records;
}

TEST(FiberTrace, RecordsTheLifetimeOfAFiber)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    static_assert(Scheduler::FiberCreate::LAYOUT.placements[0].lane == 1);
    static_assert(Scheduler::FiberStop::LAYOUT.placements[0].lane == 1);

    uint64_t savedGroups = Tracer::getGroups();
    Tracer::setGroups(UINT64_MAX);

    int fds[2];
    int r = ::pipe(fds);
    ASSERT_EQ(r, 0);

    struct Params
    {
        int readFd;
        int writeFd;
        FiberId * fiberId;

        static int fiberMain(Params * params) noexcept
        {
            *params->fiberId = FiberScheduler::getCurrentFiberId();
            FiberTrace::setFiberName(*params->fiberId, "lifetime-test-fiber");
            FiberScheduler::yield();
            FiberScheduler::sleep(1'000'000);

            char byte = 'x';
            uint64_t bytesWritten;
            int r = FiberScheduler::write(params->writeFd, &byte, 1, 0, &bytesWritten);
            SILK_ASSERT(!r);
            uint64_t bytesRead;
            r = FiberScheduler::read(params->readFd, &byte, 1, 0, &bytesRead);
            SILK_ASSERT(!r);
            return 7;
        }
    };

    FiberId fiberId{};
    r = FiberScheduler::run(Params::fiberMain, {fds[0], fds[1], &fiberId});
    ASSERT_EQ(r, 7);
    ::close(fds[0]);
    ::close(fds[1]);

    TestDump dump = dumpTrace();
    Tracer::setGroups(savedGroups);

    std::vector<FiberRecord> records = collectFiberRecords(dump, fiberId);
    std::string sequence = "missing=" + std::to_string(Tracer::getMissingBufferCount()) + " ";
    for (const TestBuffer & buffer : dump.buffers)
    {
        if (buffer.kind == detail::TraceThreadKind::EXTERNAL || !buffer.records.empty())
        {
            sequence += "[k" + std::to_string(int(buffer.kind)) + " t" + std::to_string(buffer.threadId) + " n"
                + std::to_string(buffer.records.size()) + "] ";
        }
    }
    for (const FiberRecord & record : records)
    {
        sequence += std::to_string(record.eventId) + "@" + std::to_string(record.cycles) + " ";
    }
    ASSERT_EQ(Tracer::getMissingBufferCount(), 0u) << sequence;
    ASSERT_GE(records.size(), 4u) << sequence;
    ASSERT_EQ(records.front().eventId, Scheduler::FiberCreate::ID) << sequence;
    ASSERT_EQ(records.back().eventId, Scheduler::FiberStop::ID);
    ASSERT_EQ(decodeArg<Scheduler::FiberStop>(records.back().lanes, 1), 7u);

    uint32_t runs = 0;
    uint32_t switchOuts = 0;
    bool running = false;
    for (const FiberRecord & record : records)
    {
        if (record.eventId == Scheduler::FiberRun::ID)
        {
            ASSERT_FALSE(running);
            running = true;
            ++runs;
        }
        else if (record.eventId == Scheduler::FiberSwitchOut::ID || record.eventId == Scheduler::FiberStop::ID)
        {
            ASSERT_TRUE(running);
            running = false;
            switchOuts += record.eventId == Scheduler::FiberSwitchOut::ID;
        }
    }

    // FiberCreate names the entry function; FiberName carries the name set by the fiber, 8 characters a part.
    bool named = false;
    for (const TestBuffer & buffer : dump.buffers)
    {
        for (const TestRecord & record : buffer.records)
        {
            if (record.eventId == Scheduler::FiberCreate::ID && record.lanes[1] == fiberId.raw)
            {
                ASSERT_EQ(decodeArg<Scheduler::FiberCreate>(record.lanes, 1), reinterpret_cast<uintptr_t>(&Params::fiberMain));
            }
            if (record.eventId == Scheduler::FiberName::ID && record.lanes[1] == fiberId.raw)
            {
                char name[33] = {};
                for (uint32_t part = 0; part < 4; ++part)
                {
                    uint64_t chars = decodeArg<Scheduler::FiberName>(record.lanes, part + 1);
                    memcpy(name + 8 * part, &chars, 8);
                }
                ASSERT_STREQ(name, "lifetime-test-fiber");
                named = true;
            }
        }
    }
    ASSERT_TRUE(named);

    // Yield, sleep and the IO each suspend the fiber once at least.
    ASSERT_GE(switchOuts, 3u);
    ASSERT_EQ(runs, switchOuts + 1);
}

TEST(FiberTrace, IoCompletionNamesItsSubmission)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif

    uint64_t savedGroups = Tracer::getGroups();
    Tracer::setGroups(UINT64_MAX);

    int fds[2];
    int r = ::pipe(fds);
    ASSERT_EQ(r, 0);

    struct Params
    {
        int readFd;
        int writeFd;

        static int fiberMain(Params * params) noexcept
        {
            char byte = 'y';
            uint64_t bytesWritten;
            int r = FiberScheduler::write(params->writeFd, &byte, 1, 0, &bytesWritten);
            SILK_ASSERT(!r);
            return 0;
        }
    };

    r = FiberScheduler::run(Params::fiberMain, {fds[0], fds[1]});
    ASSERT_EQ(r, 0);
    ::close(fds[0]);
    ::close(fds[1]);

    TestDump dump = dumpTrace();
    Tracer::setGroups(savedGroups);

    // The write's IoComplete reports one byte for a future some IoEnqueue submitted on fd writeFd.
    std::vector<uint64_t> submitted;
    for (const TestBuffer & buffer : dump.buffers)
    {
        for (const TestRecord & record : buffer.records)
        {
            if (record.eventId == Scheduler::IoEnqueue::ID && int32_t(decodeArg<Scheduler::IoEnqueue>(record.lanes, 3)) == fds[1])
            {
                submitted.push_back(decodeArg<Scheduler::IoEnqueue>(record.lanes, 0));
            }
        }
    }
    ASSERT_FALSE(submitted.empty());

    bool completed = false;
    for (const TestBuffer & buffer : dump.buffers)
    {
        for (const TestRecord & record : buffer.records)
        {
            if (record.eventId == Scheduler::IoComplete::ID
                && std::find(submitted.begin(), submitted.end(), decodeArg<Scheduler::IoComplete>(record.lanes, 0)) != submitted.end())
            {
                ASSERT_EQ(int32_t(decodeArg<Scheduler::IoComplete>(record.lanes, 2)), 1);
                completed = true;
            }
        }
    }
    ASSERT_TRUE(completed);
}


TEST(FiberTrace, ApplicationEventsRecordInsideTheRunOfTheirFiber)
{
#if defined(SILK_TRACE_DISABLED)
    GTEST_SKIP() << "trace probes are compiled out";
#endif
    Error error;
    int r = Tracer::registerProvider(&::App::provider, &error);
    ASSERT_EQ(r, 0);

    uint64_t mask;
    r = Tracer::parseGroups("request,fiber", &mask, &error);
    ASSERT_EQ(r, 0);
    uint64_t savedGroups = Tracer::getGroups();
    Tracer::setGroups(0);
    Tracer::enableGroups(mask);

    struct Params
    {
        FiberId * fiberId;

        static int fiberMain(Params * params) noexcept
        {
            *params->fiberId = FiberScheduler::getCurrentFiberId();
            SILK_TRACE(::App, RequestStart, 7, ::RequestKind::READ);
            SILK_TRACE(::App, RequestDone, 7, 512, *params->fiberId);
            return 0;
        }
    };

    FiberId fiberId{};
    r = FiberScheduler::run(Params::fiberMain, {&fiberId});
    ASSERT_EQ(r, 0);

    TestDump dump = dumpTrace();
    Tracer::setGroups(savedGroups);

    // Both records sit in the same ring between the FiberRun and the FiberStop of their fiber.
    bool found = false;
    for (const TestBuffer & buffer : dump.buffers)
    {
        bool running = false;
        for (const TestRecord & record : buffer.records)
        {
            if (record.eventId == Scheduler::FiberRun::ID && record.lanes[1] == fiberId.raw)
            {
                running = true;
            }
            else if (record.eventId == Scheduler::FiberStop::ID && record.lanes[1] == fiberId.raw)
            {
                running = false;
            }
            else if (record.eventId == ::App::RequestStart::ID)
            {
                ASSERT_TRUE(running);
                ASSERT_EQ(decodeArg<::App::RequestStart>(record.lanes, 1), uint64_t(::RequestKind::READ));
            }
            else if (record.eventId == ::App::RequestDone::ID)
            {
                ASSERT_TRUE(running);
                ASSERT_EQ(decodeArg<::App::RequestDone>(record.lanes, 1), 512u);
                ASSERT_EQ(decodeArg<::App::RequestDone>(record.lanes, 2), fiberId.raw);
                found = true;
            }
        }
    }
    ASSERT_TRUE(found);
    ASSERT_NE(dump.schema.find("provider App"), std::string::npos);
}

} // namespace silk
