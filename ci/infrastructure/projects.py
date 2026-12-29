from ci.settings.settings import PROJECT_NAME
from ci.infrastructure import image_builder
from praktika.infrastructure import Components, ImageBuilder, Storage, VPC
from praktika.infrastructure.cloud import CloudInfrastructure

_PRAKTIKA_PACKAGE_BASE_URL = (
    "https://praktika-artifacts-eu-north-1.s3.amazonaws.com/packages"
)
_PRAKTIKA_VERSION = "0.1.35.dev0+g7aba2997b478"
_VERSION_URL = _PRAKTIKA_VERSION.replace("+", "%2B")
_PRAKTIKA_WHL = f"{_PRAKTIKA_PACKAGE_BASE_URL}/praktika-{_VERSION_URL}-py3-none-any.whl"
_PRAKTIKA_CONTROLLER_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/praktika_controller-{_VERSION_URL}-py3-none-any.whl"
)


def _silk_ci_dependencies_component():
    return {
        "name": "silk-ci-dependencies",
        "platform": "Linux",
        "description": "Install Silk CI toolchains and build dependencies",
        "commands": [
            "export DEBIAN_FRONTEND=noninteractive",
            # Stop stock Ubuntu background apt upgrades from holding the dpkg
            # lock - both during this build (racing our own apt-get) and, once
            # the AMI is baked, at runner boot (racing the controller start).
            (
                "echo 'DPkg::Lock::Timeout \"120\";' "
                "> /etc/apt/apt.conf.d/99praktika-lock-timeout"
            ),
            (
                "systemctl disable --now apt-daily.timer apt-daily-upgrade.timer "
                "unattended-upgrades.service || true"
            ),
            "systemctl stop apt-daily.service apt-daily-upgrade.service || true",
            (
                "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=60 "
                "purge -y unattended-upgrades || true"
            ),
            (
                "wget -qO- https://apt.llvm.org/llvm-snapshot.gpg.key "
                "> /etc/apt/trusted.gpg.d/apt.llvm.org.asc"
            ),
            (
                '. /etc/os-release && echo "deb http://apt.llvm.org/'
                '${VERSION_CODENAME}/ llvm-toolchain-${VERSION_CODENAME}-21 main" '
                "> /etc/apt/sources.list.d/llvm-21.list"
            ),
            (
                "wget -qO- https://apt.kitware.com/keys/"
                "kitware-archive-latest.asc > /etc/apt/trusted.gpg.d/kitware.asc"
            ),
            (
                '. /etc/os-release && echo "deb https://apt.kitware.com/ubuntu/ '
                '${VERSION_CODENAME} main" > /etc/apt/sources.list.d/kitware.list'
            ),
            (
                "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=60 "
                "install -y software-properties-common"
            ),
            "add-apt-repository -y ppa:ubuntu-toolchain-r/test",
            "apt-get -o DPkg::Lock::Timeout=60 update -q",
            (
                "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=60 "
                "install -y clang-21 clang-format-21 black mypy llvm-21 cmake "
                "libstdc++-13-dev ninja-build ccache gdb libboost-dev "
                "libdouble-conversion-dev libelf-dev zlib1g-dev"
            ),
        ],
    }


def _silk_ci_image_test_component():
    return image_builder.create_image_test_component(
        name="silk-ci-image-test",
        description="Validate Silk CI toolchains and build dependencies",
        commands=[
            "test -d /opt/praktika/work",
            "test -w /opt/praktika/work",
            "test -x /usr/bin/clang-21",
            "test -x /usr/bin/clang-format-21",
            "test -x /usr/bin/black",
            "test -x /usr/bin/mypy",
            "test -x /usr/bin/cmake",
            "test -x /usr/bin/ninja",
            "test -x /usr/bin/ccache",
            "test -x /usr/bin/gdb",
            "clang-21 --version",
            "clang-format-21 --version",
            "black --version",
            "mypy --version",
            "cmake --version",
            "ninja --version",
            "ccache --version",
            "gdb --version",
            (
                "for package in llvm-21 libstdc++-13-dev gdb libboost-dev "
                "libdouble-conversion-dev libelf-dev zlib1g-dev; do "
                "dpkg-query -W -f='${Status}\\n' \"$package\" "
                "| grep -qx 'install ok installed'; done"
            ),
        ],
    )


