#include <silk/fibers/trace.h>

#include "trace-events.h"

namespace silk
{

void FiberTrace::setFiberName(FiberId fiberId, std::string_view name) noexcept
{
    SILK_TRACE(
        Scheduler, FiberName, fiberId, makeTraceText(name, 0), makeTraceText(name, 1), makeTraceText(name, 2), makeTraceText(name, 3));
}

} // namespace silk
