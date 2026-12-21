#include <silk/util/perf.h>

#include <silk/util/assert.h>
#include <silk/util/memory.h>
#include <silk/util/platform.h>

#include <atomic>
#include <cerrno>
#include <cstdint>
#include <memory>
#include <mutex>

namespace silk
{

void Perf::initialize() noexcept
{
    if (processorState)
    {
        // Skip the second initialization.
        return;
    }

    uint32_t processorCount = getProcessorCount();

    simpleCounters = makeArray<CounterInfo>(NUM_SIMPLE_COUNTERS);
    SILK_ASSERT(simpleCounters, "could not allocate the simple counter infos");

    memCounters = makeArray<CounterInfo>(NUM_MEM_COUNTERS);
    SILK_ASSERT(memCounters, "could not allocate the memory counter infos");

    processorState = makeArray<ProcessorState>(processorCount);
    SILK_ASSERT(processorState, "could not allocate the per-CPU counters");

    for (uint32_t cpu = 0; cpu < processorCount; ++cpu)
    {
        processorState[cpu].simpleCounters = makeArray<SimpleCounter>(NUM_SIMPLE_COUNTERS);
        SILK_ASSERT(processorState[cpu].simpleCounters, "could not allocate the simple counters: cpu=%u", cpu);

        processorState[cpu].memCounters = makeArray<MemCounter>(NUM_MEM_COUNTERS);
        SILK_ASSERT(processorState[cpu].memCounters, "could not allocate the memory counters: cpu=%u", cpu);
    }
}

void Perf::destroy() noexcept
{
    simpleCounters.reset();
    memCounters.reset();
    processorState.reset();
    simpleCounterCount.store(0, std::memory_order_relaxed);
    memCounterCount.store(0, std::memory_order_relaxed);
}

int Perf::registerSimpleCounters(CounterGroup * group, const char ** names, uint32_t count) noexcept
{
    SILK_ASSERT(group->count == 0);

    std::lock_guard lock(simpleCounterRegisterLock);
    uint32_t base = simpleCounterCount.load(std::memory_order_relaxed);
    if (count > NUM_SIMPLE_COUNTERS - base)
    {
        return ENOMEM;
    }

    for (uint32_t i = 0; i < count; ++i)
    {
        simpleCounters[base + i].name = names[i];
    }

    // Publish registered names for readers.
    simpleCounterCount.store(base + count, std::memory_order_release);

    group->startIndex = base;
    group->count = count;
    return 0;
}

uint32_t Perf::getSimpleCounters(uint32_t index, SimpleCounter * counterArray, uint32_t counterArraySize) noexcept
{
    uint32_t totalCount = simpleCounterCount.load(std::memory_order_relaxed);
    if (index >= totalCount)
    {
        return 0;
    }

    uint32_t count = std::min(counterArraySize, totalCount - index);
    for (uint32_t i = 0; i < count; ++i)
    {
        counterArray[i].reset();
    }

    uint32_t processorCount = getProcessorCount();
    for (uint32_t cpu = 0; cpu < processorCount; ++cpu)
    {
        for (uint32_t i = 0; i < count; ++i)
        {
            counterArray[i].accumulate(processorState[cpu].simpleCounters[index + i]);
        }
    }

    return count;
}

int Perf::registerMemCounters(CounterGroup * group, const char ** names, uint32_t count) noexcept
{
    SILK_ASSERT(group->count == 0);

    std::lock_guard lock(memCounterRegisterLock);
    uint32_t base = memCounterCount.load(std::memory_order_relaxed);
    if (count > NUM_MEM_COUNTERS - base)
    {
        return ENOMEM;
    }

    for (uint32_t i = 0; i < count; ++i)
    {
        memCounters[base + i].name = names[i];
    }

    // Publish registered names for readers.
    memCounterCount.store(base + count, std::memory_order_release);

    group->startIndex = base;
    group->count = count;
    return 0;
}

uint32_t Perf::getMemCounters(uint32_t index, MemCounter * counterArray, uint32_t counterArraySize) noexcept
{
    uint32_t totalCount = memCounterCount.load(std::memory_order_relaxed);
    if (index >= totalCount)
    {
        return 0;
    }

    uint32_t count = std::min(counterArraySize, totalCount - index);
    for (uint32_t i = 0; i < count; ++i)
    {
        counterArray[i].reset();
    }

    uint32_t processorCount = getProcessorCount();
    for (uint32_t cpu = 0; cpu < processorCount; ++cpu)
    {
        for (uint32_t i = 0; i < count; ++i)
        {
            counterArray[i].accumulate(processorState[cpu].memCounters[index + i]);
        }
    }

    return count;
}

} // namespace silk
