#include <silk/util/crash-dumper.h>

#include <silk/fibers/fiber.h>
#include <silk/fibers/future.h>
#include <silk/util/assert.h>
#include <silk/util/init.h>
#include <silk/util/platform.h>

#include <gtest/gtest.h>

#include <barrier>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <thread>

#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <unistd.h>

#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/wait.h>

namespace silk
{

/**
 * End-to-end check of the crash dumper: each test spawns this binary in a child mode that parks fibers and then
 * hangs or crashes, reads the child's output until the child and its dumper close it, and checks the dump and how
 * the child ended. The child is a process of its own, so its crash cannot take the test binary down.
 */
class CrashDumperTest : public ::testing::Test
{
protected:
    /** Fibers a child parks before it hangs or crashes, so the dump's fiber list has fibers to report. */
    static constexpr int FIBER_COUNT = 4;

    /** Exit code of a child that the hang signal stopped. */
    static constexpr int HANG_EXIT_CODE = 124;

    /** Line a child prints once its fibers are parked; the hang test sends the hang signal after it. */
    static constexpr char READY_LINE[] = "fibers parked\n";

    /** Line the dumper prints above the silk fiber list, followed by the number of fibers it found. */
    static constexpr char FIBER_LIST_HEADER[] = "===== silk fibers: ";

    /** End of the line the dumper prints once gdb is gone; the process lived until the dump ended when it is there. */
    static constexpr char DUMP_END_LINE[] = " seconds timeout) END =====\n";

    /** Line the dumper prints above the scheduler state, the first of the state dumps after the fiber list. */
    static constexpr char STATE_HEADER[] = "===== silk scheduler state =====";

    /** Start of the line the dumper prints before it writes the core. */
    static constexpr char CORE_LINE[] = "crash-dumper: writing core to ";

    /** Line the dumper prints when it kills a gdb that did not end in the 1 s the dump timeout test gives it. */
    static constexpr char DUMP_TIMEOUT_LINE[] = "crash-dumper: gdb did not finish the dump in 1 seconds\n";

    /** A gdb for the front of PATH: it runs the real gdb with a hook that stalls the core write. */
    static constexpr char STALLED_GDB_SCRIPT[]
        = "#!/bin/sh\n"
          "PATH=${PATH#*:}\n"
          "exec gdb -ex 'python gdb.execute(\"define hook-generate-core-file\\npython import time; time.sleep(1000)\\nend\")' \"$@\"\n";

    /** Capacity of the captured child output; the dump of every thread of a large box fits. */
    static constexpr size_t OUTPUT_CAPACITY = 4 << 20;

    /** Spawn this binary in the child mode; the child's stdout and stderr go to the pipe returned in *outputFd. */
    static pid_t spawnChild(char * mode, int * outputFd) noexcept;

    /**
     * Read the child's output into output until every writer closes it, echoing it to stderr for the test log;
     * with line set, send the child signalNumber once that line arrives.
     */
    static void readOutput(int outputFd, pid_t pid, const char * line, int signalNumber, char * output) noexcept;

    /**
     * Run the crash child with a gdb that stalls at the core write and return its wait status; dumpTimeoutSeconds,
     * when set, is the dump timeout of the child, and line and signalNumber go to readOutput.
     */
    static int runStalledCoreChild(const char * dumpTimeoutSeconds, const char * line, int signalNumber) noexcept;

    /** Wait for the child and return its raw wait status. */
    static int waitChild(pid_t pid) noexcept;

    /** Return the fiber count of the dump's fiber list, or -1 when the output holds no fiber list. */
    static int getDumpedFiberCount(const char * output) noexcept;

    /** Wait at start until both crashing threads are there, then raise SIGSEGV, so the threads crash together. */
    static void crashAfterBarrier(std::barrier<> * start) noexcept;

    /** Captured output of the child under test. */
    static inline char childOutput[OUTPUT_CAPACITY];

public:
    /** Run the child mode body of main: park FIBER_COUNT fibers, print the ready line, then hang or crash. */
    static int runChild(const char * mode, pid_t parent) noexcept;

    /** First argument of child mode; the second is a mode, the third the spawning pid. */
    static inline char CHILD_FLAG[] = "--child";

