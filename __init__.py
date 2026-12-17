# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
__init__.py – Task runner loader, project tasks.py discovery, and CLI entry point.

This file is the public API of the ``tasks`` package. It:
  1. Loads all shared task modules (cmake.py, analysis.py, container.py, …)
  2. Loads the project's tasks.py (one level above this directory)
  3. Auto-discovers hooks by naming convention
  4. Runs post-load discovery (cmake targets, docker services)
  5. Provides the ``main()`` CLI entry point called by the ``task`` script
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import sys
from pathlib import Path
from typing import Any, Callable, Optional

# Re-export core helpers so tasks.py can just do:
#   from tasks import run_task, ctx, get_build_dir, get_install_dir, get_staging_dir, normalize_build_type
from tasks._core import (  # noqa: F401
    ctx,
    get_build_dir,
    get_install_dir,
    get_staging_dir,
    hook_point,
    normalize_build_type,
    registry,
    run_task,
    shell,
    task,
)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_TASKS_DIR = Path(__file__).parent          # the tasks/ package directory
_SHARED_MODULES: list[str] = []            # populated by _load_shared_modules()
_BOOTSTRAPPED = False


def _module_files() -> list[Path]:
    """Return all .py files in tasks/ that don't start with '_'."""
    return sorted(
        p for p in _TASKS_DIR.glob("*.py")
        if not p.name.startswith("_")
    )


def _load_shared_modules() -> None:
    """Import every public shared module so their @task decorators fire."""
    for path in _module_files():
        mod_name = f"tasks.{path.stem}"
        if mod_name not in sys.modules:
            try:
                importlib.import_module(mod_name)
                _SHARED_MODULES.append(path.stem)
            except Exception as exc:
                print(f"[tasks] Warning: could not load {path.name}: {exc}",
                      file=sys.stderr)


def _find_project_tasks() -> Optional[Path]:
    """
    Walk up from CWD looking for tasks.py that lives directly in a project
    directory (not inside a tasks/ package dir). Stops at filesystem root.
    """
    cwd = Path.cwd().resolve()
    for parent in [cwd, *cwd.parents]:
        candidate = parent / "tasks.py"
        if candidate.exists():
            return candidate
    return None