def _praktika_controller_image_test_component():
    controller = "praktika-controller"
    start_script = f"/usr/local/bin/${{controller}}-start"
    service_unit = f"/etc/systemd/system/${{controller}}.service"
    return image_builder.create_image_test_component(
        name="silk-praktika-controller-image-test",
        description="Validate Praktika controller runtime and boot wiring",
        commands=[
            f'controller={controller}; command -v "$controller"',
            # `python3` (not a pinned minor) so this passes on both the frozen
            # Ubuntu AMI and Ubuntu 26.04 (system python3 == 3.14).
            (f"controller={controller}; " 'python3 -m pip show "$controller"'),
            f"controller={controller}; test -x {start_script}",
            f"controller={controller}; bash -n {start_script}",
            f"controller={controller}; test -f {service_unit}",
            (
                f"controller={controller}; "
                f'grep -qx "ExecStart={start_script}" {service_unit}'
            ),
            (
                f"controller={controller}; "
                f'grep -qx "StandardOutput=append:/var/log/${{controller}}.log" {service_unit}'
            ),
            (
                f"controller={controller}; "
                f'grep -qx "StandardError=append:/var/log/${{controller}}.log" {service_unit}'
            ),
            (
                "test -x /usr/local/bin/praktika-configure-cloudwatch-agent "
                "&& bash -n /usr/local/bin/praktika-configure-cloudwatch-agent"
            ),
            "test -x /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl",
        ],
    )


def _silk_ci_image_components():
    return [
        _silk_ci_dependencies_component(),
        _silk_ci_image_test_component(),
        _praktika_controller_image_test_component(),
    ]


def _praktika_launch_user_data():
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -xeuo pipefail",
            "/usr/local/bin/praktika-configure-cloudwatch-agent",
            "/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -c file:/etc/praktika/amazon-cloudwatch-agent.json -s",
            "systemctl enable --now praktika-controller",
            "",
        ]
    )


# Bump on any change to the image content (OS packages, the baked venv, the
# controller contract, or the Silk components) so AWS re-bakes a fresh AMI.
image_recipe_version = "1.1.4"

_RUNTIME_BASE_VENV = "praktika-runtime"


def _runtime_prebuilt_venvs():
    return [
        ImageBuilder.PrebuiltVenv(
            name=_RUNTIME_BASE_VENV,
            packages=[f"praktika[infrastructure] @ {_PRAKTIKA_WHL}"],
            description="Silk CI runtime venv: Praktika (+infrastructure extra)",
        ),
    ]


def _builder(name, instance_types):
    return image_builder.build_ubuntu_image(
        name=name,
        version=image_recipe_version,
        instance_types=instance_types,
        controller_package=_PRAKTIKA_CONTROLLER_WHL,
        prebuilt_venvs=_runtime_prebuilt_venvs(),
        components=_silk_ci_image_components(),
    )


def _image_builders():
    return [
        _builder(name="ci-arm64-image", instance_types=["c8g.xlarge"]),
        _builder(name="ci-x86_64-image", instance_types=["c7a.xlarge"]),
    ]


_GH_TOKEN_MINTER = Components.GitHubTokenMinter(
    permissions={
        "checks": "write",
        "contents": "write",
        "issues": "write",
        "metadata": "read",
        "pages": "write",
        "pull_requests": "write",
        "statuses": "write",
    },
    repositories=[PROJECT_NAME],
)
_IMAGE_BUILDERS = _image_builders()
_IMAGE_BUILDERS_BY_NAME = {builder.name: builder for builder in _IMAGE_BUILDERS}

# The Code Review job (`praktika review`) calls an OpenAI model on Bedrock via
# the Converse API, which requires bedrock:InvokeModel. Only the dedicated
# code-review runner pool below carries this grant (scoped to Bedrock
# foundation-model / inference-profile resources) - general job runners stay
# Bedrock-less, so an arbitrary job cannot reach the model API.
_CODE_REVIEW_BEDROCK_IAM_STATEMENT = {
    "Sid": "BedrockRuntimeInference",
    "Effect": "Allow",
    "Action": ["bedrock:InvokeModel"],
    "Resource": [
        "arn:aws:bedrock:*::foundation-model/*",
        "arn:aws:bedrock:*:*:inference-profile/*",
    ],
}

