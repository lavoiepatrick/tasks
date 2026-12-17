# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
analysis.py – Shared tasks for clang-format, clang-tidy, and code coverage (gcovr).

Context variables read from ctx:
  ctx.source_dir           – root directory to search for source files
  ctx.format_extensions    – list of file extensions to format (default: [".cpp", ".h", ".hpp", ".c"])
  ctx.format_exclude       – list of glob patterns to exclude (default: ["build/**", "install/**"])
  ctx.tidy_build_dir       – compile_commands.json directory (defaults to get_build_dir())
  ctx.tidy_checks          – clang-tidy checks string (default: "")
  ctx.tidy_fix             – whether clang-tidy should apply fixes automatically (default: False)
  ctx.clang_format_bin     – binary name/path (default: "clang-format")
  ctx.clang_tidy_bin       – binary name/path (default: "clang-tidy")
  ctx.coverage_build_dir   – build directory for coverage build (default: get_build_dir(build_type="coverage"))
  ctx.coverage_output      – output directory for HTML report (default: <coverage_build_dir>/coverage)
  ctx.gcovr_bin            – gcovr binary name/path (default: "gcovr")
  ctx.gcovr_excludes       – list of regex patterns to exclude from coverage
  ctx.gcovr_filters        – list of regex patterns to include in coverage
  ctx.coverage_threshold   – minimum line coverage % to pass (default: 0 = disabled)
