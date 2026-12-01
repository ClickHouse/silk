#pragma once

#include <cstdint>
#include <string>
#include <type_traits>
#include <unordered_map>
#include <vector>

struct backtrace_state;

class Symbolizer
{
public:
    Symbolizer() noexcept = default;
    ~Symbolizer() noexcept = default;

    // Parses /proc/PID/maps to build the address-to-DSO mapping.
    // Returns 0 on success, errno on failure.
    int readMappings(uint32_t pid) noexcept;

    /**
     * Reads /proc/self/maps to record the profiler's own load base per DSO. libbacktrace stores shared-library symbols
     * at the profiler's runtime addresses: profiler_base + (addr - target_base + target_elf_start). Returns 0 or errno.
     */
    int readSelfMappings() noexcept;

    // Reads /proc/kallsyms for kernel symbol resolution (requires CAP_SYSLOG).
    // Returns 0 on success, errno on failure.
    int readKallsyms() noexcept;

    // Returns the function name for addr, or "0x<addr>" if unresolvable.
    const std::string & resolve(uint64_t addr);

    enum class DemangleOptions : int
    {
        StripNone = 0,
        StripAnonymousNamespace = 1 << 0,
        StripArguments = 1 << 1,
        StripAll = (1 << 0) | (1 << 1),
    };

    // Demangle a C++ symbol and optionally strip anonymous namespaces and/or arguments.
    static std::string demangle(const std::string & mangled, DemangleOptions options);

private:
    struct Mapping
    {
        uint64_t start;
        uint64_t end;
        /** The ELF virtual address the mapping starts at. */
        uint64_t elfStart;
        std::string path;
    };

    struct SymResult
    {
        std::string name;
        bool found = false;
    };

    static void backtraceErrorCb(void * data, const char * msg, int errnum);
    static void syminfoCallback(void * data, uintptr_t pc, const char * symname, uintptr_t symval, uintptr_t symsize);
    static int pcinfoCallback(void * data, uintptr_t pc, const char * filename, int lineno, const char * function);

    /** Returns the ELF virtual address of fileOffset in path's executable segment; fileOffset when none holds it. */
    static uint64_t readElfStart(const char * path, uint64_t fileOffset) noexcept;

    std::vector<Mapping> mappings;
    std::unordered_map<std::string, backtrace_state *> states;
    std::unordered_map<uint64_t, std::string> cache;
    std::vector<std::pair<uint64_t, std::string>> kallsyms; // sorted by address
    /** path -> profiler's load base (map_start - elf_start) from /proc/self/maps */
    std::unordered_map<std::string, uint64_t> selfBase;
};
