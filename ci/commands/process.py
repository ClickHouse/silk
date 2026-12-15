import logging
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

log = logging.getLogger("bb")

# The time a stalled process has between its SIGQUIT and the SIGKILL, for its crash dumper to print the stacks.
_DUMP_GRACE_SECONDS = 60


def _with_timeout(args: tuple[str, ...], kwargs: dict[str, Any]) -> tuple[str, ...]:
    """Turn a timeout= kwarg into a timeout command prefix that sends SIGQUIT, so a hung silk binary is caught by
    its in-process crash dumper (threads, fibers, sleeps, rings) before the SIGKILL after the grace period; args
    stay as they are without a timeout.
    """
    seconds = kwargs.pop("timeout", None)
    if not seconds:
        return args
    return (
        "timeout",
        "--signal=QUIT",
        f"--kill-after={_DUMP_GRACE_SECONDS}",
        str(seconds),
    ) + args


def run(*args: str, **kwargs: Any) -> None:
    """Run args to completion in ROOT; a non-zero exit raises CalledProcessError."""
    timeout = kwargs.get("timeout")
    args = _with_timeout(args, kwargs)
    log.debug("run command: %s", shlex.join(args))
    with subprocess.Popen(args, cwd=ROOT, text=True, **kwargs) as proc:
        _wait(proc, timeout)
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, args)


def run_capture(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Run args in ROOT capturing stdout and relaying stderr; a non-zero exit raises CalledProcessError."""
    timeout = kwargs.get("timeout")
    args = _with_timeout(args, kwargs)
    log.debug("run command: %s", shlex.join(args))
    with subprocess.Popen(
        args,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **kwargs,
    ) as proc:
        stdout, stderr = _wait(proc, timeout)
    if stderr:
        sys.stderr.write(stderr)
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, args, stdout, stderr)
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


def _wait(
    proc: subprocess.Popen[str], timeout: int | None
) -> tuple[str | None, str | None]:
    """Wait for proc and return its captured stdout and stderr; a stop of bb stops proc too. With a timeout, proc is
    the timeout command, which passes SIGTERM on to the process group it leads and kills that group after the grace
    period; without one, proc is killed.
    """
    try:
        return proc.communicate()
    finally:
        if proc.poll() is None:
            if timeout:
                proc.terminate()
            else:
                proc.kill()
            proc.wait()


def start_process(*args: str, **kwargs: Any) -> subprocess.Popen[str]:
    """Start args in ROOT and hand it back once it has outlived its first 100 ms; an earlier exit raises, whatever
    its status: a caller wants a live process, and a server or profiler that returned already has none.
    """
    proc = subprocess.Popen(args, cwd=ROOT, text=True, **kwargs)
    log.debug("run command: %s", shlex.join(args))
    try:
        deadline = time.monotonic() + 0.1
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log.error(
                    "exited within 100 ms: r=%d %s", proc.returncode, shlex.join(args)
                )
                raise subprocess.CalledProcessError(proc.returncode, args)
            time.sleep(0.01)
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise
    return proc


def wait_or_dump(proc: subprocess.Popen[str], target: str, timeout: int | None) -> None:
    """Wait for proc; past timeout send it SIGQUIT, so its crash dumper prints the threads and fibers, then
    SIGKILL it after the grace period and raise TimeoutExpired. A caller that profiles proc by pid uses this in place
    of a timeout prefix, whose pid would be the timeout command's.
    """
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        # A proc that exits right at the deadline finished its run.
        if proc.poll() is not None:
            return
        log.error("%s stalled past %ds - dumping stacks", target, timeout)
        proc.send_signal(signal.SIGQUIT)
        try:
            proc.wait(timeout=_DUMP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        raise


def start_server(
    *args: str, host: str, port: int, **kwargs: Any
) -> subprocess.Popen[str]:
    """Start args with start_process and hand it back once host:port accepts a TCP connection; a server that
    does not listen within 5 s is killed and fails the run.
    """
    server = start_process(*args, **kwargs)
    try:
        _wait_for_tcp_port(host, port)
    except BaseException:
        server.kill()
        server.wait()
        raise
    return server


def _wait_for_tcp_port(host: str, port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.05)
    log.error("%s:%d did not accept connections within %.0fs", host, port, timeout)
    sys.exit(1)


def cpu_split(server_cpus: str = "", client_cpus: str = "") -> tuple[str, str]:
    """The taskset lists for a server and its client: the given ones, else the lower and upper halves of the
    machine.
    """
    cpu_count = os.cpu_count() or 2
    half = max(1, cpu_count // 2)
    return server_cpus or f"0-{half - 1}", client_cpus or f"{half}-{cpu_count - 1}"


def verbose_flags() -> list[str]:
    """The --verbose a perf binary takes when bb itself runs verbose, else nothing."""
    return ["--verbose"] if log.isEnabledFor(logging.DEBUG) else []
