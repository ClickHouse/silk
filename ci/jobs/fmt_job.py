import re
from typing import List, Optional

from praktika.result import Result

# clang-format --dry-run flags each misformatted region with:
#   <file>:<line>:<col>: <severity>: code should be clang-formatted [-Wclang-format-violations]
# --Werror (what `./bb fmt --check --lang cpp` passes) raises the severity to
# error:; a bare --dry-run keeps it at warning:. Match both.
_CLANG_FORMAT_RE = re.compile(
    r"^(.+?):\d+:\d+: (?:warning|error): .*\[-Wclang-format-violations\]", re.M
)
# black --check --diff heads each file's unified diff with "--- <path>\t<mtime>".
_BLACK_DIFF_RE = re.compile(r"^--- (.+?)\t", re.M)
# black --version prints "black, <version> (compiled: yes)".
_BLACK_VERSION_RE = re.compile(r"^black, (\S+)", re.M)
# bb logs each framing line as "<ts> [LEVEL] <file>:<line>: <msg>".
_TOOL_LOG_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[.,]\d+ \[")


def _unique(paths: List[str]) -> List[str]:
    seen: List[str] = []
    for path in paths:
        if path not in seen:
            seen.append(path)
    return seen


def _strip_tool_log(output: str) -> str:
    """Drop bb's framing log lines, keeping only the formatter's own output.

    bb logs each line as "<ts> [LEVEL] <file>:<line>: <msg>", including a
    command-failed line that echoes every checked file. The formatter's own
    diagnostics carry no timestamp, so dropping the timestamped lines removes
    that noise.
    """
    kept = [line for line in output.splitlines() if not _TOOL_LOG_RE.match(line)]
    return "\n".join(kept).strip()


def _violation_info(label: str, files: List[str], body: str) -> Optional[str]:
    """A file-count header over the formatter's own output, or None to defer.

    The formatter already points at the exact problem - black --check --diff
    prints a unified diff, clang-format --dry-run prints each offending line
    with a caret - so show that rather than condensing it to a file list.
    """
    if not files:
        return None
    header = (
        f"{label}: {len(files)} file(s) need reformatting. Run `./bb fmt` to apply:"
    )
    return f"{header}\n\n{body.strip()}"


def clang_format_info_extractor(output: str) -> Optional[str]:
    """Surface clang-format's violations, or None to defer."""
    files = _unique(_CLANG_FORMAT_RE.findall(output))
    return _violation_info("clang-format", files, _strip_tool_log(output))


def black_info_extractor(output: str) -> Optional[str]:
    """Surface black's reformatting diff tagged with the black version."""
    version = _BLACK_VERSION_RE.search(output)
    label = f"black {version.group(1)}" if version else "black"
    cleaned = _strip_tool_log(output)
    diff = _BLACK_DIFF_RE.search(cleaned)
    body = cleaned[diff.start() :] if diff else cleaned
    return _violation_info(label, _unique(_BLACK_DIFF_RE.findall(cleaned)), body)


if __name__ == "__main__":
    results = [
        Result.from_commands_run(
            name="clang-format",
            command="./bb fmt --check --lang cpp",
            info_extractor=clang_format_info_extractor,
        ),
        Result.from_commands_run(
            name="black",
            command=["black --version", "./bb fmt --check --lang python"],
            info_extractor=black_info_extractor,
        ),
        Result.from_commands_run(
            name="mypy",
            command="./bb lint",
        ),
    ]
    Result.create_from(results=results).complete_job()