PROJECTS = [
    CloudInfrastructure.Config(
        name=PROJECT_NAME,
        min_praktika_version="0.1.9",
        vpcs=[
            VPC.Config(
                subnets=[
                    VPC.Subnet(availability_zone="eu-north-1a"),
                ],
            )
        ],
        storages=[
            Storage.Config(
                name="artifacts-eu-north-1",
                retention_days=30,
                public=True,
            ),
        ],
        report_pages=[Components.report_page_config],
        image_builders=_IMAGE_BUILDERS,
        github_token_minters=[_GH_TOKEN_MINTER],
        orchestrator_pool=Components.OrchestratorPool(
            instance_type="t4g.xlarge",
            scaling=Components.OrchestratorPool.Scaling.Auto,
            size=0,
            max_size=50,
            volume_size_gb=100,
            capacity_reserve=1,
            image_builder=_IMAGE_BUILDERS_BY_NAME["ci-arm64-image"],
            ext={"allowed_push_branches": ["main"]},
            user_data=_praktika_launch_user_data(),
        ),
        runner_pools=[
            Components.RunnerPool(
                name="arm_2cpu_4g",
                instance_type="c7g.large",
                scaling=Components.RunnerPool.Scaling.Auto,
                size=0,
                max_size=50,
                volume_size_gb=100,
                # No warm reserve: jobs moved to arm_4cpu_8g (which now carries the
                # Config-gate reserve). Kept only so in-flight PRs on the old label
                # still scale up on demand; no point keeping a warm c7g.large box.
                image_builder=_IMAGE_BUILDERS_BY_NAME["ci-arm64-image"],
                allowed_ssm_parameters=[],
                user_data=_praktika_launch_user_data(),
                allowed_secrets=[],
                allowed_s3_prefixes=["artifacts-eu-north-1"],
                allow_all_ssm_parameters=False,
                allow_all_secrets=False,
                allow_all_s3_prefixes=False,
                allow_ssm_debug=False,
                # Ship kernel/OOM/systemd-kill evidence for the controller to
                # the /silk/praktika-system CloudWatch stream; see praktika
                # docs/logging.md.
                ext={"system_logs": True},
            ),
            Components.RunnerPool(
                name="amd_2cpu_4g",
                instance_type="c7a.large",
                scaling=Components.RunnerPool.Scaling.Auto,
                size=0,
                max_size=50,
                volume_size_gb=100,
                image_builder=_IMAGE_BUILDERS_BY_NAME["ci-x86_64-image"],
                allowed_ssm_parameters=[],
                user_data=_praktika_launch_user_data(),
                allowed_secrets=[],
                allowed_s3_prefixes=["artifacts-eu-north-1"],
                allow_all_ssm_parameters=False,
                allow_all_secrets=False,
                allow_all_s3_prefixes=False,
                allow_ssm_debug=False,
                # Ship kernel/OOM/systemd-kill evidence for the controller to
                # the /silk/praktika-system CloudWatch stream; see praktika
                # docs/logging.md.
                ext={"system_logs": True},
            ),
            Components.RunnerPool(
                name="arm_16cpu_32g",
                instance_type="c7g.4xlarge",
                scaling=Components.RunnerPool.Scaling.Auto,
                size=0,
                max_size=50,
                volume_size_gb=100,
                image_builder=_IMAGE_BUILDERS_BY_NAME["ci-arm64-image"],
                allowed_ssm_parameters=[],
                user_data=_praktika_launch_user_data(),
                allowed_secrets=[],
                allowed_s3_prefixes=["artifacts-eu-north-1"],
                allow_all_ssm_parameters=False,
                allow_all_secrets=False,
                allow_all_s3_prefixes=False,
                allow_ssm_debug=False,
                # Ship kernel/OOM/systemd-kill evidence for the controller to
                # the /silk/praktika-system CloudWatch stream; see praktika
                # docs/logging.md.
                ext={"system_logs": True},
            ),
            Components.RunnerPool(
                name="amd_16cpu_32g",
                instance_type="c7a.4xlarge",
                scaling=Components.RunnerPool.Scaling.Auto,
                size=0,
                max_size=50,
                volume_size_gb=100,
                image_builder=_IMAGE_BUILDERS_BY_NAME["ci-x86_64-image"],
                allowed_ssm_parameters=[],
                user_data=_praktika_launch_user_data(),
                allowed_secrets=[],
                allowed_s3_prefixes=["artifacts-eu-north-1"],
                allow_all_ssm_parameters=False,
                allow_all_secrets=False,
                allow_all_s3_prefixes=False,
                allow_ssm_debug=False,
                # Ship kernel/OOM/systemd-kill evidence for the controller to
                # the /silk/praktika-system CloudWatch stream; see praktika
                # docs/logging.md.
                ext={"system_logs": True},
            ),
            # Dedicated pool for the AI Code Review job. Identical to arm_2cpu_4g,
            # plus a scoped bedrock:InvokeModel grant via ext["iam_statements"]
            # so only this pool's role can call the Bedrock model API.
            Components.RunnerPool(
                name="arm_2cpu_4g_bedrock",
                instance_type="c7g.large",
                scaling=Components.RunnerPool.Scaling.Auto,
                size=0,
                max_size=50,
                volume_size_gb=100,
                image_builder=_IMAGE_BUILDERS_BY_NAME["ci-arm64-image"],
                allowed_ssm_parameters=[],
                user_data=_praktika_launch_user_data(),
                allowed_secrets=[],
                allowed_s3_prefixes=["artifacts-eu-north-1"],
                allow_all_ssm_parameters=False,
                allow_all_secrets=False,
                allow_all_s3_prefixes=False,
                allow_ssm_debug=False,
                ext={
                    "system_logs": True,
                    "iam_statements": [_CODE_REVIEW_BEDROCK_IAM_STATEMENT],
                },
            ),
            # --- 4cpu_8g tier (c8g.xlarge / c7a.xlarge) ------------------------
            # The 2cpu_4g pools above run on c7g.large / c7a.large. The arm
            # c7g.large (Graviton3) boxes presumably hit the intermittent
            # primary-ENA-NIC bring-up failure at boot — network-dead "zombie"
            # runners that never start the controller yet pass EC2 status checks
            # and starve the pool. These larger c8g.xlarge (Graviton4) / c7a.xlarge
            # 4cpu_8g pools replace them for the active jobs. The 2cpu_4g pools are
            # kept (no longer targeted) so in-flight PRs still referencing the old
            # labels don't lose their runners; drop them in a later cleanup.
            Components.RunnerPool(
                name="arm_4cpu_8g",
                instance_type="c8g.xlarge",
                scaling=Components.RunnerPool.Scaling.Auto,
                size=0,
                max_size=50,
                volume_size_gb=100,
                # Keep one warm runner so the Config Workflow job, which gates
                # every pipeline, does not wait on a cold scale-up.
                capacity_reserve=1,
                image_builder=_IMAGE_BUILDERS_BY_NAME["ci-arm64-image"],
                allowed_ssm_parameters=[],
                user_data=_praktika_launch_user_data(),
                allowed_secrets=[],
                allowed_s3_prefixes=["artifacts-eu-north-1"],
                allow_all_ssm_parameters=False,
                allow_all_secrets=False,
                allow_all_s3_prefixes=False,
                allow_ssm_debug=False,
                ext={"system_logs": True},
            ),
            Components.RunnerPool(
                name="amd_4cpu_8g",
                instance_type="c7a.xlarge",
                scaling=Components.RunnerPool.Scaling.Auto,
                size=0,
                max_size=50,
                volume_size_gb=100,
                image_builder=_IMAGE_BUILDERS_BY_NAME["ci-x86_64-image"],
                allowed_ssm_parameters=[],
                user_data=_praktika_launch_user_data(),
                allowed_secrets=[],
                allowed_s3_prefixes=["artifacts-eu-north-1"],
                allow_all_ssm_parameters=False,
                allow_all_secrets=False,
                allow_all_s3_prefixes=False,
                allow_ssm_debug=False,
                ext={"system_logs": True},
            ),
            # Dedicated pool for the AI Code Review job (4cpu_8g), with the same
            # scoped bedrock:InvokeModel grant as arm_2cpu_4g_bedrock.
            Components.RunnerPool(
                name="arm_4cpu_8g_bedrock",
                instance_type="c8g.xlarge",
                scaling=Components.RunnerPool.Scaling.Auto,
                size=0,
                max_size=50,
                volume_size_gb=100,
                image_builder=_IMAGE_BUILDERS_BY_NAME["ci-arm64-image"],
                allowed_ssm_parameters=[],
                user_data=_praktika_launch_user_data(),
                allowed_secrets=[],
                allowed_s3_prefixes=["artifacts-eu-north-1"],
                allow_all_ssm_parameters=False,
                allow_all_secrets=False,
                allow_all_s3_prefixes=False,
                allow_ssm_debug=False,
                ext={
                    "system_logs": True,
                    "iam_statements": [_CODE_REVIEW_BEDROCK_IAM_STATEMENT],
                },
            ),
        ],
    )
]
