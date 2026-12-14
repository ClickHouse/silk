import sys

from praktika.result import Result

# Build variant to the bb flags that select preset and sanitizer.
_BUILD_FLAGS = {
    "debug": "-b debug",
    "release": "-b release",
    "tsan": "-b release -s thread",
    "asan": "-b release -s address",
    "ubsan": "-b release -s undefined",
    "msan": "-b release -s memory",
}

# The optional components each variant configures; the sanitizer builds skip
# jemalloc, and the MSan build skips Poco too.
_COMPONENTS = {
    "debug": [],
    "release": ["poco", "jemalloc", "lto"],
    "tsan": ["poco"],
    "asan": ["poco"],
    "ubsan": ["poco"],
    "msan": [],
}


def _get_commands(build):
    """The (step name, shell command, needed, info_extractor) tuples the variant runs, in order; a failed needed step
    leaves nothing for the steps after it to run. The info_extractor condenses a failed step's output into the result,
    or None for the generic head+tail trim.
    """
    bb = f"./bb {_BUILD_FLAGS[build]}"
    components = _COMPONENTS[build]
    commands = []

    if components:
        flags = " ".join(f"--build-{component}" for component in components)
        commands.append(("Configure", f"{bb} configure {flags}", True, None))

    commands.append(("Build", f"{bb} build", True, Result.cpp_build_info_extractor))
    commands.append(("Test", f"{bb} test", False, None))
    commands.append(("Bench", f"{bb} bench", False, None))
    # http-perf is built only with Poco.
    perf_targets = "file net http" if "poco" in components else "file net"
    commands.append(("Perf", f"{bb} perf {perf_targets}", False, None))
    return commands


def main():
    build = sys.argv[1]
    results = []
    for name, command, needed, info_extractor in _get_commands(build):
        result = Result.from_commands_run(
            name=name, command=[command], info_extractor=info_extractor
        )
        results.append(result)
        if needed and not result.is_ok():
            break
    Result.create_from(results=results).complete_job()


if __name__ == "__main__":
    main()