    /** Child mode that blocks until the hang signal. */
    static inline char HANG_MODE[] = "hang";

    /** Child mode that raises SIGSEGV. */
    static inline char CRASH_MODE[] = "crash";

    /** Child mode that raises SIGSEGV on two threads at once. */
    static inline char TWO_THREADS_MODE[] = "two-threads";
};

int CrashDumperTest::runChild(const char * mode, pid_t parent) noexcept
{
    // Die with the parent: a ctest timeout reaches only the parent, and this signal makes the child dump its own
    // stack instead of surviving as an orphan that holds the output pipe open. It reports nothing about a death
    // before it is armed, hence the parent check right after it.
    int r = ::prctl(PR_SET_PDEATHSIG, SIGQUIT, 0, 0, 0);
    if (r)
    {
        r = errno;
        SILK_FAIL("could not arm the parent death signal: r=%d", r);
    }

    if (::getppid() != parent)
    {
        return 0;
    }

    installCrashDumper(SIGQUIT, HANG_EXIT_CODE);
    silk::initialize();
    r = FiberScheduler::initialize();
    SILK_ASSERT(!r, "could not initialize the fiber scheduler: r=%d", r);

    struct ParkFiber
    {
        // Reports itself parked, then waits on a future nobody sets, so the dump's fiber list has suspended fibers.
        static int fiberMain(ParkFiber * params) noexcept
        {
            params->ready->set(0);
            params->block->wait();
            return 0;
        }

        FiberFuture * ready;
        FiberFuture * block;
    };

    FiberFuture ready[FIBER_COUNT];
    FiberFuture block[FIBER_COUNT];
    FiberFuture join[FIBER_COUNT];

    for (int i = 0; i < FIBER_COUNT; ++i)
    {
        r = FiberScheduler::run(ParkFiber::fiberMain, {&ready[i], &block[i]}, &join[i]);
        SILK_ASSERT(!r, "could not spawn the parked fiber: r=%d", r);
    }

    for (int i = 0; i < FIBER_COUNT; ++i)
    {
        r = ready[i].wait();
        SILK_ASSERT(!r, "the parked fiber failed: r=%d", r);
    }

    ssize_t readyLength = sizeof(READY_LINE) - 1;
    ssize_t written = ::write(STDOUT_FILENO, READY_LINE, readyLength);
    SILK_ASSERT(written == readyLength, "could not print the ready line");

    // A raise, not a null store: UBSan stops a null store itself and exits before any signal.
    if (std::strcmp(mode, CRASH_MODE) == 0)
    {
        ::raise(SIGSEGV);
    }

    if (std::strcmp(mode, TWO_THREADS_MODE) == 0)
    {
        std::barrier start(2);
        std::thread(crashAfterBarrier, &start).detach();
        crashAfterBarrier(&start);
    }

    for (;;)
    {
        ::pause();
    }
}

void CrashDumperTest::crashAfterBarrier(std::barrier<> * start) noexcept
{
    start->arrive_and_wait();
    ::raise(SIGSEGV);
}

pid_t CrashDumperTest::spawnChild(char * mode, int * outputFd) noexcept
{
    int pipeFds[2];
    int r = ::pipe2(pipeFds, O_CLOEXEC);
    if (r)
    {
        r = errno;
        SILK_FAIL("could not create the output pipe: r=%d", r);
    }

    // dup2 clears close-on-exec on the child's stdout and stderr; the pipe's own descriptors close at exec.
    posix_spawn_file_actions_t actions;
    r = ::posix_spawn_file_actions_init(&actions);
    SILK_ASSERT(!r, "could not initialize the spawn file actions: r=%d", r);
    r = ::posix_spawn_file_actions_adddup2(&actions, pipeFds[1], STDOUT_FILENO);
    SILK_ASSERT(!r, "could not redirect the child stdout: r=%d", r);
    r = ::posix_spawn_file_actions_adddup2(&actions, pipeFds[1], STDERR_FILENO);
    SILK_ASSERT(!r, "could not redirect the child stderr: r=%d", r);

    static char exePath[] = "/proc/self/exe";
    char parent[16];
    std::snprintf(parent, sizeof(parent), "%d", ::getpid());
    char * argv[] = {exePath, CHILD_FLAG, mode, parent, nullptr};

    pid_t pid;
    r = ::posix_spawn(&pid, exePath, &actions, nullptr, argv, environ);
    SILK_ASSERT(!r, "could not spawn the child: r=%d", r);

    ::posix_spawn_file_actions_destroy(&actions);

    // The parent keeps only the read end, so the pipe ends once the child and its dumper exit.
    ::close(pipeFds[1]);
    *outputFd = pipeFds[0];
    return pid;
}

void CrashDumperTest::readOutput(int outputFd, pid_t pid, const char * line, int signalNumber, char * output) noexcept
{
    size_t length = 0;
    bool signalled = false;

    for (;;)
    {
        SILK_ASSERT(length < OUTPUT_CAPACITY - 1, "the child output does not fit in %zu bytes", OUTPUT_CAPACITY);
        ssize_t count = ::read(outputFd, output + length, OUTPUT_CAPACITY - 1 - length);
        if (count < 0)
        {
            int r = errno;
            SILK_ASSERT(r == EINTR, "could not read the child output: r=%d", r);
            continue;
        }

        if (!count)
        {
            return;
        }

        ssize_t echoed = ::write(STDERR_FILENO, output + length, count);
        SILK_UNUSED(echoed);
        length += count;
        output[length] = '\0';

        if (line && !signalled && std::strstr(output, line))
        {
            int r = ::kill(pid, signalNumber);
            if (r)
            {
                r = errno;
                SILK_FAIL("could not send the signal: r=%d", r);
            }

            signalled = true;
        }
    }
}

int CrashDumperTest::waitChild(pid_t pid) noexcept
{
    int status;
    pid_t reaped = ::waitpid(pid, &status, 0);
    if (reaped < 0)
    {
        int r = errno;
        SILK_FAIL("could not wait for the child: r=%d", r);
    }

    return status;
}

int CrashDumperTest::getDumpedFiberCount(const char * output) noexcept
{
    const char * header = std::strstr(output, FIBER_LIST_HEADER);
    if (!header)
    {
        return -1;
    }

    return std::atoi(header + sizeof(FIBER_LIST_HEADER) - 1);
}

// The hang signal makes the dumper print every thread and the fiber list, then the child exits with the hang code.
TEST_F(CrashDumperTest, HangDumpsThreadsAndFibers)
{
    int outputFd;
    pid_t pid = spawnChild(HANG_MODE, &outputFd);
    readOutput(outputFd, pid, READY_LINE, SIGQUIT, childOutput);
    ::close(outputFd);
    int status = waitChild(pid);

    ASSERT_TRUE(WIFEXITED(status)) << "the child died on signal " << WTERMSIG(status);
    ASSERT_EQ(WEXITSTATUS(status), HANG_EXIT_CODE);
    ASSERT_GE(getDumpedFiberCount(childOutput), FIBER_COUNT);
}

// A segfault makes the dumper print every thread and the fiber list, then the child dies of the original signal.
TEST_F(CrashDumperTest, SegfaultDumpsThreadsAndFibers)
{
    int outputFd;
    pid_t pid = spawnChild(CRASH_MODE, &outputFd);
    readOutput(outputFd, pid, nullptr, 0, childOutput);
    ::close(outputFd);
    int status = waitChild(pid);

    ASSERT_TRUE(WIFSIGNALED(status)) << "the child exited with " << WEXITSTATUS(status);
    ASSERT_EQ(WTERMSIG(status), SIGSEGV);
    ASSERT_GE(getDumpedFiberCount(childOutput), FIBER_COUNT);
}

// A segfault on two threads at once still gives a complete dump: the first thread owns the dump, and the second
// waits for it instead of ending the process mid-dump.
TEST_F(CrashDumperTest, TwoThreadCrashKeepsTheDump)
{
    int outputFd;
    pid_t pid = spawnChild(TWO_THREADS_MODE, &outputFd);
    readOutput(outputFd, pid, nullptr, 0, childOutput);
    ::close(outputFd);
    int status = waitChild(pid);

    ASSERT_TRUE(WIFSIGNALED(status)) << "the child exited with " << WEXITSTATUS(status);
    ASSERT_EQ(WTERMSIG(status), SIGSEGV);
    ASSERT_GE(getDumpedFiberCount(childOutput), FIBER_COUNT);
    ASSERT_TRUE(std::strstr(childOutput, DUMP_END_LINE));
}

int CrashDumperTest::runStalledCoreChild(const char * dumpTimeoutSeconds, const char * line, int signalNumber) noexcept
{
    char gdbDir[] = "/tmp/silk-crash-dumper-gdb-XXXXXX";
    char * created = ::mkdtemp(gdbDir);
    if (!created)
    {
        int r = errno;
        SILK_FAIL("could not create the gdb directory: r=%d", r);
    }

    std::string gdbPath = std::string(gdbDir) + "/gdb";
    FILE * gdbScript = std::fopen(gdbPath.c_str(), "w");
    if (!gdbScript)
    {
        int r = errno;
        SILK_FAIL("could not create the gdb script: r=%d", r);
    }

    std::fputs(STALLED_GDB_SCRIPT, gdbScript);
    std::fclose(gdbScript);
    ::chmod(gdbPath.c_str(), 0755);

    std::string path = ::getenv("PATH");
    ::setenv("PATH", (std::string(gdbDir) + ":" + path).c_str(), 1);
    ::setenv("SILK_CRASH_CORE_DIR", gdbDir, 1);
    if (dumpTimeoutSeconds)
    {
        ::setenv("SILK_CRASH_DUMP_TIMEOUT_SECONDS", dumpTimeoutSeconds, 1);
    }

    int outputFd;
    pid_t pid = spawnChild(CRASH_MODE, &outputFd);
    readOutput(outputFd, pid, line, signalNumber, childOutput);
    ::close(outputFd);
    int status = waitChild(pid);

    ::setenv("PATH", path.c_str(), 1);
    ::unsetenv("SILK_CRASH_CORE_DIR");
    ::unsetenv("SILK_CRASH_DUMP_TIMEOUT_SECONDS");
    ::unlink(gdbPath.c_str());
    ::rmdir(gdbDir);
    return status;
}

// The text dumps are complete when the core write starts: the core line arrives while gdb stalls in that write, and
// the test then ends the child, so no dump timeout takes part.
TEST_F(CrashDumperTest, TextDumpsComeBeforeTheCore)
{
    int status = runStalledCoreChild(nullptr, CORE_LINE, SIGKILL);

    ASSERT_TRUE(WIFSIGNALED(status)) << "the child exited with " << WEXITSTATUS(status);
    ASSERT_EQ(WTERMSIG(status), SIGKILL);
    ASSERT_GE(getDumpedFiberCount(childOutput), FIBER_COUNT);

    const char * stateHeader = std::strstr(childOutput, STATE_HEADER);
    const char * coreLine = std::strstr(childOutput, CORE_LINE);
    ASSERT_TRUE(stateHeader);
    ASSERT_TRUE(coreLine);
    ASSERT_LT(stateHeader, coreLine);
}

// A gdb that does not finish is killed at the dump timeout, at any point of the dump, and the child dies of the
// original signal.
TEST_F(CrashDumperTest, StalledGdbIsKilledAtTheTimeout)
{
    int status = runStalledCoreChild("1", nullptr, 0);

    ASSERT_TRUE(WIFSIGNALED(status)) << "the child exited with " << WEXITSTATUS(status);
    ASSERT_EQ(WTERMSIG(status), SIGSEGV);
    ASSERT_TRUE(std::strstr(childOutput, DUMP_TIMEOUT_LINE));
    ASSERT_TRUE(std::strstr(childOutput, DUMP_END_LINE));
}

} // namespace silk

int main(int argc, char ** argv)
{
    if (argc > 3 && std::strcmp(argv[1], silk::CrashDumperTest::CHILD_FLAG) == 0)
    {
        return silk::CrashDumperTest::runChild(argv[2], std::atoi(argv[3]));
    }

    ::testing::InitGoogleTest(&argc, argv);
    if (::testing::GTEST_FLAG(list_tests))
    {
        return RUN_ALL_TESTS();
    }

    silk::installCrashDumper();
    return RUN_ALL_TESTS();
}
