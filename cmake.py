# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
cmake.py – Shared tasks for CMake configure, build, install and CTest.

Context variables read from ctx (set in tasks.py or auto-discovered):
  ctx.source_dir         – project source root (default: project_root)
  ctx.build_dir_pattern  – build output directory pattern (default: {{project_root}}/build)
  ctx.install_dir        – install prefix (default: <project_root>/install)
  ctx.cmake_generator    – defaults to "Ninja" if available, else "Unix Makefiles"
  ctx.cmake_toolchain    – toolchain or compiler to use: "gcc" | "clang" | path to toolchain file (default: "gcc")
  ctx.cmake_args         – list of extra CMake configure arguments (default: [])
  ctx.build_type         – "Debug" | "Release" | "RelWithDebInfo" (default: "Debug")
  ctx.jobs               – parallel build jobs (default: half of CPU count)
  ctx.cmake_targets      – list of named targets; auto-discovered from app/ if unset
  ctx.apps_dir           – directory scanned for targets (default: "app")
"""
from __future__ import annotations

import multiprocessing
import os
import platform
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from tasks._core import (
    ctx,
    get_build_dir,
    get_install_dir,
    hook_point,
    normalize_build_type,
    shell,
    task,
)


# ---------------------------------------------------------------------------
# Module defaults – path-free values only; paths are deferred to bootstrap
# ---------------------------------------------------------------------------

def _total_ram_gb() -> int | None:
    """Return total physical RAM in GiB across Linux, Windows, and macOS."""
    try:
        import psutil
        return max(1, int(psutil.virtual_memory().total // (1024 ** 3)))
    except Exception:
        return None


def _default_jobs() -> int:
    half_cpus = max(1, multiprocessing.cpu_count() // 2)
    mem_gb = _total_ram_gb()
    if mem_gb is None:
        return half_cpus
    return min(half_cpus, max(2, mem_gb // 10))


def _default_link_jobs() -> int:
    mem_gb = _total_ram_gb()
    if mem_gb is None:
        return 2
    return max(1, min(3, mem_gb // 32))


def _defaults() -> None:
    ctx.setdefault("build_type", "Debug")
    ctx.setdefault("cmake_args", [])
    ctx.setdefault("cmake_toolchain", "" if sys.platform == "win32" else "gcc")
    ctx.setdefault("jobs", _default_jobs())
    ctx.setdefault("link_jobs", _default_link_jobs())
    ctx.setdefault("cmake_generator",
                   "Ninja" if shutil.which("ninja") else "Unix Makefiles")
    ctx.setdefault("use_ccache", True)


_defaults()


def get_toolchain_args() -> list[str]:
    """Return CMake arguments based on ctx.cmake_toolchain."""
    tc = ctx.get("cmake_toolchain", "gcc")
    if not tc:
        return []
    tc_str = str(tc).strip()
    tc_lower = tc_str.lower()
    if tc_lower == "clang":
        args = ["-DCMAKE_C_COMPILER=clang", "-DCMAKE_CXX_COMPILER=clang++"]
    elif tc_lower == "gcc":
        args = ["-DCMAKE_C_COMPILER=gcc", "-DCMAKE_CXX_COMPILER=g++"]
    elif Path(tc_str).is_file():
        args = [f"-DCMAKE_TOOLCHAIN_FILE={tc_str}"]
    else:
        args = [f"-DCMAKE_C_COMPILER={tc_str}", f"-DCMAKE_CXX_COMPILER={tc_str}++"]

    if ctx.get("use_ccache", True) and shutil.which("ccache"):
        args.extend([
            "-DCMAKE_C_COMPILER_LAUNCHER=ccache",
            "-DCMAKE_CXX_COMPILER_LAUNCHER=ccache",
        ])

    existing = " ".join(ctx.get("cmake_args", []))
    return [a for a in args if a.split("=")[0] not in existing]


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

def apply_build_variant(variant: str = "") -> None:
    """Validate and apply a project build variant (via build_variants or build_variant_<name>())."""
    if not variant:
        return
    supported = ctx.get("supported_variants")
    if supported is not None and variant not in supported:
        print(f"[cmake] Error: unsupported variant '{variant}'. Supported: {', '.join(supported)}", file=sys.stderr)
        sys.exit(1)

    ctx["build_variant"] = variant
    applied = ctx.setdefault("_applied_build_variants", set())
    if variant in applied:
        return
    applied.add(variant)

    variant_args = (ctx.get("build_variants") or {}).get(variant)
    if variant_args:
        existing = list(ctx.get("cmake_args", []))
        for a in variant_args:
            if a not in existing:
                existing.append(a)
        ctx.cmake_args = existing

    proj_mod = ctx.get("_project_module")
    hook_fn = getattr(proj_mod, f"build_variant_{variant}", None) if proj_mod else None
    if callable(hook_fn):
        hook_fn()


@task(default=True, description="Configure, build (and optionally install) the project")
def build(
    target: str = None,
    build_type: str = None,
    all: bool = False,
    install: bool = False,
    reconfigure: bool = False,
    variant: str = "",
    jobs: int = 0,
) -> None:
    """
    Configure (if needed) then build.

    Args:
        target:      specific CMake target to build; omit for interactive selection
        build_type:  CMake build type (Debug, Release, RelWithDebInfo, MinSizeRel)
        all:         build all targets listed in ctx.cmake_targets
        install:     also run cmake --install after build
        reconfigure: force CMake configure even if CMakeCache.txt already exists
        jobs:        override parallel compile jobs (0 = use ctx.jobs)
    """
    if jobs and jobs > 0:
        ctx.jobs = jobs
    # If target is actually a build type (e.g. `task build RelWithDebInfo`)
    if target and not build_type:
        norm = normalize_build_type(target)
        targets = ctx.get("cmake_targets") or []
        if norm and target not in targets:
            build_type = norm
            target = None

    targets = ctx.get("cmake_targets") or []
    if target and targets and target not in targets:
        for ext in (".py", ".sh"):
            if f"{target}{ext}" in targets:
                target = f"{target}{ext}"
                break

    if build_type:
        ctx.build_type = normalize_build_type(build_type)

    if variant:
        apply_build_variant(variant)

    build_dir = get_build_dir(variant=variant or None)
    if reconfigure or not (build_dir / "CMakeCache.txt").is_file():
        configure(build_type=ctx.get("build_type"), variant=variant)
    _build(target=target, all=all)
    if install:
        _install(target=target, all=all)


@task(description="Run CMake configure step")
def configure(build_type: str = None, clean: bool = False, variant: str = "") -> None:
    """
    Run cmake configure.

    Args:
        build_type: CMake build type (Debug, Release, RelWithDebInfo, MinSizeRel)
        clean:      remove build directory before configuring
        variant:    optional project build variant (e.g. 'ibkr')
    """
    hook_point("cmake", "configure", "pre")

    if variant:
        apply_build_variant(variant)

    if build_type:
        ctx.build_type = normalize_build_type(build_type)
    else:
        ctx.setdefault("build_type", "Debug")

    build_dir = get_build_dir(variant=variant or None)
    if clean and build_dir.exists():
        print(f"[cmake] Removing {build_dir}")
        shutil.rmtree(build_dir)

    build_dir.mkdir(parents=True, exist_ok=True)

    toolchain_args = get_toolchain_args()
    extra_list = toolchain_args + list(ctx.get("cmake_args", []))
    generator = ctx.get("cmake_generator", "Ninja" if shutil.which("ninja") else "Unix Makefiles")
    if generator == "Ninja":
        existing_extra = " ".join(extra_list)
        link_jobs = max(1, int(ctx.get("link_jobs", _default_link_jobs())))
        if "-DCMAKE_JOB_POOLS=" not in existing_extra:
            extra_list.append(f"-DCMAKE_JOB_POOLS=link={link_jobs}")
        if "-DCMAKE_JOB_POOL_LINK=" not in existing_extra:
            extra_list.append("-DCMAKE_JOB_POOL_LINK=link")
    extra = " ".join(extra_list) if extra_list else ""
    source_dir = ctx.get("source_dir", ctx.get("project_root", "."))
    install_dir = get_install_dir()
    cmd = (
        f"cmake -S {source_dir} -B {build_dir} "
        f"-G \"{generator}\" "
        f"-DCMAKE_BUILD_TYPE={ctx.build_type} "
        f"-DCMAKE_INSTALL_PREFIX={install_dir} "
        f"{extra}"
    ).strip()

    print(f"[cmake] configure: {cmd}")
    shell(cmd)
    hook_point("cmake", "configure", "post")


@task(description="Build specific target(s)")
def compile(target: str = None, build_type: str = None, all: bool = False) -> None:
    """
    Build without running configure first.

    Args:
        target:     specific CMake target; omit for interactive selection
        build_type: CMake build type (Debug, Release, RelWithDebInfo, MinSizeRel)
        all:        build all targets in ctx.cmake_targets
    """
    if target and not build_type:
        norm = normalize_build_type(target)
        targets = ctx.get("cmake_targets") or []
        if norm and target not in targets:
            build_type = norm
            target = None

    targets = ctx.get("cmake_targets") or []
    if target and targets and target not in targets:
        for ext in (".py", ".sh"):
            if f"{target}{ext}" in targets:
                target = f"{target}{ext}"
                break

    if build_type:
        ctx.build_type = normalize_build_type(build_type)

    _build(target=target, all=all)


@task(description="Install specific target(s) or the whole project to ctx.install_dir")
def install(
    target: str = None,
    build_type: str = None,
    all: bool = False,
    prefix: str = None,
    build: bool = True,
) -> None:
    """
    Install built target(s) or project to install directory.

    Args:
        target:     specific CMake target to install; omit for interactive selection or full install
        build_type: CMake build type (Debug, Release, RelWithDebInfo, MinSizeRel)
        all:        install all targets
        prefix:     install directory prefix (overrides ctx.install_dir)
        build:      build target(s) before installing (default: True)
    """
    if target and not build_type:
        norm = normalize_build_type(target)
        targets = ctx.get("cmake_targets") or []
        if norm and target not in targets:
            build_type = norm
            target = None

    targets = ctx.get("cmake_targets") or []
    if target and targets and target not in targets:
        for ext in (".py", ".sh"):
            if f"{target}{ext}" in targets:
                target = f"{target}{ext}"
                break

    if build_type:
        ctx.build_type = normalize_build_type(build_type)

    if build:
        _build(target=target, all=all)

    _install(target=target, all=all, prefix=prefix)


@task(description="Install a specific target to ctx.install_dir")
def install_target(
    target: str = None,
    build_type: str = None,
    all: bool = False,
    prefix: str = None,
    build: bool = True,
) -> None:
    """
    Install a specific target to the install directory.

    Args:
        target:     specific CMake target to install; omit for interactive selection
        build_type: CMake build type (Debug, Release, RelWithDebInfo, MinSizeRel)
        all:        install all targets
        prefix:     install directory prefix (overrides ctx.install_dir)
        build:      build target(s) before installing (default: True)
    """
    install(target=target, build_type=build_type, all=all, prefix=prefix, build=build)


@task(description="Remove the build directory")
def clean(build_type: str = None) -> None:
    """
    Delete build directory entirely.

    Args:
        build_type: specific build type to clean (default: active/project build_type)
    """
    if build_type:
        ctx.build_type = normalize_build_type(build_type)

    build_dir = get_build_dir()
    if build_dir.exists():
        print(f"[cmake] Removing {build_dir}")
        shutil.rmtree(build_dir)
    else:
        print(f"[cmake] Build dir does not exist: {build_dir}")


@task(description="Configure with a clean build directory")
def rebuild(target: str = None, build_type: str = None, all: bool = False, install: bool = False) -> None:
    """Clean then build."""
    if target and not build_type:
        norm = normalize_build_type(target)
        targets = ctx.get("cmake_targets") or []
        if norm and target not in targets:
            build_type = norm
            target = None

    targets = ctx.get("cmake_targets") or []
    if target and targets and target not in targets:
        for ext in (".py", ".sh"):
            if f"{target}{ext}" in targets:
                target = f"{target}{ext}"
                break

    if build_type:
        ctx.build_type = normalize_build_type(build_type)

    clean(build_type=ctx.get("build_type"))
    configure(build_type=ctx.get("build_type"), clean=True)
    _build(target=target, all=all)
    if install:
        _install(target=target, all=all)


@task(description="Run CTest in the build directory")
def test(filter: str = None, build_type: str = None, verbose: bool = False, output_on_failure: bool = True) -> None:
    """
    Run CTest.

    Args:
        filter:            regex filter passed to ctest -R
        build_type:        CMake build type (Debug, Release, RelWithDebInfo, MinSizeRel)
        verbose:           run ctest -V
        output_on_failure: show test output on failure (default: True)
    """
    hook_point("cmake", "test", "pre")

    if filter and not build_type:
        norm = normalize_build_type(filter)
        if norm:
            build_type = norm
            filter = None

    if build_type:
        ctx.build_type = normalize_build_type(build_type)

    build_dir = get_build_dir()
    flags = []
    if verbose:
        flags.append("-V")
    if output_on_failure:
        flags.append("--output-on-failure")
    if filter:
        flags.extend(["-R", filter])
    flags_str = " ".join(flags)
    jobs = ctx.get("jobs", int(multiprocessing.cpu_count() / 2))
    cmd = f"ctest --test-dir {build_dir} {flags_str} -j{jobs}"
    print(f"[cmake] test: {cmd}")
    shell(cmd)
    hook_point("cmake", "test", "post")


def find_target_executable(target: str, base_dir: Path) -> Path | None:
    """
    Search base_dir for target executable.
    Checks common CMake directory layouts (root, bin/, apps/, src/)
    before falling back to a recursive walk of the directory tree.
    """
    ext = ".exe" if platform.system().lower() == "windows" else ""
    target_names = {target, f"{target}{ext}"}

    common_subpaths = [
        Path(target + ext),
        Path("bin") / (target + ext),
        Path("apps") / target / (target + ext),
        Path("apps") / (target + ext),
        Path("src") / target / (target + ext),
        Path("src") / (target + ext),
        Path(target) / (target + ext),
    ]
    for sub in common_subpaths:
        p = base_dir / sub
        if p.is_file() and (ext or os.access(p, os.X_OK)):
            return p

    skip_dirs = {"CMakeFiles", ".cmake", "_deps", ".git"}
    for root, dirs, files in os.walk(base_dir):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for f in files:
            if f in target_names:
                p = Path(root) / f
                if p.is_file() and (ext or os.access(p, os.X_OK)):
                    return p
    return None


@task(description="Run a target executable with optional forwarded arguments")
def run(
    target: str = None,
    *extra_args,
    build_type: str = None,
    from_install: bool = False,
    args: str = "",
    **extra_kwargs,
) -> None:
    """
    Run target executable.

    Args:
        target:       specific CMake target to run; omit for interactive selection
        build_type:   CMake build type (Debug, Release, RelWithDebInfo, MinSizeRel)
        from_install: run binary from install prefix instead of build directory
        args:         command line string to pass to the executable
    """
    hook_point("cmake", "run", "pre")

    if target and not build_type:
        norm = normalize_build_type(target)
        targets = ctx.get("cmake_targets") or []
        if norm and target not in targets:
            build_type = norm
            target = None

    targets = ctx.get("cmake_targets") or []
    if target and targets and target not in targets:
        for ext in (".py", ".sh"):
            if f"{target}{ext}" in targets:
                target = f"{target}{ext}"
                break

    if build_type:
        ctx.build_type = normalize_build_type(build_type)

    if from_install:
        search_dir = get_install_dir()
    else:
        search_dir = get_build_dir()

    if not target:
        targets = ctx.get("cmake_targets") or []
        if len(targets) == 1:
            target = targets[0]
        elif len(targets) > 1:
            from tasks._ui import Choice, select
            choices = []
            for t in targets:
                exe = find_target_executable(t, search_dir)
                if exe:
                    try:
                        rel = exe.relative_to(search_dir)
                    except ValueError:
                        rel = exe
                    choices.append(Choice(title=f"{t:<20} ({rel})", value=t))
            if not choices:
                choices = [Choice(title=t, value=t) for t in targets]
            target = select("Select target to run:", choices=choices)
            if not target:
                return
        else:
            print("[cmake.run] Error: No targets found or specified.")
            sys.exit(1)

    exe_path = find_target_executable(target, search_dir)
    if not exe_path:
        loc = "install directory" if from_install else f"build directory ({search_dir})"
        print(f"[cmake.run] Error: Executable for target '{target}' not found in {loc}.")
        print("[cmake.run] Hint: Build the project first (`task build`).")
        sys.exit(1)

    cmd_args = [str(exe_path)]

    if extra_args:
        cmd_args.extend(str(a) for a in extra_args)

    if args:
        cmd_args.extend(shlex.split(args))

    known_keys = {"target", "build_type", "from_install", "args"}
    for k, v in extra_kwargs.items():
        if k in known_keys:
            continue
        cli_flag = k.replace("_", "-")
        if isinstance(v, bool):
            if v:
                cmd_args.append(f"--{cli_flag}")
        else:
            cmd_args.append(f"--{cli_flag}={v}")

    print(f"[run] {shlex.join(cmd_args)}")
    shell(cmd_args)
    hook_point("cmake", "run", "post")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _build(target: str = None, all: bool = False) -> None:
    hook_point("cmake", "build", "pre")

    targets = ctx.get("cmake_targets") or []

    if all:
        _cmake_build_target(None)
    elif target:
        _cmake_build_target(target)
    elif targets and len(targets) > 1:
        # No target given and multiple defined → interactive
        chosen = _pick_target(targets)
        if chosen == "--all":
            _cmake_build_target(None)
        elif chosen:
            _cmake_build_target(chosen)
    else:
        # Single target or no target list defined
        t = targets[0] if len(targets) == 1 else None
        _cmake_build_target(t)

    hook_point("cmake", "build", "post")


def _repair_corrupted_ninja_state(build_dir: Path) -> None:
    if not (build_dir / "build.ninja").is_file() or not shutil.which("ninja"):
        return
    res = subprocess.run(
        ["ninja", "-C", str(build_dir), "-n"],
        capture_output=True,
        text=True,
        check=False,
    )
    diag = f"{res.stdout}\n{res.stderr}".lower()
    if "premature end of file" in diag or "corrupt" in diag:
        print(f"[cmake] Detected corrupted Ninja state in {build_dir}; removing .ninja_deps and .ninja_log...")
        for name in (".ninja_deps", ".ninja_log"):
            p = build_dir / name
            if p.is_file():
                p.unlink()


def _cmake_build_target(target: str = None) -> None:
    target_str = f"--target {target}" if target else ""
    build_dir = get_build_dir()
    _repair_corrupted_ninja_state(build_dir)
    jobs = ctx.get("jobs", int(multiprocessing.cpu_count() / 2))
    build_type = ctx.get("build_type", "Debug")
    cmd = (
        f"cmake --build {build_dir} "
        f"--config {build_type} "
        f"-j{jobs} "
        f"{target_str}"
    ).strip()
    print(f"[cmake] build: {cmd}")
    shell(cmd)


def _install(target: str = None, all: bool = False, prefix: str = None) -> None:
    hook_point("cmake", "install", "pre")
    build_dir = get_build_dir()
    build_type = ctx.get("build_type", "Debug")

    install_dir = prefix or get_install_dir()
    prefix_flag = f"--prefix {install_dir}" if install_dir else ""

    targets = ctx.get("cmake_targets") or []

    if all and targets:
        for t in targets:
            _cmake_install_target(build_dir, build_type, t, prefix_flag)
    elif target:
        _cmake_install_target(build_dir, build_type, target, prefix_flag)
    elif targets and len(targets) > 1:
        chosen = _pick_target(targets)
        if chosen == "--all":
            for t in targets:
                _cmake_install_target(build_dir, build_type, t, prefix_flag)
        elif chosen:
            _cmake_install_target(build_dir, build_type, chosen, prefix_flag)
    else:
        _cmake_install_target(build_dir, build_type, None, prefix_flag)

    hook_point("cmake", "install", "post")


def _cmake_install_target(build_dir: Path, build_type: str, target: str = None, prefix_flag: str = "") -> None:
    comp_flag = f"--component {target}" if target else ""
    cmd = f"cmake --install {build_dir} --config {build_type} {comp_flag} {prefix_flag}".strip()
    cmd = " ".join(cmd.split())
    print(f"[cmake] install: {cmd}")
    shell(cmd)


def _pick_target(targets: list[str]) -> str | None:
    """Interactive target picker."""
    from tasks._ui import Choice, select
    all_choices = [Choice(title="--all  (every target)", value="--all")] + [
        Choice(title=t, value=t) for t in targets
    ]
    return select("Select build target:", choices=all_choices)