"""
from __future__ import annotations

import multiprocessing
import os
import shutil
import sys
from pathlib import Path
from typing import Iterator

from tasks._core import ctx, get_build_dir, hook_point, shell, task


# ---------------------------------------------------------------------------
# Module defaults
# ---------------------------------------------------------------------------

def _defaults() -> None:
    ctx.setdefault("format_extensions", [".cpp", ".c", ".h", ".hpp", ".cc", ".cxx"])
    ctx.setdefault(
        "format_exclude",
        [
            "build",
            "install",
            ".git",
            ".cache",
            "node_modules",
            "bower_components",
            "3rdParty",
            "third_party",
            "external",
            "_deps",
            "docs",
            "vendor",
        ],
    )
    ctx.setdefault("tidy_checks", "")
    ctx.setdefault("tidy_fix", False)
    ctx.setdefault("clang_format_bin", "clang-format")
    ctx.setdefault("clang_tidy_bin", "clang-tidy")
    ctx.setdefault("iwyu_tool_bin", "iwyu_tool")
    ctx.setdefault("fix_includes_bin", "fix_includes.py")
    ctx.setdefault("iwyu_extra_args", "")
    ctx.setdefault("gcovr_bin", "gcovr")
    ctx.setdefault("gcovr_excludes", [])
    ctx.setdefault("coverage_threshold", 0)


_defaults()


def get_coverage_build_dir() -> Path:
    """Return the build directory for coverage builds."""
    explicit = ctx.get("coverage_build_dir")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return get_build_dir(build_type="coverage")


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

@task(default=True, description="Format source files with clang-format")
def format(check: bool = False, path: str = None) -> None:
    """
    Run clang-format on all matching source files.

    Args:
        check: dry-run mode – exit non-zero if any file would be reformatted
        path:  format only this specific file or directory (relative to source_dir)
    """
    hook_point("analysis", "format", "pre")

    files = list(_find_sources(path))
    if not files:
        print("[analysis] No source files found.")
        return

    mode = "--dry-run --Werror" if check else "-i"
    bin_ = ctx.clang_format_bin

    print(f"[analysis] clang-format {mode} on {len(files)} file(s)")
    # Run in batches to avoid ARG_MAX
    batch_size = 10
    for i in range(0, len(files), batch_size):
        batch = " ".join(str(f) for f in files[i: i + batch_size])
        shell(f"{bin_} {mode} {batch}")

    hook_point("analysis", "format", "post")


@task(description="Check formatting without modifying files")
def format_check() -> None:
    """Run clang-format in check (dry-run) mode."""
    format(check=True)


@task(description="Run clang-tidy and include-what-you-use static analysis")
def tidy(
    path: str = None,
    fix: bool = None,
    checks: str = None,
    skip_iwyu: bool = False,
) -> None:
    """
    Run clang-tidy (and include-what-you-use by default) on source files.

    Args:
        path:      analyse only this specific file or directory
        fix:       apply suggested fixes automatically (overrides ctx.tidy_fix)
        checks:    comma-separated checks string (overrides ctx.tidy_checks)
        skip_iwyu: skip running include-what-you-use after clang-tidy
    """
    hook_point("analysis", "tidy", "pre")

    build_dir = Path(ctx.get("tidy_build_dir") or get_build_dir())

    compile_db = Path(build_dir) / "compile_commands.json"
    if not compile_db.exists():
        print(f"[analysis] compile_commands.json not found at {compile_db}. "
              "Configure with -DCMAKE_EXPORT_COMPILE_COMMANDS=ON")
        return

    resolved_fix = fix if fix is not None else ctx.tidy_fix
    fix_flag = "--fix" if resolved_fix else ""
    checks_str = checks or ctx.tidy_checks
    checks_flag = f"--checks={checks_str}" if checks_str else ""

    tidy_exts = {".cpp", ".cxx", ".cc", ".c"}
    files = [f for f in _find_sources(path) if f.suffix.lower() in tidy_exts]
    if not files:
        print("[analysis] No source files found.")
        return

    bin_ = ctx.clang_tidy_bin
    db_flag = f"-p {build_dir}"
    extra_flags = "--extra-arg=-Wno-unknown-warning-option --extra-arg=-Qunused-arguments --extra-arg=-D__ibmxl__"
    print(f"[analysis] clang-tidy on {len(files)} file(s)")
    failed = False
    for f in files:
        res = shell(f"{bin_} {db_flag} {extra_flags} {checks_flag} {fix_flag} {f}", check=False)
        if res.returncode != 0:
            failed = True

    if not skip_iwyu:
        iwyu(path=path, fix=bool(resolved_fix))

    hook_point("analysis", "tidy", "post")
    if failed:
        sys.exit(1)


@task(description="Run include-what-you-use (IWYU) static analysis")
def iwyu(
    path: str = None,
    fix: bool = False,
    mapping: str = None,
    jobs: int = None,
) -> None:
    """
    Run include-what-you-use via iwyu_tool on source files.

    Args:
        path:    analyse only this specific file or directory
        fix:     pipe IWYU output into fix_includes.py if available
        mapping: optional .imp mapping file (defaults to <source_dir>/.iwyu.imp if present)
        jobs:    parallel worker count for iwyu_tool (default: half of CPU count)
    """
    hook_point("analysis", "iwyu", "pre")

    bin_ = ctx.get("iwyu_tool_bin", "iwyu_tool")
    if not shutil.which(bin_):
        print(f"[analysis] {bin_} not found in PATH; skipping IWYU.")
        return

    build_dir = Path(ctx.get("iwyu_build_dir") or ctx.get("tidy_build_dir") or get_build_dir())
    compile_db = build_dir / "compile_commands.json"
    if not compile_db.exists():
        print(f"[analysis] compile_commands.json not found at {compile_db}. "
              "Configure with -DCMAKE_EXPORT_COMPILE_COMMANDS=ON")
        return

    iwyu_exts = {".cpp", ".cxx", ".cc", ".c"}
    files = [f for f in _find_sources(path) if f.suffix.lower() in iwyu_exts]
    if not files:
        print("[analysis] No source files found for IWYU.")
        return

    source_root = Path(ctx.get("source_dir", ctx.get("project_root", ".")))
    mapping_path = Path(mapping) if mapping else (source_root / ".iwyu.imp")
    iwyu_flags: list[str] = []
    if mapping_path.exists():
        iwyu_flags.extend(["-Xiwyu", f"--mapping_file={mapping_path}"])
    extra = ctx.get("iwyu_extra_args", "").strip()
    if extra:
        iwyu_flags.append(extra)
    dash_args = (" -- " + " ".join(iwyu_flags)) if iwyu_flags else ""

    job_count = jobs or ctx.get("jobs", int(multiprocessing.cpu_count() / 2))
    print(f"[analysis] iwyu_tool on {len(files)} file(s) (-j {job_count})")

    fixer_bin = None
    if fix:
        for candidate in (ctx.get("fix_includes_bin", "fix_includes.py"), "iwyu-fix-includes"):
            if shutil.which(candidate):
                fixer_bin = candidate
                break
        if not fixer_bin:
            print("[analysis] Warning: fix_includes.py / iwyu-fix-includes not found; running check-only.")

    batch_size = 20
    failed = False
    for i in range(0, len(files), batch_size):
        batch = " ".join(str(f) for f in files[i: i + batch_size])
        cmd = f"{bin_} -p {build_dir} -j {job_count} {batch}{dash_args}"
        if fixer_bin:
            cmd = f"{cmd} | {fixer_bin}"
        res = shell(cmd, check=False)
        if res.returncode != 0:
            failed = True

    hook_point("analysis", "iwyu", "post")
    if failed:
        sys.exit(1)


@task(description="Build with coverage flags, run tests, and generate gcovr report")
def coverage(
    clean: bool = False,
    no_browser: bool = False,
    threshold: int = None,
    test_filter: str = None,
    target: str = None,
    verbose: bool = False,
) -> None:
    """
    Configure with coverage flags, build, run ctest, and generate gcovr HTML report.

    Args:
        clean:        remove coverage build directory before configuring
        no_browser:   do not open coverage.html in default browser when done
        threshold:    minimum coverage % required to pass (--fail-under-line)
        test_filter:  regex filter passed to ctest -R
        target:       specific build target (default: all)
        verbose:      run ctest in verbose mode (-V)
    """
    hook_point("analysis", "coverage", "pre")

    coverage_build_dir = get_coverage_build_dir()
    if clean and coverage_build_dir.exists():
        print(f"[analysis] Removing {coverage_build_dir}")
        shutil.rmtree(coverage_build_dir)

    coverage_build_dir.mkdir(parents=True, exist_ok=True)

    source_dir = ctx.get("source_dir", ctx.get("project_root", "."))
    generator = ctx.get("cmake_generator", "Ninja" if shutil.which("ninja") else "Unix Makefiles")
    try:
        from tasks.cmake import get_toolchain_args
        toolchain_args = get_toolchain_args()
    except Exception:
        toolchain_args = []
    combined_args = toolchain_args + list(ctx.get("cmake_args", []))
    extra_args = " ".join(combined_args) if combined_args else ""
    jobs = ctx.get("jobs", int(multiprocessing.cpu_count() / 2))

    # Step 1: Configure with coverage flags
    configure_cmd = (
        f"cmake -S {source_dir} -B {coverage_build_dir} "
        f"-G \"{generator}\" "
        f"-DCMAKE_BUILD_TYPE=Debug "
        f'-DCMAKE_CXX_FLAGS="--coverage -O0 -g" '
        f'-DCMAKE_C_FLAGS="--coverage -O0 -g" '
        f"-DCMAKE_INTERPROCEDURAL_OPTIMIZATION=FALSE "
        f"{extra_args}"
    ).strip()
    print(f"[analysis] configure coverage: {configure_cmd}")
    shell(configure_cmd)

    # Step 2: Build the project
    target_str = f"--target {target}" if target else ""
    build_cmd = (
        f"cmake --build {coverage_build_dir} "
        f"-j{jobs} "
        f"{target_str}"
    ).strip()
    print(f"[analysis] build coverage: {build_cmd}")
    shell(build_cmd)

    # Step 3: Run ctest in coverage_build_dir
    ctest_flags = ["--output-on-failure"]
    if verbose:
        ctest_flags.append("-V")
    if test_filter:
        ctest_flags.extend(["-R", test_filter])
    flags_str = " ".join(ctest_flags)
    ctest_cmd = f"ctest --test-dir {coverage_build_dir} {flags_str} -j{jobs}"
    print(f"[analysis] test coverage: {ctest_cmd}")
    shell(ctest_cmd)

    # Step 4: Run gcovr to generate report
    coverage_summary(no_browser, threshold)

    hook_point("analysis", "coverage", "post")


@task(description="Print terminal coverage summary with gcovr")
def coverage_summary(
    no_browser: bool = False,
    threshold: int = None
) -> None:
    source_dir = ctx.get("source_dir", ctx.get("project_root", "."))
    coverage_build_dir = get_coverage_build_dir()
    output_dir = Path(ctx.get("coverage_output", coverage_build_dir))
    output_dir.mkdir(parents=True, exist_ok=True)

    excludes = " ".join(
        f'--exclude "{p}"' for p in ctx.get("gcovr_excludes", [])
    )
    min_cov = threshold if threshold is not None else ctx.get("coverage_threshold", 0)
    threshold_flag = f"--fail-under-line {min_cov} " if min_cov else ""

    filters_list = ctx.get("gcovr_filters")
    if filters_list is not None:
        filters_str = " ".join(f"--filter '{f}'" for f in filters_list)
    else:
        auto_filters = []
        for candidate in ["libs", "apps", "app", "src", "include"]:
            if (Path(source_dir) / candidate).is_dir():
                auto_filters.append(f"--filter '.*{candidate}/.*'")
        if auto_filters:
            filters_str = " ".join(auto_filters)
        else:
            filters_str = "--filter '.*libs/.*' --filter '.*apps/.*'"

    bin_ = ctx.get("gcovr_bin", "gcovr")
    report_file = output_dir / "coverage.html"

    gcovr_cmd = (
        f"{bin_} "
        f"--root {source_dir} "
        f"--object-directory {coverage_build_dir} "
        f"{excludes} "
        f"{threshold_flag}"
        f"{filters_str} "
        f"--merge-mode-functions strict "
        f"--merge-lines "
        f"--exclude-throw-branches "
        f"--exclude-unreachable-branches "
        f"--print-summary "
        f"--txt "
        f"--html-details {report_file} "
        f"--html-single-page "
        f"--html-static-report "
        #f"--html-theme github.dark-green"
    ).strip()

    print(f"[analysis] gcovr: {gcovr_cmd}")
    shell(gcovr_cmd)
    print(f"[analysis] Report: {report_file}")

    if not no_browser:
        import webbrowser
        webbrowser.open(f"file://{report_file.resolve()}")


@task(description="Generate an XML (Cobertura) coverage report")
def coverage_xml(output: str = None) -> None:
    """
    Generate a Cobertura-compatible XML report (useful for CI).

    Args:
        output: output file path (default: <coverage_build_dir>/coverage.xml)
    """
    coverage_build_dir = get_coverage_build_dir()
    source_dir = Path(ctx.get("source_dir", "."))
    out = output or str(coverage_build_dir / "coverage.xml")
    bin_ = ctx.get("gcovr_bin", "gcovr")
    shell(f"{bin_} --root {source_dir} --object-directory {coverage_build_dir} --xml {out}")
    print(f"[analysis] XML report: {out}")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _find_sources(subpath: str = None) -> Iterator[Path]:
    """Yield source files matching format_extensions, excluding format_exclude."""
    source_root = Path(ctx.get("source_dir", Path.cwd()))
    if subpath:
        search_root = source_root / subpath if not Path(subpath).is_absolute() else Path(subpath)
    else:
        search_root = source_root

    exts = set(ctx.format_extensions)
    excludes = ctx.format_exclude  # list of directory/glob patterns

    for root, dirs, files in os.walk(search_root):
        root_path = Path(root)
        # Prune excluded directories in-place
        dirs[:] = [
            d for d in dirs
            if not _is_excluded(root_path / d, source_root, excludes)
        ]
        for fname in files:
            fpath = root_path / fname
            if fpath.suffix in exts and not _is_excluded(fpath, source_root, excludes):
                yield fpath


def _is_excluded(path: Path, root: Path, excludes: list[str]) -> bool:
    try:
        rel = path.relative_to(root)
    except ValueError:
        rel = path
    parts = set(rel.parts)
    rel_str = str(rel)
    for pattern in excludes:
        if pattern in parts:
            return True
        # Simple prefix / name match
        if rel_str == pattern or rel_str.startswith(pattern + os.sep):
            return True
        if path.name == pattern:
            return True
    return False