def _load_project_tasks(path: Path) -> None:
    """
    Dynamically import the project's tasks.py and:
      - Set ctx.project_root
      - Populate ctx with all module-level plain variables (override module defaults)
      - Auto-register functions named task_* as tasks (module="project")
      - Auto-discover hook functions by naming convention and wire them
    """
    spec = importlib.util.spec_from_file_location("_project_tasks", path)
    mod = importlib.util.module_from_spec(spec)
    # Give the module access to core helpers without needing extra imports
    mod.ctx = ctx                            # type: ignore[attr-defined]
    mod.run_task = run_task                  # type: ignore[attr-defined]
    mod.shell = shell                        # type: ignore[attr-defined]
    mod.task = task                          # type: ignore[attr-defined]
    mod.get_build_dir = get_build_dir        # type: ignore[attr-defined]
    mod.get_install_dir = get_install_dir        # type: ignore[attr-defined]
    mod.get_staging_dir = get_staging_dir    # type: ignore[attr-defined]
    mod.normalize_build_type = normalize_build_type  # type: ignore[attr-defined]
    sys.modules["_project_tasks"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        print(
            f"[tasks] Error loading project tasks from {path}: {exc}",
            file=sys.stderr,
        )
        return

    # Set project root to the directory containing tasks.py
    ctx["project_root"] = str(path.parent.resolve())

    # Collect module-level variables into ctx.
    # Project tasks.py values OVERRIDE module defaults (highest priority after CLI).
    _SKIP_ATTRS = {"ctx", "run_task", "shell", "task", "get_build_dir", "get_install_dir", "get_staging_dir", "normalize_build_type"}
    for attr, val in vars(mod).items():
        if attr.startswith("_") or attr in _SKIP_ATTRS:
            continue
        if callable(val) or inspect.ismodule(val):
            continue
        ctx[attr] = val  # project values win over module defaults

    ctx["_project_module"] = mod

    # Auto-register task_* functions not already decorated with @task
    for attr, val in vars(mod).items():
        if attr.startswith("task_") and callable(val):
            short = attr[len("task_"):]
            canonical = f"project.{short}"
            if not registry.get(canonical):
                desc = _extract_description(val)
                registry.register(val, "project", short, desc, is_default=False)

    # Auto-register build_<variant> and stage_<variant> for project supported_variants
    for var_name in ctx.get("supported_variants", []) or []:
        build_short = f"build_{var_name}"
        if not registry.get(f"project.{build_short}") and registry.get("cmake.build"):
            def _make_build_variant(v: str):
                def _fn(
                    target: str = None,
                    build_type: str = None,
                    all: bool = False,
                    install: bool = False,
                    reconfigure: bool = False,
                ) -> None:
                    run_task(
                        "cmake.build",
                        target=target,
                        build_type=build_type,
                        all=all,
                        install=install,
                        reconfigure=reconfigure,
                        variant=v,
                    )
                return _fn
            registry.register(
                _make_build_variant(var_name),
                "project",
                build_short,
                f"Build '{var_name}' variant",
                is_default=False,
            )

        stage_short = f"stage_{var_name}"
        if not registry.get(f"project.{stage_short}") and registry.get("stage.bin"):
            def _make_stage_variant(v: str):
                def _fn(
                    name: str,
                    build_type: str = "RelWithDebInfo",
                    force: bool = False,
                    no_resources: bool = False,
                    target: str = "",
                ) -> None:
                    run_task(
                        "stage.bin",
                        name=name,
                        build_type=build_type,
                        force=force,
                        no_resources=no_resources,
                        variant=v,
                        target=target,
                    )
                return _fn
            registry.register(
                _make_stage_variant(var_name),
                "project",
                stage_short,
                f"Stage binary from '{var_name}' variant build",
                is_default=False,
            )

    # Auto-discover hooks: <module>_<taskname>_pre_hook / _post_hook
    # Supports compound task names with underscores by greedy-matching known modules.
    known_modules = set(registry.modules())
    for attr, val in vars(mod).items():
        if not callable(val):
            continue
        for timing in ("pre", "post"):
            suffix = f"_{timing}_hook"
            if not attr.endswith(suffix):
                continue
            base = attr[: -len(suffix)]  # e.g. "cmake_build" or "container_restart"
            # Greedy match: try longer module names first
            matched = False
            for mod_name in sorted(known_modules, key=len, reverse=True):
                prefix = mod_name + "_"
                if base.startswith(prefix):
                    task_name = base[len(prefix):]
                    registry.register_hook(mod_name, task_name, timing, val)
                    matched = True
                    break
            if not matched:
                # Fallback: split on first underscore
                parts = base.split("_", 1)
                if len(parts) == 2:
                    registry.register_hook(parts[0], parts[1], timing, val)


def _extract_description(fn: Callable) -> str:
    """
    Return a description for a function.
    Prefer the docstring; fall back to the comment line immediately above the def.
    """
    doc = inspect.getdoc(fn)
    if doc:
        return doc.splitlines()[0]
    try:
        src_file = inspect.getfile(fn)
        _, start_lineno = inspect.getsourcelines(fn)
        all_lines = Path(src_file).read_text().splitlines()
        def_idx = start_lineno - 1  # 0-indexed
        comments: list[str] = []
        i = def_idx - 1
        while i >= 0 and all_lines[i].strip().startswith("#"):
            comments.insert(0, all_lines[i].strip().lstrip("# ").strip())
            i -= 1
        return " ".join(comments)
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Post-load auto-discovery (runs after project tasks.py is loaded)
# ---------------------------------------------------------------------------
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess


def _get_cmake_query_dir(source_path: Path) -> Path:
    """
    Return a unique, out-of-tree build directory for CMake File API queries under ~/.cache/task-build/.
    Incorporate project name (from ctx, CMakeLists.txt, or directory name) + path hash to prevent collisions.
    """
    name = ctx.get("project_name")
    if not name:
        cm_file = source_path / "CMakeLists.txt"
        if cm_file.exists():
            try:
                m = re.search(
                    r"project\s*\(\s*([A-Za-z0-9_-]+)",
                    cm_file.read_text()[:1000],
                    re.IGNORECASE,
                )
                if m:
                    name = m.group(1)
            except Exception:
                pass
    if not name:
        name = source_path.name

    path_hash = hashlib.sha256(str(source_path).encode("utf-8")).hexdigest()[:8]
    cache_base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return (cache_base / "task-build" / f"{name}-{path_hash}").resolve()


def _is_query_cache_fresh(source_path: Path, build_dir: Path) -> bool:
    """
    Check if the cached CMake File API codemodel is newer than all CMakeLists.txt and *.cmake files.
    """
    reply_dir = build_dir / ".cmake" / "api" / "v1" / "reply"
    index_files = sorted(
        reply_dir.glob("index-*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not index_files:
        return False
    cache_mtime = index_files[0].stat().st_mtime

    # Root CMakeLists.txt check
    cm_root = source_path / "CMakeLists.txt"
    if not cm_root.exists() or cm_root.stat().st_mtime > cache_mtime:
        return False

    # Check CMake files in source tree (skip hidden, build, and vendor dirs)
    skip_dirs = {".git", "build", ".cache", "external", "third_party", "_deps"}
    for root, dirs, files in os.walk(source_path):
        dirs[:] = [
            d for d in dirs if d not in skip_dirs and not d.startswith(".")
        ]
        for f in files:
            if f == "CMakeLists.txt" or f.endswith(".cmake"):
                try:
                    if (Path(root) / f).stat().st_mtime > cache_mtime:
                        return False
                except OSError:
                    pass
    return True


def _read_codemodel_targets(reply_dir: Path) -> list[str]:
    """Extract target names from existing CMake File API reply directory."""
    index_files = sorted(
        reply_dir.glob("index-*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not index_files:
        return []

    try:
        index_data = json.loads(index_files[0].read_text())
        reply_block = index_data.get("reply", {})
        codemodel_info = reply_block.get("codemodel-v2") or reply_block.get(
            "codemodel"
        )
        if not codemodel_info:
            for obj in index_data.get("objects", []):
                if obj.get("kind") in ("codemodel", "codemodel-v2"):
                    codemodel_info = obj
                    break

        if not codemodel_info:
            return []

        codemodel_json_path = reply_dir / codemodel_info["jsonFile"]
        if not codemodel_json_path.exists():
            return []

        codemodel_data = json.loads(codemodel_json_path.read_text())
        targets = []
        ctest_prefixes = ("Continuous", "Experimental", "Nightly")
        for config in codemodel_data.get("configurations", []):
            for target_entry in config.get("targets", []):
                name = target_entry.get("name")
                if not name or name in targets:
                    continue
                # Exclude clang-tidy targets
                if name.endswith("_tidy") or name == "tidy":
                    continue
                # Exclude internal CTest/CDash dashboard targets
                if any(name.startswith(p) for p in ctest_prefixes):
                    continue
                # Exclude helper resource targets
                if name.startswith("copy_res_") or name.startswith("copy_resources_"):
                    continue
                # Exclude imported/third-party targets (e.g. Boost__*, Catch2__*)
                if "__" in name:
                    continue
                targets.append(name)
        return targets
    except Exception:
        return []


def get_cmake_targets(source_dir: str = None) -> list[str]:
    """
    Query CMake File API to discover all targets (apps, libs, tests).
    Uses an out-of-tree unique cache directory under ~/.cache/task-build/<project-hash>
    and reuses existing configure results when CMake files haven't changed.
    """
    try:
        root_val = source_dir or ctx.get("project_root") or "."
        source_path = Path(root_val).resolve()
        cm_root = source_path / "CMakeLists.txt"
        if not cm_root.exists():
            return []

        build_path = _get_cmake_query_dir(source_path)
        reply_dir = build_path / ".cmake" / "api" / "v1" / "reply"

        # Fast path: reuse cached query if still fresh
        if _is_query_cache_fresh(source_path, build_path):
            targets = _read_codemodel_targets(reply_dir)
            if targets:
                return targets

        # Setup File API query
        query_dir = build_path / ".cmake" / "api" / "v1" / "query"
        query_dir.mkdir(parents=True, exist_ok=True)
        (query_dir / "codemodel-v2").touch()

        # Run CMake configure (reuses existing build_path / CMakeCache.txt if present)
        print(f"[tasks] Configuring CMake query in {build_path}...")
        query_cmd = ["cmake", "-S", str(source_path), "-B", str(build_path)]
        try:
            from tasks.cmake import get_toolchain_args
            query_cmd.extend(get_toolchain_args())
        except Exception:
            pass
        if ctx.get("cmake_args"):
            query_cmd.extend(ctx.get("cmake_args"))
        res = subprocess.run(
            query_cmd,
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            print(
                f"[tasks] Warning: CMake query configure failed:\n{res.stderr.strip()}",
                file=sys.stderr,
            )

        return _read_codemodel_targets(reply_dir)
    except FileNotFoundError as exc:
        print(
            f"[tasks] Error: cmake executable not found: {exc}",
            file=sys.stderr,
        )
        return []
    except Exception as exc:
        print(
            f"[tasks] Error discovering CMake targets: {exc}", file=sys.stderr
        )
        return []


def _discover_cmake_targets() -> None:
    """
    If ctx.cmake_targets is not already set, scan for targets via CMake File API.
    """
    if ctx.get("cmake_targets"):
        return  # explicitly set in tasks.py – do not override

    try:
        targets = get_cmake_targets()
        if targets:
            ctx["cmake_targets"] = targets
            #print(f"[tasks] Auto-discovered cmake targets: {targets}")
    except Exception as exc:
        print(
            f"[tasks] Error discovering cmake targets: {exc}", file=sys.stderr
        )


def _discover_docker_services() -> None:
    """
    If ctx.docker_services is not already set (or is empty), scan ctx.docker_dir
    (default: "docker/") for immediate subdirectories and use them as docker_services.
    """
    if ctx.get("docker_services"):
        return  # explicitly set in tasks.py – do not override

    try:
        root = Path(ctx.get("project_root", Path.cwd()))
        docker_dir = root / ctx.get("docker_dir", "docker")
        if not docker_dir.is_dir():
            return

        services = sorted(
            d.name
            for d in docker_dir.iterdir()
            if d.is_dir() and not d.name.startswith(".")
        )
        if services:
            ctx["docker_services"] = services
            #print(f"[tasks] Auto-discovered docker services: {services}")
    except Exception as exc:
        print(
            f"[tasks] Error discovering docker services: {exc}", file=sys.stderr
        )


def _apply_deferred_path_defaults() -> None:
    """
    Apply path-based ctx defaults that depend on project_root.
    These are set here (after project tasks.py runs) so project values
    (build_dir_pattern, install_dir, …) take effect first.
    """
    root = Path(ctx.get("project_root", Path.cwd()))
    ctx.setdefault("source_dir", str(root))
    ctx.setdefault("build_dir_pattern", "{{project_root}}/build")
    ctx.setdefault("install_dir_pattern", "{{project_root}}/install")
    ctx.setdefault("staging_dir_pattern", "{{project_root}}/staging")
    ctx.setdefault("install_dir", str(root / "install"))
    ctx.setdefault("docker_context", str(root))


# ---------------------------------------------------------------------------
# Bootstrap – called once by main()
# ---------------------------------------------------------------------------


def _bootstrap() -> None:
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return
    _BOOTSTRAPPED = True

    try:
        _load_shared_modules()

        project_tasks = _find_project_tasks()
        if project_tasks:
            _load_project_tasks(project_tasks)

        # Deferred defaults and auto-discovery run after project tasks.py
        _apply_deferred_path_defaults()
        _discover_cmake_targets()
        _discover_docker_services()
    except Exception as exc:
        print(f"[tasks] Bootstrap error: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------

def _print_help(target_module: str = None) -> None:
    """Print a structured help listing of all modules and tasks."""
    default_module = ctx.get("default_module")
    print("task – project task runner")
    if target_module:
        modules = [target_module] if target_module in registry.modules() else []
    else:
        if default_module:
            print(f"  default module: {default_module}  (bare 'task <name>' resolves here first)\n")
        else:
            print()
        modules = registry.modules()

    for module in modules:
        tasks = registry.tasks_for_module(module)
        if not tasks:
            continue
        default_task = registry.default_for(module)
        is_default_mod = " [default module]" if module == default_module else ""
        print(f"  {module}{is_default_mod}")
        for t in tasks:
            marker = " (default)" if t == default_task else ""
            sig = t.signature_help()
            sig_str = f" {sig}" if sig else ""
            desc = f"  – {t.description}" if t.description else ""
            print(f"    {t.short_name}{sig_str}{marker}{desc}")
        print()

    if not target_module:
        print("  Shell completion:")
        print("    task --install-completion   – Install Bash autocompletion")
        print("    task --completion-script    – Print Bash autocompletion script\n")


def _interactive_select_task() -> Optional[tuple]:
    """
    Present an interactive arrow-key menu over all registered tasks.
    Returns (TaskInfo, args_list, kwargs_dict) or None if cancelled.
    """
    from tasks._ui import Choice, select, text, confirm

    default_module = ctx.get("default_module")

    # Build choices grouped by module; put default_module's tasks first
    modules = registry.modules()
    if default_module and default_module in modules:
        modules = [default_module] + [m for m in modules if m != default_module]

    choices: list[Choice] = []
    for module in modules:
        for t in registry.tasks_for_module(module):
            label = f"{module:<14}{t.short_name:<22}{t.description}"
            choices.append(Choice(title=label.rstrip(), value=t))

    if not choices:
        print("[tasks] No tasks registered.")
        return None

    selected = select(
        "Select a task  (↑↓ navigate, Enter confirm, Ctrl-C cancel):",
        choices=choices,
    )

    if selected is None:
        return None

    # Prompt for required / interesting parameters
    call_args: list[str] = []
    call_kwargs: dict = {}
    for p in selected.params:
        if p.default is inspect.Parameter.empty:
            val = text(f"  {p.name}: ")
            if val:
                call_args.append(val)
        elif isinstance(p.default, bool):
            val = confirm(f"  --{p.name}?", default=p.default)
            if val != p.default:
                call_kwargs[p.name] = val

    return selected, call_args, call_kwargs


def _interactive_select_target(module: str, task_name: str) -> Optional[str]:
    """
    When a task supports multiple targets (cmake build, container restart, …)
    and none was specified, present an interactive selection.
    Returns the chosen target string, "--all", or None (meaning: no selection made).
    """
    from tasks._ui import Choice, select

    # cmake targets only make sense for build, compile, rebuild, and install
    if module == "cmake" and task_name in ("build", "compile", "rebuild", "install", "install_target"):
        targets = ctx.get("cmake_targets", [])
    else:
        return None

    if not targets:
        return None
    if len(targets) == 1:
        return targets[0]

    all_choices = [Choice(title="--all  (every target)", value="--all")] + [
        Choice(title=t, value=t) for t in targets
    ]
    return select(
        f"Select target for `{module} {task_name}`:",
        choices=all_choices,
    )


def _interactive_for_module(module: str) -> None:
    """Show interactive task picker scoped to a single module."""
    from tasks._ui import Choice, select

    tasks = registry.tasks_for_module(module)
    if not tasks:
        print(f"[tasks] No tasks in module '{module}'.")
        return

    choices = [
        Choice(
            title=f"{t.short_name:<20} {t.description}".rstrip(),
            value=t,
        )
        for t in tasks
    ]
    selected = select(f"Select a task in '{module}':", choices=choices)
    if selected:
        _invoke_and_exit(selected, [], {})


# ---------------------------------------------------------------------------
# Main CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """
    Entry point called by the ``task`` script.
    """
    try:
        _main_cli()
    except KeyboardInterrupt:
        print("\n[task] Aborted by user.", file=sys.stderr)
        sys.exit(130)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[task] Error: {exc}", file=sys.stderr)
        sys.exit(1)


def _main_cli() -> None:
    _bootstrap()

    argv = sys.argv[1:]

    # Bash autocompletion hooks
    if argv and argv[0] == "--complete":
        from tasks._complete import complete
        try:
            cword = int(argv[1]) if len(argv) > 1 else 0
            words = argv[2:] if len(argv) > 2 else []
            for item in complete(cword, words):
                print(item)
        except Exception:
            pass
        return

    if argv and argv[0] == "--completion-script":
        from tasks._complete import get_completion_script
        print(get_completion_script(), end="")
        return

    if argv and argv[0] == "--install-completion":
        from tasks._complete import install_completion
        install_completion()
        return

    # No arguments → interactive mode
    if not argv:
        result = _interactive_select_task()
        if result:
            info, args, kwargs = result
            _invoke_and_exit(info, args, kwargs)
        return

    # --help / -h
    if argv[0] in ("--help", "-h"):
        _print_help()
        return

    # Parse:  task [module] [taskname] [args…]
    module: Optional[str] = None
    task_name: Optional[str] = None
    extra_args: list[str] = []
    extra_kwargs: dict[str, Any] = {}

    token0 = argv[0]

    if token0 in registry.modules():
        module = token0
        rest = argv[1:]
    else:
        module = None
        rest = argv

    if rest:
        if module and rest[0] in ("--help", "-h"):
            _print_help(module)
            return
        task_name = rest[0]
        raw_args = rest[1:]
    elif module:
        # "task cmake" with no task name → interactive within that module, or default
        default_info = registry.default_for(module)
        if default_info and len(registry.tasks_for_module(module)) == 1:
            task_name = default_info.short_name
            raw_args = []
        else:
            _interactive_for_module(module)
            return
    else:
        # Should not reach here
        _interactive_select_task()
        return

    # Extract any passthrough arguments separated by '--'
    passthrough_args: list[str] = []
    if "--" in raw_args:
        sep_idx = raw_args.index("--")
        passthrough_args = raw_args[sep_idx + 1 :]
        raw_args = raw_args[:sep_idx]
    ctx["passthrough_args"] = passthrough_args

    # Parse remaining args: "--all" → all=True, "--key=val", positional
    for a in raw_args:
        if a.startswith("--"):
            key = a[2:]
            if "=" in key:
                k, v = key.split("=", 1)
                extra_kwargs[k.replace("-", "_")] = v
            else:
                extra_kwargs[key.replace("-", "_")] = True
        elif a.startswith("-") and len(a) > 1 and not a[1:].isdigit():
            extra_kwargs[a[1:].replace("-", "_")] = True
        else:
            extra_args.append(a)

    # Sync CLI build_type flag if provided (--build_type=..., --build-type=..., or --type=...)
    for bt_key in ("build_type", "type"):
        if bt_key in extra_kwargs and isinstance(extra_kwargs[bt_key], str):
            ctx.build_type = normalize_build_type(extra_kwargs[bt_key])
            extra_kwargs["build_type"] = ctx.build_type

    # Resolve the task
    try:
        info = _resolve_task_for_cli(task_name, module)
    except KeyError as exc:
        print(f"[task] {exc}", file=sys.stderr)
        sys.exit(1)

    # If no positional args were given for tasks that accept a target,
    # and there are multiple known targets, ask interactively.
    if not extra_args and not extra_kwargs.get("all"):
        target = _interactive_select_target(info.module, info.short_name)
        if target == "--all":
            extra_kwargs["all"] = True
        elif target:
            extra_args.append(target)

    _invoke_and_exit(info, extra_args, extra_kwargs)


def _resolve_task_for_cli(task_name: str, hint_module: Optional[str] = None):
    """Resolve a task for CLI invocation, raising KeyError with a helpful message."""
    from tasks._core import _resolve_task

    if hint_module:
        canonical = f"{hint_module}.{task_name}"
        t = registry.get(canonical)
        if t:
            return t
        raise KeyError(
            f"Task '{task_name}' not found in module '{hint_module}'. "
            f"Run `task {hint_module} --help` to see available tasks."
        )
    return _resolve_task(task_name)


def _invoke_and_exit(info, args: list, kwargs: dict) -> None:
    from tasks._core import _invoke_task
    try:
        _invoke_task(info, args, kwargs)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        print("\n[task] Aborted by user.", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print(f"[task] Error in '{info.name}': {exc}", file=sys.stderr)
        sys.exit(1)
