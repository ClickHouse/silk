#pragma once

#include "pmc.h"

#include <cstdint>

/**
 * Print the "scheduler_latency" JSON section, aggregating per-CPU profiler
 * histograms by event kind and fiber category.
 */
void printSchedulerLatency() noexcept;

/**
 * Print the "pmc" JSON section: hardware/software counter totals over the
 * counting window plus per-IO ratios (windowIos is the number of IOs
 * completed inside that window). Outputs no trailing comma.
 */
void printPmc(const Pmc::Counts & counts, uint64_t windowIos) noexcept;

/**
 * Enable the named trace groups (Tracer::parseGroups syntax) after FiberScheduler::initialize registered the
 * scheduler's groups. Logs and returns EINVAL for an unknown name or when the probes are compiled out.
 */
int enableTraceGroups(const char * names) noexcept;

/**
 * Write the tracer's rings to path; logs and returns the errno on failure.
 */
int writeTraceDump(const char * path) noexcept;

/**
 * Print the "counters" JSON section: scheduler-wide simple counters.
 * Outputs no trailing comma; intended as the last field of the JSON object.
 */
void printCounters() noexcept;
