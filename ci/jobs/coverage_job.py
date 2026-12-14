import argparse
import re
from typing import Optional

from praktika.result import Result

# gen_coverage_report logs "coverage: lines H/V (P%), branches H/V (P%)".
_COVERAGE_SUMMARY_RE = re.compile(r"coverage: lines \d+/\d+ .*", re.M)


def _coverage_info_extractor(output: str) -> Optional[str]:
    """Show the build failure on a red run, else the coverage summary line."""
    build = Result.cpp_build_info_extractor(output)
    if build is not None:
        return build
    summary = _COVERAGE_SUMMARY_RE.search(output)
    return summary.group(0) if summary else None


def _parse_args():
    parser = argparse.ArgumentParser(
        description="Run the unit suite over the coverage-instrumented tree and report its coverage."
    )
    parser.add_argument(
        "--package",
        action="store_true",
        help="package the coverage HTML for the job that publishes it",
    )
    return parser.parse_args()


def main():
    args = _parse_args()
    # bb builds the coverage tree only through test --coverage; a failed run leaves no report to package.
    steps = [("Build and test", "./bb test --coverage", _coverage_info_extractor)]
    if args.package:
        steps.append(
            (
                "Package coverage HTML",
                "mkdir -p ci/tmp && "
                "tar -C build/debug-coverage/html -czf ci/tmp/coverage-html.tar.gz .",
                None,
            )
        )

    results = []
    for name, command, info_extractor in steps:
        result = Result.from_commands_run(
            name=name,
            command=[command],
            info_extractor=info_extractor,
            with_info=info_extractor is not None,
        )
        results.append(result)
        if not result.is_ok():
            break
    Result.create_from(results=results).complete_job()


if __name__ == "__main__":
    main()
