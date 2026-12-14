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


def _unique(paths: List[str]) -> List[str]:
    seen: List[str] = []
    for path in paths:
        if path not in seen:
            seen.append(path)
    return seen


def _files_info(label: str, paths: List[str]) -> Optional[str]:
    if not paths:
        return None
    lines = [f"{label}: {len(paths)} file(s) need reformatting:"]
    lines += [f"  {path}" for path in paths]
    lines.append("")
    lines.append("Run `./bb fmt` to apply.")
    return "\n".join(lines)


def clang_format_info_extractor(output: str) -> Optional[str]:
    """Name the files clang-format wants to reformat, or None to defer."""
    return _files_info("clang-format", _unique(_CLANG_FORMAT_RE.findall(output)))


def black_info_extractor(output: str) -> Optional[str]:
    """Name the files black wants to reformat, or None to defer."""
    return _files_info("black", _unique(_BLACK_DIFF_RE.findall(output)))


if __name__ == "__main__":
    results = [
        Result.from_commands_run(
            name="clang-format",
            command="./bb fmt --check --lang cpp",
            info_extractor=clang_format_info_extractor,
        ),
        Result.from_commands_run(
            name="black",
            command="./bb fmt --check --lang python",
            info_extractor=black_info_extractor,
        ),
        Result.from_commands_run(
            name="mypy",
            command="./bb lint",
        ),
    ]
    Result.create_from(results=results).complete_job()
