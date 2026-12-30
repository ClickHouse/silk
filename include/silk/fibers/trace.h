#pragma once

#include <silk/fibers/fiber.h>
#include <silk/util/trace.h>

#include <cstdint>
#include <string_view>

namespace silk
{

/** Trace calls of the fiber scheduler for applications. */
class FiberTrace
{
public:
    /**
     * Record a name for a fiber in the trace; the readout labels the fiber with the last name it recorded. Up to 32
     * characters are kept. Costs a load and a branch when the FIBER trace group is off. Without a name, the readout
     * names a fiber by its entry function.
     */
    static void setFiberName(FiberId fiberId, std::string_view name) noexcept;
};

namespace detail
{

/** FiberId as a trace event argument: the readout prints it as cpu:counter and joins it to the fiber's runs. */
template <>
struct TraceArg<FiberId>
{
    /** Bits the value takes in the record. */
    static constexpr uint8_t BITS = 64;
    /** How the readout decodes the value. */
    static constexpr TraceArgType TYPE = TraceArgType::FIBER_ID;
    /** Enumerator names; none. */
    static constexpr const char * const * ENUM_NAMES = nullptr;
    /** Number of ENUM_NAMES. */
    static constexpr uint8_t ENUM_COUNT = 0;

    /** Return the raw identity. */
    static uint64_t encode(FiberId fiberId) noexcept;
};

inline uint64_t TraceArg<FiberId>::encode(FiberId fiberId) noexcept
{
    return fiberId.raw;
}

} // namespace detail

} // namespace silk
