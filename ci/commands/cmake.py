import contextlib
import fcntl
import os
import shutil
from dataclasses import dataclass
from typing import Iterator

from ci.commands.coverage import gen_coverage_report
from ci.commands.process import ROOT, log, run

# Every configure and build holds this lock shared; bb clean holds it exclusively and keeps the file.
_BUILD_LOCK = os.path.join(ROOT, "build/.lock")


@dataclass
class BuildParams:
    """The optional components configure turns on."""

    poco: bool = False
    aws: bool = False
    jemalloc: bool = False
    lto: bool = False
    no_trace: bool = False


def cmd_clean() -> None:
    build_dir = os.path.join(ROOT, "build")

    with _lock_file(
        _BUILD_LOCK, fcntl.LOCK_EX, "the bb runs that configure or build under build/"
    ):
        paths = [os.path.join(build_dir, name) for name in os.listdir(build_dir)]
        paths.remove(_BUILD_LOCK)

        for path in paths:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)

    if paths:
        log.info("removed the contents of %s", build_dir)
    else:
        log.info("nothing to clean")


def cmd_configure(preset: str, params: BuildParams) -> None:
    with _lock_tree(preset):
        _configure(preset, params)


@contextlib.contextmanager
def _lock_tree(preset: str) -> Iterator[None]:
    """Hold build/<preset> for one configure or build, so a concurrent bb run on the same preset, or a bb clean, waits
    for it."""
    with _lock_file(_BUILD_LOCK, fcntl.LOCK_SH, "bb clean"):
        with _lock_file(
            os.path.join(ROOT, f"build/{preset}.lock"),
            fcntl.LOCK_EX,
            f"another bb run on build/{preset}",
        ):
            yield


@contextlib.contextmanager
def _lock_file(path: str, operation: int, waited: str) -> Iterator[None]:
    """Hold an flock of operation on path; while another bb run holds a lock that conflicts, log that bb waits for
    waited."""
    os.makedirs(os.path.dirname(path), exist_ok=True)

    # flock needs no write access, so a lock file another user created still locks.
    with open(os.open(path, os.O_RDONLY | os.O_CREAT, 0o666)) as handle:
        try:
            fcntl.flock(handle, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("waiting for %s", waited)
            fcntl.flock(handle, operation)
        yield


def _configure(preset: str, params: BuildParams) -> None:
    build_dir = os.path.join(ROOT, f"build/{preset}")

    if os.path.exists(build_dir):
        shutil.rmtree(build_dir)

    args = ["cmake", "--preset", preset]
    if params.poco:
        args += ["-DBUILD_POCO=ON"]
    if params.aws:
        args += ["-DBUILD_AWS=ON"]
    if params.jemalloc:
        args += ["-DBUILD_JEMALLOC=ON"]
    if params.lto:
        args += ["-DLTO=ON"]
    if params.no_trace:
        args += ["-DSILK_TRACE=OFF"]
    run(*args)


def cmd_build(preset: str, targets: list[str] | None = None) -> None:
    with _lock_tree(preset):
        # A cancelled job can leave a tree without its cache, or with its cache but without build.ninja: the build
        # configures the first again and generates the second in place, keeping its cached options.
        build_dir = os.path.join(ROOT, f"build/{preset}")
        if not os.path.isfile(os.path.join(build_dir, "CMakeCache.txt")):
            log.info(
                "build/%s has no CMake cache: configuring it with no optional components",
                preset,
            )
            _configure(preset, BuildParams())
        elif not os.path.isfile(os.path.join(build_dir, "build.ninja")):
            log.info(
                "build/%s has no build.ninja: generating it from its cache", preset
            )
            run("cmake", "--preset", preset)
        args = ["cmake", "--build", "--preset", preset]
        for target in targets or []:
            args += ["--target", target]
        run(*args)


def cmd_test(
    preset: str,
    tests_regex: str | None = None,
    exclude_regex: str | None = None,
    show_only: bool = False,
    timeout: int = 0,
    repeat: str | None = None,
    coverage: bool = False,
    extra: list[str] | None = None,
) -> None:
    profiles_dir: str | None = None
    env: dict[str, str] | None = None
    if coverage:
        profiles_dir = os.path.join(ROOT, f"build/{preset}/profiles")
        if os.path.exists(profiles_dir):
            shutil.rmtree(profiles_dir)
        os.makedirs(profiles_dir)
        env = {
            **os.environ,
            "LLVM_PROFILE_FILE": os.path.join(profiles_dir, "%p.profraw"),
        }

    # A filter that matches nothing fails rather than reporting a green run of zero tests.
    args = [
        "ctest",
        "--preset",
        preset,
        "--parallel",
        str(os.cpu_count()),
        "--no-tests=error",
    ]
    if tests_regex:
        args += ["--tests-regex", tests_regex]
    if exclude_regex:
        args += ["--exclude-regex", exclude_regex]
    if show_only:
        args += ["--show-only"]
    if timeout:
        args += ["--timeout", str(timeout)]
    if repeat:
        args += ["--repeat", repeat]
    if extra:
        args += extra
    run(*args, env=env)

    if coverage:
        assert profiles_dir is not None
        gen_coverage_report(preset, profiles_dir)
