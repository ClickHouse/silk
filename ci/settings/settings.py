class RunnerLabels:
    ARM_2CPU_4G = "arm_2cpu_4g"
    AMD_2CPU_4G = "amd_2cpu_4g"
    ARM_16CPU_32G = "arm_16cpu_32g"
    AMD_16CPU_32G = "amd_16cpu_32g"
    ARM_2CPU_4G_BEDROCK = "arm_2cpu_4g_bedrock"
    # 4cpu_8g tier (c8g.xlarge / c7a.xlarge). Jobs run here instead of the 2cpu
    # pools: the 2cpu c7g.large (Graviton3) arm boxes presumably hit the
    # intermittent ENA-NIC-at-boot failure (network-dead zombie runners). The old
    # 2cpu labels are kept so in-flight PRs still resolve their runners.
    ARM_4CPU_8G = "arm_4cpu_8g"
    AMD_4CPU_8G = "amd_4cpu_8g"
    ARM_4CPU_8G_BEDROCK = "arm_4cpu_8g_bedrock"


PROJECT_NAME = "silk"
PROJECT_SLUG = "silk"
MAIN_BRANCH = "main"

CI_CONFIG_RUNS_ON = [RunnerLabels.ARM_4CPU_8G]

AWS_REGION = "eu-north-1"
AWS_ACCOUNT_ID = "420943511422"
AWS_PROFILE = "Box"

S3_ARTIFACT_BUCKET = f"{PROJECT_SLUG}-artifacts-{AWS_REGION}"
S3_REPORT_BUCKET = S3_ARTIFACT_BUCKET
CACHE_S3_PATH = f"{S3_ARTIFACT_BUCKET}/ci_cache"
ENABLE_SUBMODULE_CACHE = True
ENABLE_S3_REPO_SNAPSHOT = True
S3_BUCKET_TO_HTTP_ENDPOINT = {
    S3_REPORT_BUCKET: f"{S3_REPORT_BUCKET}.s3.amazonaws.com",
}

USE_CUSTOM_GH_AUTH = True
GH_AUTH_LAMBDA_NAME = f"{PROJECT_SLUG}-gh-token"
GH_AUTH_LAMBDA_REGION = AWS_REGION
PRAKTIKA_BASE_VENV = "praktika-runtime"
