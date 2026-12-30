#pragma once

#include <silk/util/assert.h>
#include <silk/util/error.h>
#include <silk/util/trace.h>

#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <vector>

#include <unistd.h>

#include <sys/mman.h>

namespace silk
{

/** One decoded record of a dump. */
struct TestRecord
{
    uint64_t index = 0;
    uint64_t cycles = 0;
    uint16_t eventId = 0;
    uint16_t cpu = 0;
    uint64_t lanes[detail::TRACE_LANE_COUNT] = {};
};

/** One decoded buffer of a dump. */
struct TestBuffer
{
    detail::TraceThreadKind kind = detail::TraceThreadKind::NONE;
    int32_t threadId = 0;
    uint64_t capacity = 0;
    uint32_t badRecords = 0;
    std::vector<TestRecord> records;
};

/** A decoded dump. */
struct TestDump
{
    std::string schema;
    std::map<uint32_t, uint32_t> slotCounts;
    std::vector<TestBuffer> buffers;
};

inline void readExactly(int fd, void * data, size_t size)
{
    char * bytes = static_cast<char *>(data);
    while (size)
    {
        ssize_t n = ::read(fd, bytes, size);
        SILK_ASSERT(n > 0, "short read of the trace dump");
        bytes += n;
        size -= n;
    }
}

/** Dump the tracer into a memfd and decode it. */
inline TestDump dumpTrace()
{
    int fd = ::memfd_create("trace-test", 0);
    SILK_ASSERT(fd >= 0);

    Error error;
    int r = Tracer::dump(fd, &error);
    SILK_ASSERT(!r, "could not dump: r=%d", r);
    ::lseek(fd, 0, SEEK_SET);

    char magic[8];
    uint32_t version;
    uint32_t bufferCount;
    readExactly(fd, magic, sizeof(magic));
    readExactly(fd, &version, sizeof(uint32_t));
    readExactly(fd, &bufferCount, sizeof(uint32_t));
    SILK_ASSERT(!memcmp(magic, "SILKTRC", 8) && version == 1);

    // tscFrequency, two anchors of three words, anchorAddress.
    uint64_t skipped[8];
    readExactly(fd, skipped, sizeof(skipped));

    TestDump result;
    for (;;)
    {
        std::string line;
        char character;
        for (readExactly(fd, &character, 1); character != '\n'; readExactly(fd, &character, 1))
        {
            line += character;
        }
        result.schema += line + "\n";
        if (line == "end")
        {
            break;
        }

        unsigned id;
        char name[128];
        unsigned group;
        unsigned slotCount;
        unsigned argCount;
        if (sscanf(line.c_str(), "event %u %127s %u %u %u", &id, name, &group, &slotCount, &argCount) == 5)
        {
            result.slotCounts[id] = slotCount;
        }
    }

    for (uint32_t i = 0; i < bufferCount; ++i)
    {
        uint64_t header[4];
        int32_t threadId;
        uint16_t processorNumber;
        uint8_t kind;
        uint8_t reserved;
        readExactly(fd, header, sizeof(header));
        readExactly(fd, &threadId, sizeof(int32_t));
        readExactly(fd, &processorNumber, sizeof(uint16_t));
        readExactly(fd, &kind, sizeof(uint8_t));
        readExactly(fd, &reserved, sizeof(uint8_t));

        uint64_t firstIndex = header[0];
        uint64_t slotCount = header[1];
        std::vector<uint64_t> words(slotCount * detail::TraceBuffer::SLOT_WORDS);
        readExactly(fd, words.data(), words.size() * sizeof(uint64_t));
        uint64_t validFromIndex;
        readExactly(fd, &validFromIndex, sizeof(uint64_t));

        TestBuffer buffer;
        buffer.kind = static_cast<detail::TraceThreadKind>(kind);
        buffer.threadId = threadId;
        buffer.capacity = header[2];
        for (uint64_t slot = validFromIndex - firstIndex; slot < slotCount;)
        {
            const uint64_t * word = &words[slot * detail::TraceBuffer::SLOT_WORDS];
            TestRecord record;
            record.index = firstIndex + slot;
            record.cycles = word[0];
            record.eventId = word[1] & 0xFFFF;
            record.cpu = (word[1] >> 16) & 0xFFFF;
            if (record.eventId == detail::TraceBuffer::CONTINUATION_ID)
            {
                ++slot;
                continue;
            }

            uint32_t slots = result.slotCounts.count(record.eventId) ? result.slotCounts[record.eventId] : 1;
            if (slot + slots > slotCount)
            {
                break;
            }

            // A two-slot record whose second slot is not a continuation is not a record.
            if (slots == 2 && (word[5] & 0xFFFF) != detail::TraceBuffer::CONTINUATION_ID)
            {
                ++buffer.badRecords;
                ++slot;
                continue;
            }

            record.lanes[0] = word[1] >> 32;
            record.lanes[1] = word[2];
            record.lanes[2] = word[3];
            if (slots == 2)
            {
                record.lanes[3] = word[4];
                record.lanes[4] = word[6];
                record.lanes[5] = word[7];
            }
            buffer.records.push_back(record);
            slot += slots;
        }
        result.buffers.push_back(std::move(buffer));
    }

    ::close(fd);
    return result;
}

inline const TestBuffer * findThreadBuffer(const TestDump & dump, int32_t threadId)
{
    for (const TestBuffer & buffer : dump.buffers)
    {
        if (buffer.threadId == threadId)
        {
            return &buffer;
        }
    }
    return nullptr;
}

} // namespace silk
