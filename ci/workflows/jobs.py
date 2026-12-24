from praktika import Artifact, Job
from ci.settings.settings import RunnerLabels

COVERAGE_HTML_ARTIFACT = Artifact.Config(
    type=Artifact.Type.S3,
    name="coverage-html",
    path="ci/tmp/coverage-html.tar.gz",
)

FMT_JOB = Job.Config(
    name="Formatting",
    runs_on=[RunnerLabels.ARM_2CPU_4G],
    command="python3 ./ci/jobs/fmt_job.py",
    digest_config=Job.CacheDigestConfig(
        include_paths=["src", "include", "bb", "ci"],
    ),
)

CODE_REVIEW_JOB = Job.Config(
    name="Code Review",
    runs_on=[RunnerLabels.ARM_2CPU_4G_BEDROCK],
    command=(
        "python3 -I -m praktika review --provider bedrock-openai "
        "--model global.openai.gpt-6.1-sol --reasoning-effort xhigh "
        "--timeout 360 "
        "--prompt ./ci/prompts/code_review.md "
        "--approve-up-to P2 --request-changes-on P1"
    ),
    enable_gh_auth=True,
)

# The vendored code and CMake wrappers under contrib enter the digest by path; the
# submodules themselves enter through their pinned SHAs, and .gitmodules decides how
# each one is checked out - a change to it builds different tests without touching a
# source path.
_TEST_INPUTS = [
    "src",
    "include",
    "CMakeLists.txt",
    "CMakePresets.json",
    "contrib",
    ".gitmodules",
    "bb",
    "ci/commands",
    "ci/jobs/init_submodules.py",
]

TEST_DIGEST = Job.CacheDigestConfig(
    include_paths=[*_TEST_INPUTS, "ci/jobs/test_job.py"],
    with_git_submodules=True,
)

COVERAGE_DIGEST = Job.CacheDigestConfig(
    include_paths=[*_TEST_INPUTS, "ci/jobs/coverage_job.py"],
    with_git_submodules=True,
)

CHECKOUT_TEST_SUBMODULES = "python3 ./ci/jobs/init_submodules.py"

TEST_ARM = Job.Config(
    name="Test ARM",
    runs_on=[RunnerLabels.ARM_16CPU_32G],
    command="python3 ./ci/jobs/test_job.py {PARAMETER}",
    needs_submodules=True,
    pre_hooks=[CHECKOUT_TEST_SUBMODULES],
    timeout=2 * 3600,
    digest_config=TEST_DIGEST,
)

TEST_AMD = Job.Config(
    name="Test AMD",
    runs_on=[RunnerLabels.AMD_16CPU_32G],
    command="python3 ./ci/jobs/test_job.py {PARAMETER}",
    needs_submodules=True,
    pre_hooks=[CHECKOUT_TEST_SUBMODULES],
    timeout=2 * 3600,
    digest_config=TEST_DIGEST,
)

# The coverage report: the unit suite over the instrumented debug tree, on amd64 only. The plain debug variant runs
# the suite, the benchmarks and the perf targets on both architectures.
COVERAGE_JOB = Job.Config(
    name="Coverage",
    runs_on=[RunnerLabels.AMD_16CPU_32G],
    command="python3 ./ci/jobs/coverage_job.py",
    needs_submodules=True,
    pre_hooks=[CHECKOUT_TEST_SUBMODULES],
    timeout=2 * 3600,
    digest_config=COVERAGE_DIGEST,
)

BUILD_VARIANTS = [
    Job.ParamSet(parameter="debug"),
    Job.ParamSet(parameter="release"),
    Job.ParamSet(parameter="tsan"),
    Job.ParamSet(parameter="asan"),
    Job.ParamSet(parameter="ubsan"),
    Job.ParamSet(parameter="msan"),
]

PUBLISH_COVERAGE_REPORT_JOB = Job.Config(
    name="Publish Coverage Report",
    runs_on=[RunnerLabels.AMD_2CPU_4G],
    command="python3 ./ci/jobs/deploy_pages.py",
    requires=[COVERAGE_HTML_ARTIFACT.name],
    timeout=30 * 60,
    enable_gh_auth=True,
)

REBUILD_CLICKHOUSE_PUBLIC_JOB = Job.Config(
    name="Rebuild clickhouse-public",
    runs_on=[RunnerLabels.ARM_2CPU_4G],
    command="python3 ./ci/jobs/rebuild_clickhouse_public.py",
    timeout=15 * 60,
    enable_gh_auth=True,
)
