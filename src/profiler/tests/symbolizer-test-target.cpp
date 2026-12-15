#include <cinttypes>
#include <cstdint>
#include <cstdio>

#include <unistd.h>

/** The function the symbolizer test resolves in this process. */
__attribute__((noinline)) void targetFunction()
{
}

/** Prints the address of targetFunction, then runs until the test closes stdin. */
int main()
{
    uintptr_t address = reinterpret_cast<uintptr_t>(&targetFunction);
    std::printf("%" PRIxPTR "\n", address);
    std::fflush(stdout);

    char byte;
    ssize_t count = ::read(STDIN_FILENO, &byte, sizeof(byte));
    return count == 0 ? 0 : 1;
}
