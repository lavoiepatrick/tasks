# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
_core.py – Task registry, decorators, shared context, and hook system.

This module is the heart of the task runner. It provides:
  - @task decorator to register functions as runnable tasks
  - A shared Context object for inter-module variable sharing
  - A hook system: pre/post hooks auto-discovered by naming convention
  - run_task() helper usable inside tasks.py and shared modules
"""
from __future__ import annotations

import inspect
import os
import platform
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# Shared Context
# ---------------------------------------------------------------------------

class Context(dict):
    """
    A dict that also supports attribute access.

    Modules read shared values from ``ctx``:
        ctx.project_name        -  set in tasks.py as ``project_name = "MyApp"``
        ctx.build_dir_pattern   -  e.g. '{{home}}/build/{{os}}/{{project_name}}/{{build_type}}'
        ctx.get_build_dir()     -  resolves parameters of build_dir_pattern
        ctx.install_dir_pattern -  e.g. '{{home}}/install/{{os}}/{{project_name}}/{{build_type}}'
        ctx.get_install_dir()   -  resolves parameters of install_dir_pattern
        ctx.apps_dir_pattern    -  e.g. '{{home}}/build/{{os}}/{{project_name}}/apps'
        ctx.get_apps_dir()      -  resolves parameters of apps_dir_pattern
        ctx.tests_dir_pattern   -  e.g. '{{home}}/build/{{os}}/{{project_name}}/tests'
        ctx.get_tests_dir()     -  resolves parameters of tests_dir_pattern
        ctx.scripts_dir_pattern -  e.g. '{{home}}/build/{{os}}/{{project_name}}/scripts'
        ctx.get_scripts_dir()   -  resolves parameters of scripts_dir_pattern
        ctx.staging_dir_pattern -  e.g. '{{home}}/staging/{{os}}/{{project_name}}'
        ctx.get_staging_dir()   -  resolves parameters of staging_dir_pattern
    """

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            if name == "build_dir":
                return get_build_dir()
            elif name == "install_dir":
                return get_install_dir()
            elif name == "apps_dir":
                return get_apps_dir()
            elif name == "tests_dir":
                return get_tests_dir()
            elif name == "scripts_dir":
                return get_scripts_dir()
            elif name == "staging_dir":
                return get_staging_dir()
            raise AttributeError(
                f"Context has no attribute '{name}'. "
                "Did you define it in tasks.py or in a module's defaults?"
            ) from None

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def __delattr__(self, name: str) -> None:
        try:
            del self[name]
        except KeyError:
            raise AttributeError(name) from None

    def get(self, key: str, default: Any = None) -> Any:
        if key == "build_dir" and key not in self:
            return get_build_dir()
        elif key == "install_dir" and key not in self:
            return get_install_dir()
        elif key == "apps_dir" and key not in self:
            return get_apps_dir()
        elif key == "tests_dir" and key not in self:
            return get_tests_dir()
        elif key == "scripts_dir" and key not in self:
            return get_scripts_dir()
        elif key == "staging_dir" and key not in self:
            return get_staging_dir()
        return super().get(key, default)

    def get_build_dir(self, build_type: Optional[str] = None, variant: Optional[str] = None, **kwargs) -> Path:
        return get_build_dir(build_type=build_type, variant=variant, **kwargs)

    def get_install_dir(self) -> Path:
        return get_install_dir()

    def get_apps_dir(self) -> Path:
        return get_apps_dir()

    def get_tests_dir(self) -> Path:
        return get_tests_dir()

    def get_scripts_dir(self) -> Path:
        return get_scripts_dir()

    def get_staging_dir(self) -> Path:
        return get_staging_dir()


# Global shared context – imported by every module
ctx = Context()


# ---------------------------------------------------------------------------
# Build directory resolution & build type normalization
# ---------------------------------------------------------------------------

KNOWN_BUILD_TYPES: dict[str, str] = {
    "debug": "Debug",
    "release": "Release",
    "relwithdebinfo": "RelWithDebInfo",
    "minsizerel": "MinSizeRel",
}


def normalize_build_type(bt: Optional[str]) -> Optional[str]:
    """Normalize common build types to canonical CMake casing (e.g. 'relwithdebinfo' -> 'RelWithDebInfo')."""
    if not bt:
        return None
    return KNOWN_BUILD_TYPES.get(bt.lower())


def _get_dir_from_pattern(pattern: str, build_type: Optional[str] = None, **kwargs) -> Path:
    """
    Resolve a project directory from the given pattern.

    Supported parameters in build_dir_pattern:
      {{home}}          – user home directory (Path.home())
      {{os}}            – platform name in lowercase (e.g. 'linux', 'darwin', 'windows')
      {{arch}}          – machine architecture (e.g. 'x86_64', 'aarch64')
      {{project_name}}  – ctx.project_name
      {{build_type}}    – build_type arg, or ctx.build_type (e.g. 'Debug', 'Release')
      {{project_root}}  – ctx.project_root
      Any other variable defined in ctx or passed via kwargs.
    """

    raw_bt = build_type or ctx.get("build_type", "Debug")
    effective_bt = normalize_build_type(raw_bt) or raw_bt or "Debug"

    values: dict[str, Any] = {
        "home": str(Path.home()),
        "os": platform.system().lower(),
        "arch": platform.machine().lower(),
        "project_root": ctx.get("project_root", str(Path.cwd().resolve())),
        "project_name": ctx.get("project_name", "app"),
        "build_type": effective_bt,
    }

    # Include simple scalar values from ctx
    for k, v in ctx.items():
        if not k.startswith("_") and isinstance(v, (str, int, float, Path)):
            values.setdefault(k, str(v))

    # Overrides from kwargs
    for k, v in kwargs.items():
        values[k] = str(v)

    if build_type:
        values["build_type"] = normalize_build_type(build_type) or str(build_type)

    def _repl(match: re.Match) -> str:
        key = match.group(1) or match.group(2)
        if key in values:
            return str(values[key])
        if key in os.environ:
            return os.environ[key]
        raise KeyError(
            f"Unknown placeholder '{{{{{key}}}}}' in build_dir_pattern: '{pattern}'. "
            f"Available parameters: {', '.join(sorted(values.keys()))}"
        )

    resolved = re.sub(r"\{\{\s*(\w+)\s*\}\}|\{\s*(\w+)\s*\}", _repl, pattern)
    p = Path(resolved).expanduser()
    if not p.is_absolute():
        root = Path(values["project_root"])
        p = (root / p).resolve()
    else:
        p = p.resolve()
    return p


def get_build_dir(build_type: Optional[str] = None, variant: Optional[str] = None, **kwargs) -> Path:
    """
    Resolve the project build directory from ctx.build_dir_pattern.
    """
    if "build_dir_pattern" not in ctx and "build_dir" in ctx:
        pattern = str(ctx["build_dir"])
    else:
        pattern = ctx.get("build_dir_pattern", "{{project_root}}/build")

    eff_variant = variant if variant is not None else ctx.get("build_variant", "")
    eff_build_type = build_type or ctx.get("build_type", "Debug")
    if eff_variant:
        if "{{variant}}" in pattern:
            kwargs["variant"] = eff_variant
        elif not str(eff_build_type).endswith(f"-{eff_variant}"):
            eff_build_type = f"{eff_build_type}-{eff_variant}"

    return _get_dir_from_pattern(pattern, eff_build_type, **kwargs)


def get_install_dir() -> Path:
    """
    Resolve the project staging directory from ctx.install_dir_pattern.
    """
    if "install_dir_pattern" not in ctx and "install_dir" in ctx:
        pattern = str(ctx["install_dir"])
    else:
        pattern = ctx.get("install_dir_pattern", "{{project_root}}/install")

    return _get_dir_from_pattern(pattern)


def get_apps_dir() -> Path:
    """
    Resolve the project staging directory from ctx.apps_dir_pattern.
    """
    if "apps_dir_pattern" not in ctx and "apps_dir" in ctx:
        pattern = str(ctx["apps_dir"])
    else:
        pattern = ctx.get("apps_dir_pattern", "{{project_root}}/apps")

    return _get_dir_from_pattern(pattern)


def get_tests_dir() -> Path:
    """
    Resolve the project staging directory from ctx.tests_dir_pattern.
    """
    if "tests_dir_pattern" not in ctx and "tests_dir" in ctx:
        pattern = str(ctx["tests_dir"])
    else:
        pattern = ctx.get("tests_dir_pattern", "{{project_root}}/tests")

    return _get_dir_from_pattern(pattern)


def get_scripts_dir() -> Path:
    """
    Resolve the project staging directory from ctx.scripts_dir_pattern.
    """
    if "scripts_dir_pattern" not in ctx and "scripts_dir" in ctx:
        pattern = str(ctx["scripts_dir"])
    else:
        pattern = ctx.get("scripts_dir_pattern", "{{project_root}}/scripts")

    return _get_dir_from_pattern(pattern)


def get_staging_dir() -> Path:
    """
    Resolve the project staging directory from ctx.staging_dir_pattern.
    """
    if "staging_dir_pattern" not in ctx and "staging_dir" in ctx:
        pattern = str(ctx["staging_dir"])
    else:
        pattern = ctx.get("staging_dir_pattern", "{{project_root}}/staging")

    return _get_dir_from_pattern(pattern)


# ---------------------------------------------------------------------------
# Task metadata
# ---------------------------------------------------------------------------

@dataclass
class TaskInfo:
    fn: Callable
    name: str           # canonical name, e.g. "cmake.build"
    short_name: str     # e.g. "build"
    module: str         # e.g. "cmake"
    description: str
    is_default: bool    # default task for its module
    params: list        # inspect.Parameter list

    def signature_help(self) -> str:
        parts = []
        for p in self.params:
            if p.kind == inspect.Parameter.VAR_POSITIONAL:
                parts.append("[-- args...]")
            elif p.kind == inspect.Parameter.VAR_KEYWORD:
                continue
            elif p.default is inspect.Parameter.empty:
                parts.append(p.name.upper())
            elif isinstance(p.default, bool):
                parts.append(f"[--{p.name}]")
            else:
                default_str = f"={p.default!r}" if p.default is not None else ""
                parts.append(f"[{p.name}{default_str}]")
        return " ".join(parts)


# ---------------------------------------------------------------------------
# Task Registry
# ---------------------------------------------------------------------------

class TaskRegistry:
    """
    Central registry of all discovered tasks and hooks.

    Access via the module-level singleton ``registry``.
    """

    def __init__(self) -> None:
        # canonical_name → TaskInfo
        self._tasks: dict[str, TaskInfo] = {}
        # "module.taskname" → list of (timing, callable)
        self._hooks: dict[str, list[tuple[str, Callable]]] = {}
        # default task per module
        self._defaults: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Task registration
    # ------------------------------------------------------------------

    def register(self, fn: Callable, module: str, name: str,
                 description: str, is_default: bool) -> None:
        canonical = f"{module}.{name}"
        params = [
            p for p in inspect.signature(fn).parameters.values()
            if p.name != "self"
        ]
        info = TaskInfo(
            fn=fn,
            name=canonical,
            short_name=name,
            module=module,
            description=description,
            is_default=is_default,
            params=params,
        )
        self._tasks[canonical] = info
        if is_default:
            self._defaults[module] = canonical

    def get(self, canonical: str) -> Optional[TaskInfo]:
        return self._tasks.get(canonical)

    def tasks_for_module(self, module: str) -> list[TaskInfo]:
        return [t for t in self._tasks.values() if t.module == module]

    def all_tasks(self) -> list[TaskInfo]:
        return list(self._tasks.values())

    def modules(self) -> list[str]:
        seen: list[str] = []
        for t in self._tasks.values():
            if t.module not in seen:
                seen.append(t.module)
        return seen

    def default_for(self, module: str) -> Optional[TaskInfo]:
        canonical = self._defaults.get(module)
        return self._tasks.get(canonical) if canonical else None

    # ------------------------------------------------------------------
    # Hook registration
    # ------------------------------------------------------------------

    def register_hook(self, module: str, task_name: str,
                      timing: str, fn: Callable) -> None:
        key = f"{module}.{task_name}"
        self._hooks.setdefault(key, []).append((timing, fn))

    def hooks_for(self, module: str, task_name: str,
                  timing: str) -> list[Callable]:
        key = f"{module}.{task_name}"
        return [fn for t, fn in self._hooks.get(key, []) if t == timing]


# Module-level singleton
registry = TaskRegistry()


# ---------------------------------------------------------------------------
# @task decorator
# ---------------------------------------------------------------------------

def task(fn: Callable = None, *, description: str = None,
         default: bool = False, name: str = None):
    """
    Decorator that registers a function as a runnable task.

    Usage::

        @task
        def build(): ...

        @task(default=True, description="Configure and build the project")
        def build(): ...

    The module name is inferred from the decorated function's ``__module__``.
    Top-level functions in ``tasks.py`` use the pseudo-module ``"project"``.
    """
    def _decorate(func: Callable) -> Callable:
        mod_full = func.__module__   # e.g. "tasks.cmake" or "__main__"
        if mod_full in ("__main__", "_project_tasks"):
            module_name = "project"
        else:
            # "tasks.cmake" → "cmake"
            parts = mod_full.split(".")
            module_name = parts[-1] if len(parts) > 1 else mod_full

        task_name = name or func.__name__
        # Strip leading "task_" prefix if present (for auto-discovered fns)
        if task_name.startswith("task_"):
            task_name = task_name[len("task_"):]

        doc = inspect.getdoc(func) or ""
        desc = description or (doc.splitlines()[0] if doc else "")
        registry.register(func, module_name, task_name, desc, default)
        return func

    if fn is not None:
        # Called as @task without arguments
        return _decorate(fn)
    # Called as @task(...) with arguments
    return _decorate


# ---------------------------------------------------------------------------
# Hook firing
# ---------------------------------------------------------------------------

def hook_point(module: str, task_name: str, timing: str, *args, **kwargs) -> None:
    """
    Fire all registered hooks for a given module/task/timing combination.

    Shared modules call this at the appropriate point::

        hook_point("cmake", "build", "pre")
        # ... do the actual work ...
        hook_point("cmake", "build", "post")
    """
    for fn in registry.hooks_for(module, task_name, timing):
        _call_with_ctx(fn, *args, **kwargs)


def _call_with_ctx(fn: Callable, *args, **kwargs) -> Any:
    """Call fn, injecting ctx as first arg if the signature accepts it."""
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    if params and params[0].name == "ctx":
        return fn(ctx, *args, **kwargs)
    return fn(*args, **kwargs)


# ---------------------------------------------------------------------------
# run_task() – callable from project tasks.py and other modules
# ---------------------------------------------------------------------------

def run_task(task_ref: str, *args, **kwargs) -> Any:
    """
    Invoke a registered task by name.

    ``task_ref`` can be:
      - canonical:  ``"cmake.build"``
      - short:      ``"build"``  (resolved via default_module first, then all modules)
      - with module: ``"container.restart"``

    Positional args and kwargs are forwarded to the task function.
    """
    info = _resolve_task(task_ref)
    return _invoke_task(info, list(args), kwargs)


def _resolve_task(ref: str) -> TaskInfo:
    candidates = [ref]
    for alt in (ref.replace("-", "_"), ref.replace("_", "-")):
        if alt not in candidates:
            candidates.append(alt)

    # Try canonical first (e.g. "cmake.build")
    for cand in candidates:
        t = registry.get(cand)
        if t:
            return t
    if "." in ref:
        raise KeyError(f"Task '{ref}' not found in registry.")

    # Try default module first (e.g. "build" → "cmake.build" when default_module="cmake")
    default_module = ctx.get("default_module")
    if default_module:
        for cand in candidates:
            t = registry.get(f"{default_module}.{cand}")
            if t:
                return t

    # Search by short name across all modules
    matches = [t for t in registry.all_tasks() if t.short_name in candidates]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(t.name for t in matches)
        raise KeyError(
            f"Ambiguous task '{ref}' – found in multiple modules: {names}. "
            "Use the canonical name (e.g. 'cmake.build') or set default_module in tasks.py."
        )
    raise KeyError(f"Task '{ref}' not found. Run `task --help` to list tasks.")


def _invoke_task(info: TaskInfo, args: list, kwargs: dict) -> Any:
    """
    Build the call signature from CLI args/kwargs and invoke the task function,
    firing pre/post hooks around it.
    """
    module, short = info.module, info.short_name

    # Fire pre-hooks
    hook_point(module, short, "pre")

    sig = inspect.signature(info.fn)
    passthrough = ctx.get("passthrough_args", [])

    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

    full_args = list(args)
    if passthrough and has_var_pos:
        full_args.extend(passthrough)

    if has_var_kw:
        call_kwargs = dict(kwargs)
    else:
        call_kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}

    try:
        bound = sig.bind_partial(*full_args, **call_kwargs)
        bound.apply_defaults()
    except TypeError as exc:
        print(
            f"[task] Invalid arguments for '{info.name}': {exc}",
            file=sys.stderr,
        )
        sig_str = info.signature_help()
        if sig_str:
            print(f"[task] Usage: task {info.name} {sig_str}", file=sys.stderr)
        sys.exit(1)

    result = info.fn(*bound.args, **bound.kwargs)

    # Fire post-hooks
    hook_point(module, short, "post")

    return result


# ---------------------------------------------------------------------------
# Shell helper – available to all task modules
# ---------------------------------------------------------------------------

def shell(cmd: str | list, *, check: bool = True, cwd: str = None,
          env: dict = None, capture: bool = False) -> subprocess.CompletedProcess:
    """
    Run a shell command.

    ``cmd`` can be a string (run via shell) or a list (direct exec).
    Raises ``SystemExit`` on non-zero exit when ``check=True``.
    """
    run_kwargs: dict[str, Any] = dict(
        shell=isinstance(cmd, str),
        cwd=cwd or ctx.get("project_root"),
        env=env,
    )
    if capture:
        run_kwargs["capture_output"] = True
        run_kwargs["text"] = True
    else:
        run_kwargs["stdout"] = None
        run_kwargs["stderr"] = None

    try:
        result = subprocess.run(cmd, **run_kwargs)
        if check and result.returncode != 0:
            sys.exit(result.returncode)
        return result
    except FileNotFoundError as exc:
        print(f"[task] Command not found: {exc}", file=sys.stderr)
        sys.exit(1)
    except PermissionError as exc:
        print(f"[task] Permission denied: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"[task] Shell execution error: {exc}", file=sys.stderr)
        sys.exit(1)
