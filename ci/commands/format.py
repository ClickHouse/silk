import glob
import os
import re
import shlex
import shutil
import subprocess
import sys

from ci.commands.process import ROOT, log, run

_CLANG_FORMAT_MAJOR = 21


def _find_clang_format() -> str:
    """The clang-format binary of the required major version, the versioned name first."""
    rejected: list[str] = []
    for command in (f"clang-format-{_CLANG_FORMAT_MAJOR}", "clang-format"):
        path = shutil.which(command)
        if not path:
            continue
        args = [command, "--version"]
        log.debug("run command: %s", shlex.join(args))
        result = subprocess.run(args, capture_output=True, text=True, check=False)
        match = re.search(r"clang-format version (\d+)", result.stdout)
        if match and int(match.group(1)) == _CLANG_FORMAT_MAJOR:
            return path
        rejected.append(
            f"r={result.returncode} {path}: {(result.stdout or result.stderr).strip()}"
        )
    log.error(
        "clang-format %d not found: %s",
        _CLANG_FORMAT_MAJOR,
        "; ".join(rejected) or "none on PATH",
    )
    sys.exit(1)


def _fmt_cpp(check: bool) -> None:
    sources = glob.glob(os.path.join(ROOT, "src/**/*.[ch]"), recursive=True)
    sources += glob.glob(os.path.join(ROOT, "src/**/*.cpp"), recursive=True)
    sources += glob.glob(os.path.join(ROOT, "include/**/*.h"), recursive=True)
    args = [_find_clang_format()]
    args += ["--dry-run", "--Werror"] if check else ["-i"]
    run(*args, *sources)


def _fmt_python(check: bool) -> None:
    # ci/tmp is praktika's work directory, not source.
    work_dir = os.path.join(ROOT, "ci/tmp/")
    sources = [os.path.join(ROOT, "bb")]
    sources += [
        path
        for path in glob.glob(os.path.join(ROOT, "ci/**/*.py"), recursive=True)
        if not path.startswith(work_dir)
    ]
    args = ["black", "--quiet"]
    if check:
        args += ["--check", "--diff"]
    run(*args, *sources)


def cmd_fmt(check: bool = False, lang: str = "all") -> None:
    if lang in ("all", "cpp"):
        _fmt_cpp(check)
    if lang in ("all", "python"):
        _fmt_python(check)
