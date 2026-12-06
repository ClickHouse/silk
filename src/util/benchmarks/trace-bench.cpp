#include <silk/util/trace.h>

#include <silk/util/assert.h>
#include <silk/util/error.h>
#include <silk/util/tsc.h>

#include <benchmark/benchmark.h>

namespace silk
{

SILK_TRACE_ENUM(TraceBenchKind, FIRST, SECOND)

// clang-format off
#define TRACE_BENCH_GROUPS(GROUP) \
    GROUP(BENCH, 50)

#define TRACE_BENCH_EVENTS(EVENT) \
    EVENT(Small, BENCH, (uint64_t, uint16_t, uint16_t, TraceBenchKind), ("fiber", "home", "target", "kind")) \
    EVENT(Wide,  BENCH, (uint16_t, uint16_t, uint64_t, uint64_t, uint64_t, uint32_t, uint32_t, TraceBenchKind), \
                    ("index", "width", "first", "second", "third", "fourth", "fifth", "kind"))
// clang-format on

SILK_TRACE_DECLARE_PROVIDER(TraceBench, 0x2000, TRACE_BENCH_GROUPS, TRACE_BENCH_EVENTS)

/** The tracer with one external ring of 32K slots, the bench group on or off. */
class TraceBenchFixture : public benchmark::Fixture
{
public:
    void SetUp(benchmark::State & state) override;
    void TearDown(benchmark::State & state) override;
};

void TraceBenchFixture::SetUp(benchmark::State & state)
{
    Tracer::Options options;
    options.externalSlots = 32 * 1024;
    options.externalBuffers = 1;
    options.groups = state.range(0) ? TraceBench::Small::GROUP_MASK : 0;
    Error error;
    int r = Tracer::initialize(options, &error);
    SILK_ASSERT(!r, "could not initialize the tracer: r=%d", r);
    r = Tracer::registerProvider(&TraceBench::provider, &error);
    SILK_ASSERT(!r, "could not register the bench provider: r=%d", r);
}

void TraceBenchFixture::TearDown(benchmark::State & state)
{
    SILK_UNUSED(state);
    Tracer::destroy();
}

BENCHMARK_DEFINE_F(TraceBenchFixture, LoopWithoutProbe)(benchmark::State & state)
{
    uint64_t value = 0;
    for (auto _ : state)
    {
        benchmark::DoNotOptimize(++value);
    }
}
BENCHMARK_REGISTER_F(TraceBenchFixture, LoopWithoutProbe)->ArgName("enabled")->Arg(0);

BENCHMARK_DEFINE_F(TraceBenchFixture, Probe)(benchmark::State & state)
{
    uint64_t value = 0;
    for (auto _ : state)
    {
        SILK_TRACE(TraceBench, Small, value, 1, 2, TraceBenchKind::SECOND);
        benchmark::DoNotOptimize(++value);
    }
}
BENCHMARK_REGISTER_F(TraceBenchFixture, Probe)->ArgName("enabled")->Arg(0)->Arg(1);

BENCHMARK_DEFINE_F(TraceBenchFixture, ProbeEventOff)(benchmark::State & state)
{
    Error error;
    int r = Tracer::setEvents("TraceBench.Small", false, &error);
    SILK_ASSERT(!r, "could not turn the event off: r=%d", r);

    uint64_t value = 0;
    for (auto _ : state)
    {
        SILK_TRACE(TraceBench, Small, value, 1, 2, TraceBenchKind::SECOND);
        benchmark::DoNotOptimize(++value);
    }

    r = Tracer::setEvents("TraceBench.Small", true, &error);
    SILK_ASSERT(!r, "could not turn the event on: r=%d", r);
}
BENCHMARK_REGISTER_F(TraceBenchFixture, ProbeEventOff)->ArgName("enabled")->Arg(1);

BENCHMARK_DEFINE_F(TraceBenchFixture, ProbeAtKnownCycles)(benchmark::State & state)
{
    uint64_t value = 0;
    uint64_t cycles = Tsc::getCycles();
    for (auto _ : state)
    {
        SILK_TRACE_AT(cycles, TraceBench, Small, value, 1, 2, TraceBenchKind::SECOND);
        benchmark::DoNotOptimize(++value);
    }
}
BENCHMARK_REGISTER_F(TraceBenchFixture, ProbeAtKnownCycles)->ArgName("enabled")->Arg(1);

BENCHMARK_DEFINE_F(TraceBenchFixture, WideProbe)(benchmark::State & state)
{
    uint64_t value = 0;
    for (auto _ : state)
    {
        SILK_TRACE(TraceBench, Wide, 1, 2, value, value, value, 3, 4, TraceBenchKind::FIRST);
        benchmark::DoNotOptimize(++value);
    }
}
BENCHMARK_REGISTER_F(TraceBenchFixture, WideProbe)->ArgName("enabled")->Arg(1);

} // namespace silk
