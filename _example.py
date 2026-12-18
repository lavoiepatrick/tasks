#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
_example.py – Template for a project-specific tasks.py

Copy this to your project root as ``tasks.py`` and adapt it.
All sections are optional – only set what differs from the defaults.

QUICK SETUP:
  1. git submodule add https://github.com/lavoiepatrick/tasks.git tasks
  2. cp tasks/_example.py MyProject/tasks.py && chmod +x MyProject/tasks.py
  3. Edit the variables below
  4. cd MyProject && ./tasks.py   (or: task)
"""

from pathlib import Path
import subprocess

# Auto-initialize the tasks submodule if the repo was cloned without --recursive
_root = Path(__file__).resolve().parent
if (_root / ".git").exists() and not (_root / "tasks" / "__init__.py").exists():
    subprocess.run(["git", "submodule", "update", "--init", "--", "tasks"], cwd=_root, check=True)

# ─── Required ──────────────────────────────────────────────────────────────

project_name = "MyProject"

# ─── Default module ─────────────────────────────────────────────────────────
# Sets which module "task build" resolves to when the module is omitted.
# e.g. set to "cmake" so that:
#   task build         →  cmake.build
#   task test          →  cmake.test
# Set to "container" for a pure-docker project.
# Leave unset (or comment out) to require the full "task cmake build" syntax.

default_module = "cmake"

# ─── Build directory pattern (configurable per project) ─────────────────────
# The runner uses get_build_dir() which resolves parameters in build_dir_pattern.
# Available placeholders:
#   {{home}}          – user home directory (~/)
#   {{os}}            – OS name in lowercase ('linux', 'darwin', 'windows')
#   {{arch}}          – architecture ('x86_64', 'aarch64')
#   {{project_name}}  – ctx.project_name
#   {{build_type}}    – ctx.build_type ('Debug', 'Release', …)
#   {{project_root}}  – project root directory
#
# Default: "{{project_root}}/build"
# Example out-of-tree structured build directory:
build_dir_pattern = "{{home}}/build/{{os}}/{{project_name}}/{{build_type}}"

# Default build type for this project (defaults to "Debug" if unset).
# Can be overridden on the command line:
#   task configure RelWithDebInfo
#   task build RelWithDebInfo
#   task build App1 RelWithDebInfo
build_type = "Debug"           # Debug | Release | RelWithDebInfo | MinSizeRel

# ─── CMake / app targets ────────────────────────────────────────────────────
# By default the runner scans subdirectories of <project_root>/app/ and uses
# them as cmake_targets.  Override apps_dir to change the scan directory,
# or set cmake_targets explicitly to skip auto-discovery.

# apps_dir     = "apps"                          # scan a different directory
# cmake_targets = ["ServerApp", "WorkerApp"]     # explicit list (disables scan)

# Extra CMake arguments appended to cmake configure:
# cmake_args = ["-DENABLE_TESTS=ON", "-DUSE_CLANG_TIDY=OFF"]

# ─── Docker / container ─────────────────────────────────────────────────────
# Each subdirectory under docker/ defines a container image (e.g. docker/server/).
# Inside, place a <docker-image>.yaml (e.g. server.yaml or chronosko-server.yaml):
#
#   image: chronosko-server
#   tag: latest
#   files:
#     - src: "{{staging_dir}}/bin/myserver"
#       dst: "."
#     - src: "{{project_root}}/apps/server/templates"
#       dst: "templates"
#   crontab:
#     - "@reboot sleep 30; cd {{target_directory}}; docker compose up -d"
#   targets:
#     prod:
#       host: 192.0.2.10
#       user: deploy
#       directory: /opt/myapp/server
#       compose: docker-compose.prod.yaml
#
# Commands:
#   task container build server
#   task container deploy server prod
#   task container start server
#   task container restart server
#
# Override docker_dir or staging build directory pattern:
# docker_dir                 = "docker"
# docker_build_dir_pattern   = "{{home}}/build/docker/{{image}}"
# docker_registry            = "registry.example.com/myteam"

# ─── Analysis (clang-format / clang-tidy) ───────────────────────────────────
# These already have good defaults; only override what you need.

# format_extensions = [".cpp", ".h", ".hpp", ".c"]
# format_exclude    = ["build", "install", "third_party", "extern"]
# tidy_checks       = "modernize-*,readability-*,-modernize-use-trailing-return-type"
# tidy_fix          = False

# ─── Coverage (gcovr) ───────────────────────────────────────────────────────

# gcovr_excludes     = [r".*_test\.cpp", r".*/third_party/.*"]
# coverage_threshold = 80    # fail if line coverage < 80 %

# ─── Module imports ─────────────────────────────────────────────────────────
# "import tasks.cmake"            → registers ALL tasks from cmake.py
# "from tasks.analysis import X"  → registers only task X

import tasks.cmake       # cmake: configure, build, compile, install, clean, rebuild
import tasks.container   # container: build, push, start, stop, restart, down, logs, deploy

from tasks.analysis import format, tidy, coverage   # format, tidy, and coverage from analysis

# ─── Pre / post hooks ───────────────────────────────────────────────────────
# Name convention:  <module>_<taskname>_pre_hook  or  _post_hook
# Auto-wired – no registration needed.

def cmake_build_pre_hook():
    """Runs before cmake.build – e.g. generate headers or version files."""
    print("[hook] Preparing generated headers…")
    # shell("python scripts/gen_version.py")


def container_build_pre_hook():
    """Runs before container.build – stage the install artifacts."""
    print("[hook] Staging install dir into docker/staging/…")
    # shell(f"rsync -a {ctx.install_dir}/ docker/staging/")


def cmake_test_post_hook():
    """After tests pass, generate the coverage report automatically."""
    run_task("analysis.coverage")


# ─── Project-specific tasks ─────────────────────────────────────────────────
# Functions named task_* are auto-registered under the "project" module.
# Docstring (or the comment line immediately above) becomes the description.
# Bool params → --flags.  Other params → positional CLI args.

# Start REST server, web app and worker
def task_restart_all():
    """Restart all services: server, worker, webapp."""
    run_task("container.restart", "server")
    run_task("container.restart", "worker")
    run_task("container.restart", "webapp")


def task_full_deploy():
    """Build, install, repackage Docker image, then restart all services."""
    run_task("cmake.build", install=True)
    run_task("container.deploy")


# ─── Fine-grained @task control ─────────────────────────────────────────────
# Use @task when you need a custom name, description, or to mark a task as the
# default for the "project" module.

# @task(default=True, description="Full dev cycle – build then start")
# def dev():
#     run_task("cmake.build")
#     run_task("container.start")

# Allow running ./tasks.py directly as a CLI (e.g. ./tasks.py build --all)
if __name__ == "__main__":
    tasks.main()
