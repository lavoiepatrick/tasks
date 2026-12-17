# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
_complete.py – Bash autocompletion engine for the task runner.

Provides intelligent, context-aware command line completion for:
  - Modules: cmake, container, analysis, stage
  - Tasks: build, deploy, start, restart, configure, test, ...
  - Project-specific tasks and default module tasks
  - Discovered container images & directories from docker/
  - Target deployment servers from {docker-image}.yaml
  - Discovered CMake targets from app/ and build types
  - Binaries and scripts for staging
  - Command flags (--all, --clean, --no-cache, etc.)
"""
from __future__ import annotations

import inspect
import os
import sys
from pathlib import Path
from typing import Any, Optional

from tasks._core import ctx, registry


KNOWN_BUILD_TYPES = ["Debug", "Release", "RelWithDebInfo", "MinSizeRel"]


def get_completion_script() -> str:
    """Return the Bash completion script for the task command."""
    return """# Bash completion for task runner
_task_completion() {
    local cur prev words cword
    if declare -F _init_completion >/dev/null 2>&1; then
        _init_completion -n : || return
    else
        cur="${COMP_WORDS[COMP_CWORD]}"
        prev="${COMP_WORDS[COMP_CWORD-1]}"
        words=("${COMP_WORDS[@]}")
        cword=$COMP_CWORD
    fi

    local cmd="${words[0]}"
    if ! command -v "$cmd" >/dev/null 2>&1; then
        if [[ -x "./task" ]]; then
            cmd="./task"
        elif [[ -x "./tasks/task" ]]; then
            cmd="./tasks/task"
        else
            cmd="task"
        fi
    fi

    local candidates
    candidates="$("$cmd" --complete "$cword" "${words[@]}" 2>/dev/null)"

    if [[ -n "$candidates" ]]; then
        COMPREPLY=($(compgen -W "$candidates" -- "$cur"))
    fi
    if declare -F __ltrim_colon_completions >/dev/null 2>&1; then
        __ltrim_colon_completions "$cur"
    fi
}
complete -o default -F _task_completion task
complete -o default -F _task_completion ./task
"""


def install_completion() -> None:
    """Install the Bash completion script to ~/.local/share/bash-completion/completions/task."""
    user_completion_dir = Path.home() / ".local" / "share" / "bash-completion" / "completions"
    try:
        user_completion_dir.mkdir(parents=True, exist_ok=True)
        completion_file = user_completion_dir / "task"
        completion_file.write_text(get_completion_script(), encoding="utf-8")
        print(f"[task] ✅ Bash completion installed to: {completion_file}")
        print("       It will load automatically in new Bash sessions.")
        print("       To use it in your current session, run:")
        print(f"       source {completion_file}")
    except Exception as exc:
        print(f"[task] Warning: Could not write to {user_completion_dir}: {exc}", file=sys.stderr)
        print("You can add the following line to your ~/.bashrc:")
        print('  eval "$(task --completion-script)"')


def complete(cword: int, words: list[str]) -> list[str]:
    """
    Generate completion candidates given the cursor index and words on command line.

    Args:
        cword: 0-based index of the word currently being completed.
        words: list of words on the command line (words[0] is 'task').
    """
    # Ensure words array has at least cword + 1 entries
    while len(words) <= cword:
        words.append("")

    cur = words[cword]

    # Position 1: task <Tab>
    if cword == 1:
        return _complete_root()

    # Determine if words[1] is a known module
    all_modules = registry.modules()
    if words[1] in all_modules:
        module = words[1]
        if cword == 2:
            return _complete_module_tasks(module)
        task_name = words[2]
        words_before = words[3:cword]
    else:
        module = None
        task_name = words[1]
        words_before = words[2:cword]

    # Resolve task info
    info = _resolve_task_info(task_name, module)
    if not info:
        return []

    # If currently typing a flag, suggest task flags
    if cur.startswith("-"):
        return _complete_flags(info)

    # Filter out flags from arguments before cursor to accurately count positional args
    pos_args_before = [w for w in words_before if not w.startswith("-")]
    arg_index = len(pos_args_before)

    # Context-aware argument completions by module / task
    actual_module = info.module
    candidates = _complete_task_arg(actual_module, info.short_name, arg_index, pos_args_before)

    # Also include flags if user wants flags
    flags = _complete_flags(info)
    return list(dict.fromkeys(candidates + flags))


# ---------------------------------------------------------------------------
# Internal Completion Helpers
# ---------------------------------------------------------------------------

def _complete_root() -> list[str]:
    """Candidates for 'task <Tab>'."""
    candidates: list[str] = []

    # 1. Registered modules
    candidates.extend(registry.modules())

    # 2. Tasks from default module (e.g. cmake.build, container.build)
    default_module = ctx.get("default_module")
    if default_module:
        for t in registry.tasks_for_module(default_module):
            candidates.append(t.short_name)
    else:
        # If no default module, include tasks that have unique short names across all modules
        from collections import Counter
        counts = Counter(t.short_name for t in registry.all_tasks())
        for t in registry.all_tasks():
            if counts[t.short_name] == 1:
                candidates.append(t.short_name)

    # 3. Project-specific tasks
    for t in registry.tasks_for_module("project"):
        candidates.append(t.short_name)

    # 4. Global flags
    candidates.extend(["--help", "-h", "--completion-script", "--install-completion"])

    return list(dict.fromkeys(candidates))


def _complete_module_tasks(module: str) -> list[str]:
    """Candidates for 'task <module> <Tab>'."""
    candidates = [t.short_name for t in registry.tasks_for_module(module)]
    candidates.extend(["--help", "-h"])
    return candidates


def _resolve_task_info(task_name: str, hint_module: Optional[str] = None):
    """Resolve TaskInfo for task_name."""
    if hint_module:
        return registry.get(f"{hint_module}.{task_name}")

    default_module = ctx.get("default_module")
    if default_module:
        t = registry.get(f"{default_module}.{task_name}")
        if t:
            return t

    matches = [t for t in registry.all_tasks() if t.short_name == task_name]
    return matches[0] if matches else None


def _complete_flags(info) -> list[str]:
    """Return command line flags for the given task."""
    flags: list[str] = []
    for p in info.params:
        if isinstance(p.default, bool):
            flags.append(f"--{p.name.replace('_', '-')}")
        elif p.name not in ("self", "args", "kwargs"):
            flags.append(f"--{p.name.replace('_', '-')}")
    return flags


def _complete_task_arg(module: str, task_name: str, arg_index: int, args_before: list[str]) -> list[str]:
    """Return candidates for positional arguments of a task."""
    candidates: list[str] = []

    # -----------------------------------------------------------------------
    # Container module
    # -----------------------------------------------------------------------
    if module == "container":
        # Arg 0: image/container name for all container tasks
        if arg_index == 0:
            candidates.extend(_get_container_names())
            if task_name == "build":
                candidates.append("--all")

        # Arg 1: target server name
        elif arg_index == 1 and args_before:
            image_ref = args_before[0]
            candidates.extend(_get_container_targets(image_ref))

    # -----------------------------------------------------------------------
    # CMake module
    # -----------------------------------------------------------------------
    elif module == "cmake":
        if task_name in ("build", "compile", "rebuild"):
            if arg_index == 0:
                candidates.extend(ctx.get("cmake_targets", []))
                candidates.extend(KNOWN_BUILD_TYPES)
                candidates.append("--all")
            elif arg_index == 1:
                # If arg 0 was a target name, suggest build types; if arg 0 was a build type, suggest targets
                if args_before and args_before[0] not in KNOWN_BUILD_TYPES:
                    candidates.extend(KNOWN_BUILD_TYPES)
                elif args_before and args_before[0] in KNOWN_BUILD_TYPES:
                    candidates.extend(ctx.get("cmake_targets", []))
                    candidates.append("--all")

        elif task_name in ("configure", "clean", "test"):
            if arg_index == 0:
                candidates.extend(KNOWN_BUILD_TYPES)

        elif task_name == "run":
            if arg_index == 0:
                candidates.extend(ctx.get("cmake_targets", []))
            elif arg_index == 1:
                candidates.extend(KNOWN_BUILD_TYPES)

        elif task_name in ("install", "install_target"):
            if arg_index == 0:
                candidates.extend(ctx.get("cmake_targets", []))
                candidates.append("--all")
            elif arg_index == 1:
                candidates.extend(KNOWN_BUILD_TYPES)

    # -----------------------------------------------------------------------
    # Stage module
    # -----------------------------------------------------------------------
    elif module == "stage":
        if task_name == "bin":
            if arg_index == 0:
                candidates.extend(_get_stage_binaries())
            elif arg_index == 1:
                candidates.extend(KNOWN_BUILD_TYPES)
        elif task_name == "script":
            if arg_index == 0:
                candidates.extend(_get_stage_scripts())

    # -----------------------------------------------------------------------
    # Analysis module
    # -----------------------------------------------------------------------
    elif module == "analysis":
        if task_name == "coverage":
            if arg_index == 0:
                candidates.extend(ctx.get("cmake_targets", []))

    return candidates


# ---------------------------------------------------------------------------
# Dynamic Project Discovery Helpers
# ---------------------------------------------------------------------------

def _get_container_names() -> list[str]:
    """Return all unique container image names and directory names."""
    try:
        from tasks.container import get_unique_containers
        containers = get_unique_containers()
        names: list[str] = []
        for c in containers:
            if c.dir_name not in names:
                names.append(c.dir_name)
            if c.image_name not in names:
                names.append(c.image_name)
        return names
    except Exception:
        # Fallback to scanning docker/ directory directly
        root = Path(ctx.get("project_root", Path.cwd()))
        docker_dir = root / ctx.get("docker_dir", "docker")
        if docker_dir.is_dir():
            return [d.name for d in docker_dir.iterdir() if d.is_dir() and not d.name.startswith(".")]
        return []


def _get_container_targets(image_ref: str) -> list[str]:
    """Return deployment target names for the given container image."""
    try:
        from tasks.container import resolve_container
        c_def = resolve_container(image_ref)
        if c_def and c_def.targets:
            return list(c_def.targets.keys())
    except Exception:
        pass
    return []


def _get_stage_binaries() -> list[str]:
    """Return executable binary names available for staging."""
    names: set[str] = set()

    # 1. From cmake_targets
    for t in ctx.get("cmake_targets", []):
        names.add(t)

    # 2. From apps directory
    try:
        if hasattr(ctx, "get_apps_dir"):
            apps_dir = ctx.get_apps_dir()
            if apps_dir.is_dir():
                for item in apps_dir.iterdir():
                    if item.is_dir() and not item.name.startswith("."):
                        names.add(item.name)
    except Exception:
        pass

    # 3. From build directory
    try:
        if hasattr(ctx, "get_build_dir"):
            build_dir = ctx.get_build_dir()
            if build_dir.is_dir():
                for root, _, files in os.walk(build_dir):
                    depth = root[len(str(build_dir)):].count(os.sep)
                    if depth > 3:
                        continue
                    for f in files:
                        p = Path(root) / f
                        if p.is_file() and os.access(p, os.X_OK) and not f.endswith((".sh", ".py", ".so", ".a")):
                            names.add(f)
    except Exception:
        pass

    return sorted(names)


def _get_stage_scripts() -> list[str]:
    """Return script names from scripts directory."""
    try:
        if hasattr(ctx, "get_scripts_dir"):
            scripts_dir = ctx.get_scripts_dir()
            if scripts_dir.is_dir():
                return sorted(
                    f.name for f in scripts_dir.iterdir()
                    if f.is_file() and not f.name.startswith(".")
                )
    except Exception:
        pass
    return []
