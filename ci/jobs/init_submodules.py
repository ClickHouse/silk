import subprocess

from praktika.info import Info

COMMON_SUBMODULES = [
    "contrib/benchmark",
    "contrib/bpftool",
    "contrib/cxxopts",
    "contrib/googletest",
    "contrib/libbacktrace",
    "contrib/libbpf",
    "contrib/librseq",
    "contrib/liburing",
]

# The submodules a build variant needs beyond the common set, restored from the
# submodule cache like them.
EXTRA_SUBMODULES_BY_BUILD = {
    "release": ["contrib/poco", "contrib/jemalloc"],
    "tsan": ["contrib/poco"],
    "asan": ["contrib/poco"],
    "ubsan": ["contrib/poco"],
}

# llvm-project is pinned update=none in .gitmodules and is absent from the
# submodule cache; --checkout overrides that and fetches it on demand.
UNCACHED_SUBMODULES_BY_BUILD = {
    "msan": ["contrib/llvm-project"],
}


def run(*args):
    print("+", " ".join(args), flush=True)
    subprocess.run(args, check=True)


def checkout_submodules(paths, force=False):
    fetch_flag = "--checkout" if force else "--no-fetch"
    run(
        "git",
        "submodule",
        "update",
        "--init",
        fetch_flag,
        "--depth=1",
        "--jobs",
        "8",
        *paths,
    )


def checkout_cached_submodules(paths):
    """Check out paths from the restored submodule cache, or fetch their pinned commits when no cache was restored."""
    try:
        checkout_submodules(paths)
    except subprocess.CalledProcessError:
        # A workflow with enable_cache=False, such as the nightly, restores no submodule cache.
        checkout_submodules(paths, force=True)


def fetch_pinned_submodule(path):
    """Shallow-fetch only the superproject-pinned commit of an uncached submodule.

    `git submodule update --checkout --depth=1` on a fresh clone first fetches the
    submodule's default branch, then fetches the pinned commit separately. At depth 1
    the two share no history, so for a huge repo like llvm-project its whole tree is
    transferred twice. Fetching just the pinned commit transfers it once, which GitHub
    allows (uploadpack.allowAnySHA1InWant). Falls back to the plain clone-then-fetch
    if the direct fetch is unsupported or the commit is unreachable.
    """
    url = subprocess.run(
        ["git", "config", "--file", ".gitmodules", f"submodule.{path}.url"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    sha = subprocess.run(
        ["git", "ls-tree", "HEAD", "--", path],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()[2]
    try:
        run("git", "submodule", "init", "--", path)
        run("rm", "-rf", path, f".git/modules/{path}")
        run("git", "init", "-q", path)
        run("git", "-C", path, "remote", "add", "origin", url)
        run("git", "-C", path, "fetch", "--depth=1", "origin", sha)
        run("git", "-C", path, "checkout", "-q", "--detach", "FETCH_HEAD")
    except subprocess.CalledProcessError:
        run("rm", "-rf", path, f".git/modules/{path}")
        checkout_submodules([path], force=True)


if __name__ == "__main__":
    job_name = Info().job_name

    run("git", "submodule", "sync")
    checkout_cached_submodules(COMMON_SUBMODULES)

    for build, paths in EXTRA_SUBMODULES_BY_BUILD.items():
        if f"({build})" in job_name:
            checkout_cached_submodules(paths)

    for build, paths in UNCACHED_SUBMODULES_BY_BUILD.items():
        if f"({build})" in job_name:
            for path in paths:
                fetch_pinned_submodule(path)
