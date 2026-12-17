# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
container.py – Shared tasks for Docker container management with multi-image
and remote server deployment support.

Directory Structure:
  <project_root>/docker/
    ├── <container_dir_1>/
    │   ├── Dockerfile
    │   ├── <docker-image>.yaml     # Container configuration
    │   ├── cron.txt                # Optional crontab entries
    │   └── docker-compose.yaml     # Optional compose file(s)
    └── <container_dir_2>/
        ├── Dockerfile
        └── <docker-image>.yaml

The {docker-image}.yaml file format:
  image: chronosko-server           # Image name (defaults to directory name)
  tag: latest                       # Optional tag (default: latest)

  files:                            # Files to copy into build staging before docker build
    - src: "{{staging_dir}}/bin/chronosko_server"
      dst: "."
    - src: "{{project_root}}/apps/ChronoSkoServer/certs"
      dst: "certs"
    - src: "{{project_root}}/apps/server/templates"
      dst: "templates"

  crontab:                          # Crontab entries installed on deployment
    - "@reboot sleep 30; cd {{target_directory}}; docker compose up -d"

  targets:                          # Target servers to deploy to
    staging:
      host: 192.0.2.10
      user: deploy
      directory: /opt/myapp/server
      compose: docker-compose.staging.yaml
    prod:
      host: 192.0.2.20
      user: deploy
      directory: /opt/myapp/server
      compose: docker-compose.yaml

Commands:
  task container build [image] [--no-cache] [--push] [--all]
  task container deploy [image] [target] [--no-cache] [--skip-build]
  task container start [image] [target] [--detach] [--build]
  task container stop [image] [target]
  task container restart [image] [target]
  task container down [image] [target] [--volumes]
  task container logs [image] [target] [--follow] [--tail=50]
  task container status [image] [target]
  task container push [image]
  task container save [image] [output]
"""
from __future__ import annotations

import glob
import os
import platform
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import yaml

from tasks._core import ctx, hook_point, shell, task


# ---------------------------------------------------------------------------
# Module defaults
# ---------------------------------------------------------------------------

def _defaults() -> None:
    ctx.setdefault("docker_build_args", {})
    ctx.setdefault("docker_registry", "")
    ctx.setdefault("docker_services", [])


_defaults()


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------

@dataclass
class ContainerDef:
    dir_name: str
    dir_path: Path
    image_name: str
    tag: str
    dockerfile: Path
    yaml_path: Optional[Path]
    files: list[dict[str, str]]
    crontab: list[str]
    cron_file: Optional[Path]
    targets: dict[str, dict[str, Any]]
    raw_yaml: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Path & Pattern Resolution Helpers
# ---------------------------------------------------------------------------

def _resolve_pattern(template: str, **extra_kwargs) -> str:
    """Resolve placeholders in template string (e.g. {{home}}, {{project_root}})."""
    values: dict[str, Any] = {
        "home": str(Path.home()),
        "os": platform.system().lower(),
        "arch": platform.machine().lower(),
        "project_root": ctx.get("project_root", str(Path.cwd().resolve())),
        "project_name": ctx.get("project_name", ""),
    }

    if hasattr(ctx, "get_build_dir"):
        try:
            values["build_dir"] = str(ctx.get_build_dir())
        except Exception:
            pass

    if hasattr(ctx, "get_staging_dir"):
        try:
            values["staging_dir"] = str(ctx.get_staging_dir())
        except Exception:
            pass

    # Merge ctx
    for k, v in ctx.items():
        if not k.startswith("_") and isinstance(v, (str, int, float, Path)):
            values.setdefault(k, str(v))

    # Merge extra_kwargs
    for k, v in extra_kwargs.items():
        if v is not None:
            values[k] = str(v)

    def _repl(match: re.Match) -> str:
        key = match.group(1) or match.group(2)
        if key in values:
            return str(values[key])
        if key in os.environ:
            return os.environ[key]
        return match.group(0)

    resolved = re.sub(r"\{\{\s*(\w+)\s*\}\}|\{\s*(\w+)\s*\}", _repl, template)
    return os.path.expanduser(resolved)


def get_docker_dir() -> Path:
    """Return the base docker/ directory of the project."""
    explicit = ctx.get("docker_dir")
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_absolute() else (Path(ctx.get("project_root", Path.cwd())).resolve() / p)
    root = Path(ctx.get("project_root", Path.cwd())).resolve()
    return root / "docker"


def get_docker_build_dir(image_name: str) -> Path:
    """Return the build staging directory for the given image."""
    pattern = ctx.get("docker_build_dir_pattern", "{{home}}/build/docker/{{image}}")
    resolved = _resolve_pattern(pattern, image=image_name, image_name=image_name)
    p = Path(resolved).expanduser()
    if not p.is_absolute():
        root = Path(ctx.get("project_root", Path.cwd())).resolve()
        p = (root / p).resolve()
    return p


# ---------------------------------------------------------------------------
# Container Discovery & Parsing
# ---------------------------------------------------------------------------

def find_container_yaml(dir_path: Path) -> Optional[Path]:
    """Find the container definition yaml file in dir_path."""
    if not dir_path.is_dir():
        return None

    # Check for direct name match: server.yaml, chronosko-server.yaml, etc.
    for name in [f"{dir_path.name}.yaml", f"{dir_path.name}.yml", "container.yaml", "container.yml", "image.yaml", "image.yml"]:
        candidate = dir_path / name
        if candidate.is_file():
            return candidate

    # Look for any .yaml/.yml file that is not docker-compose
    for p in sorted(dir_path.glob("*.yaml")) + sorted(dir_path.glob("*.yml")):
        lower_name = p.name.lower()
        if lower_name.startswith("docker-compose") or lower_name.startswith("compose"):
            continue
        return p

    return None


def parse_container_def(dir_path: Path) -> ContainerDef:
    """Parse a container directory into a ContainerDef object."""
    yaml_path = find_container_yaml(dir_path)
    yaml_data: dict[str, Any] = {}
    if yaml_path and yaml_path.is_file():
        try:
            with open(yaml_path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
                if isinstance(loaded, dict):
                    yaml_data = loaded
        except Exception as exc:
            print(f"[container] Warning: Failed to parse {yaml_path}: {exc}", file=sys.stderr)

    image_name = (
        yaml_data.get("image")
        or yaml_data.get("image_name")
        or yaml_data.get("name")
        or dir_path.name
    )
    tag = str(yaml_data.get("tag", "latest"))

    # Dockerfile
    dockerfile = dir_path / yaml_data.get("dockerfile", "Dockerfile")
    if not dockerfile.is_file():
        dockerfile = dir_path / "Dockerfile"

    # Files to copy
    files: list[dict[str, str]] = []
    raw_files = yaml_data.get("files") or yaml_data.get("copy") or []
    if isinstance(raw_files, list):
        for item in raw_files:
            if isinstance(item, dict):
                src = item.get("src") or item.get("source") or item.get("from")
                dst = item.get("dst") or item.get("destination") or item.get("dest") or item.get("to") or "."
                if src:
                    files.append({"src": str(src), "dst": str(dst)})
                else:
                    for k, v in item.items():
                        files.append({"src": str(k), "dst": str(v)})
            elif isinstance(item, str):
                files.append({"src": item, "dst": "."})
    elif isinstance(raw_files, dict):
        for k, v in raw_files.items():
            files.append({"src": str(k), "dst": str(v)})

    # Crontab entries
    crontab: list[str] = []
    cron_raw = yaml_data.get("crontab") or yaml_data.get("cron")
    cron_file: Optional[Path] = None
    if isinstance(cron_raw, list):
        crontab = [str(x) for x in cron_raw]
    elif isinstance(cron_raw, str):
        if (dir_path / cron_raw).is_file():
            cron_file = dir_path / cron_raw
            crontab = cron_file.read_text(encoding="utf-8").splitlines()
        else:
            crontab = [line.strip() for line in cron_raw.splitlines() if line.strip()]

    if not crontab and (dir_path / "cron.txt").is_file():
        cron_file = dir_path / "cron.txt"
        crontab = cron_file.read_text(encoding="utf-8").splitlines()

    # Targets
    targets: dict[str, dict[str, Any]] = {}
    raw_targets = yaml_data.get("targets", {})
    if isinstance(raw_targets, list):
        for idx, item in enumerate(raw_targets):
            if isinstance(item, dict):
                t_name = item.get("name") or item.get("target_name") or f"target_{idx + 1}"
                targets[t_name] = item
    elif isinstance(raw_targets, dict):
        targets = {str(k): (v if isinstance(v, dict) else {}) for k, v in raw_targets.items()}

    # Normalize target fields
    normalized_targets: dict[str, dict[str, Any]] = {}
    for t_name, t_val in targets.items():
        compose = (
            t_val.get("compose")
            or t_val.get("docker_compose")
            or t_val.get("compose_file")
            or t_val.get("docker-compose")
        )
        if not compose:
            for c_cand in ["docker-compose.yaml", "docker-compose.yml", "compose.yaml", "compose.yml"]:
                if (dir_path / c_cand).is_file():
                    compose = c_cand
                    break

        t_host = t_val.get("host") or t_val.get("target_host") or t_val.get("hostname") or t_val.get("server") or "localhost"
        t_user = t_val.get("user") or t_val.get("username") or t_val.get("target_user") or os.environ.get("USER", "root")
        raw_dir = t_val.get("directory") or t_val.get("target_directory") or t_val.get("target_dir") or t_val.get("dir") or t_val.get("path") or ""
        t_dir = _resolve_pattern(raw_dir, image=image_name, user=t_user, host=t_host) if raw_dir else ""

        normalized_targets[t_name] = {
            "name": t_name,
            "host": t_host,
            "user": t_user,
            "directory": t_dir,
            "compose": compose,
            "port": int(t_val.get("port") or t_val.get("ssh_port") or 22),
        }

    return ContainerDef(
        dir_name=dir_path.name,
        dir_path=dir_path,
        image_name=image_name,
        tag=tag,
        dockerfile=dockerfile,
        yaml_path=yaml_path,
        files=files,
        crontab=crontab,
        cron_file=cron_file,
        targets=normalized_targets,
        raw_yaml=yaml_data,
    )


def get_containers() -> dict[str, ContainerDef]:
    """
    Scan get_docker_dir() for container definitions.
    Returns a dict mapping both dir_name and image_name to ContainerDef.
    """
    docker_dir = get_docker_dir()
    containers: dict[str, ContainerDef] = {}
    if not docker_dir.is_dir():
        return containers

    for item in sorted(docker_dir.iterdir()):
        if not item.is_dir() or item.name.startswith(".") or item.name in ("__pycache__", "staging"):
            continue

        c_def = parse_container_def(item)
        containers[c_def.dir_name] = c_def
        containers[c_def.image_name] = c_def

    return containers


def get_unique_containers() -> list[ContainerDef]:
    """Return a deduplicated list of ContainerDef objects."""
    all_defs = get_containers()
    seen: set[str] = set()
    unique: list[ContainerDef] = []
    for c in all_defs.values():
        if c.dir_name not in seen:
            seen.add(c.dir_name)
            unique.append(c)
    return unique


def resolve_container(ref: Optional[str]) -> Optional[ContainerDef]:
    """Look up a container by ref (dir_name or image_name)."""
    if not ref:
        return None
    containers = get_containers()
    if ref in containers:
        return containers[ref]
    # Case-insensitive search
    ref_lower = ref.lower()
    for k, v in containers.items():
        if k.lower() == ref_lower:
            return v
    return None


# ---------------------------------------------------------------------------
# Interactive Selection Helpers
# ---------------------------------------------------------------------------

def _pick_container(action: str = "operate on", include_all: bool = False) -> Optional[ContainerDef]:
    """Interactive arrow-key menu to select a container."""
    from tasks._ui import Choice, select

    unique = get_unique_containers()
    if not unique:
        print("[container] No container definitions found in docker/ directory.", file=sys.stderr)
        return None

    if len(unique) == 1 and not include_all:
        return unique[0]

    choices: list[Choice] = []
    if include_all:
        choices.append(Choice(title="--all  (all container images)", value="__all__"))

    for c in unique:
        label = f"{c.dir_name:<20} image: {c.image_name}:{c.tag}"
        choices.append(Choice(title=label, value=c))

    res = select(f"Select container image to {action}:", choices=choices)
    if res == "__all__":
        return "__all__"  # type: ignore[return-value]
    return res


def _pick_target(container_def: ContainerDef) -> Optional[str]:
    """Interactive arrow-key menu to select a deployment target."""
    from tasks._ui import Choice, select

    targets = container_def.targets
    if not targets:
        return None

    if len(targets) == 1:
        return next(iter(targets.keys()))

    choices = [
        Choice(
            title=f"{name:<16} {t['user']}@{t['host']}:{t['directory'] or '~'}",
            value=name,
        )
        for name, t in targets.items()
    ]
    return select(f"Select deployment target for '{container_def.image_name}':", choices=choices)


# ---------------------------------------------------------------------------
# Helper: Compose command builder
# ---------------------------------------------------------------------------

def _compose_cmd_for(
    c: ContainerDef,
    subcmd: str,
    extra: str = "",
    target_name: Optional[str] = None,
) -> str:
    """Build a docker compose command for a container definition."""
    compose_file: Optional[str] = None
    if target_name and target_name in c.targets:
        compose_file = c.targets[target_name].get("compose")

    if not compose_file:
        for candidate in ["docker-compose.yaml", "docker-compose.yml", "compose.yaml", "compose.yml"]:
            if (c.dir_path / candidate).is_file():
                compose_file = str(c.dir_path / candidate)
                break

    if not compose_file:
        build_dir = get_docker_build_dir(c.image_name)
        if (build_dir / "docker-compose.yaml").is_file():
            compose_file = str(build_dir / "docker-compose.yaml")

    compose_flag = f"-f {compose_file}" if compose_file else ""
    project_flag = f"-p {c.image_name}"
    return f"docker compose {compose_flag} {project_flag} {subcmd} {extra}".strip()


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

@task(default=True, description="Build container image from definition and files in {docker-image}.yaml")
def build(
    image: str = None,
    no_cache: bool = False,
    push: bool = False,
    save: bool = True,
    all: bool = False,
) -> None:
    """
    Build Docker image(s) for the specified container.

    Args:
        image:    name of container directory or image; omit for interactive picker
        no_cache: build image without cache
        push:     push image to registry after build
        save:     save image archive as {image}.yyyy-mm-dd.HH:MM.tgz and link {image}.tgz (default: True)
        all:      build all container images in the project
    """
    if all or image == "--all":
        for c in get_unique_containers():
            _build_single_container(c, no_cache=no_cache, push=push, save=save)
        return

    c_def: Optional[ContainerDef] = resolve_container(image)
    if not c_def:
        selection = _pick_container(action="build", include_all=True)
        if selection == "__all__":
            for c in get_unique_containers():
                _build_single_container(c, no_cache=no_cache, push=push, save=save)
            return
        c_def = selection

    if not c_def:
        return

    _build_single_container(c_def, no_cache=no_cache, push=push, save=save)


def _build_single_container(
    c: ContainerDef,
    no_cache: bool = False,
    push: bool = False,
    save: bool = True,
) -> None:
    """Internal implementation to build a single container definition."""
    hook_point("container", "build", "pre")
    hook_point(c.dir_name, "build", "pre")

    build_dir = get_docker_build_dir(c.image_name)
    build_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n[container] 🔨 Building '{c.image_name}' in {build_dir}")

    # 1. Copy container definition directory contents into build_dir
    for item in c.dir_path.iterdir():
        if item.name.startswith(".") or item.name in ("__pycache__", "bundle") or item.suffix == ".tgz":
            continue
        dest = build_dir / item.name
        if item.is_dir():
            shutil.copytree(item, dest, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dest)

    # 2. Copy external files specified in YAML
    for f_spec in c.files:
        raw_src = _resolve_pattern(f_spec["src"], image=c.image_name, container=c.dir_name)
        raw_dst = _resolve_pattern(f_spec["dst"], image=c.image_name, container=c.dir_name)

        matches = glob.glob(raw_src)
        if not matches:
            src_p = Path(raw_src)
            if not src_p.exists():
                print(f"[container] ⚠️  Warning: File not found: {raw_src}")
                continue
            matches = [raw_src]

        dest_base = build_dir / raw_dst
        for match in matches:
            m_path = Path(match)
            if m_path.is_dir():
                target_dest = dest_base / m_path.name if (dest_base.exists() and dest_base.is_dir()) else dest_base
                shutil.copytree(m_path, target_dest, dirs_exist_ok=True)
            else:
                if dest_base.is_dir() or raw_dst.endswith("/") or raw_dst == ".":
                    dest_base.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(m_path, dest_base / m_path.name)
                else:
                    dest_base.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(m_path, dest_base)
            print(f"[container]   staged: {m_path.name} -> {raw_dst}")

    # 3. Docker build
    tag = c.tag or "latest"
    full_image = f"{c.image_name}:{tag}"
    dockerfile_path = build_dir / "Dockerfile"
    if not dockerfile_path.exists():
        dockerfile_path = c.dockerfile

    build_args_list = []
    for k, v in ctx.get("docker_build_args", {}).items():
        build_args_list.append(f"--build-arg {k}={v}")
    build_args_str = " ".join(build_args_list)
    no_cache_flag = "--no-cache" if no_cache else ""

    cmd = (
        f"docker build -t {full_image} -f {dockerfile_path} "
        f"{build_args_str} {no_cache_flag} {build_dir}"
    ).strip()
    print(f"[container] run: {cmd}")
    shell(cmd)

    # 4. Save archive {image}.yyyy-mm-dd.HH:MM.tgz and link {image}.tgz
    if save:
        timestamp = datetime.now().strftime("%Y-%m-%d.%H:%M")
        archive_name = f"{c.image_name}.{timestamp}.tgz"
        archive_path = build_dir / archive_name
        symlink_path = build_dir / f"{c.image_name}.tgz"

        print(f"[container] Saving archive to {archive_path}...")
        shell(f"docker save {full_image} | gzip > {archive_path}")

        print(f"[container] Updating symlink {symlink_path} -> {archive_name}...")
        if symlink_path.is_symlink() or symlink_path.exists():
            symlink_path.unlink()
        symlink_path.symlink_to(archive_name)

    # 5. Push to registry
    if push and ctx.get("docker_registry"):
        reg = ctx.get("docker_registry").rstrip("/")
        tagged_reg = f"{reg}/{full_image}"
        shell(f"docker tag {full_image} {tagged_reg}")
        shell(f"docker push {tagged_reg}")

    hook_point(c.dir_name, "build", "post")
    hook_point("container", "build", "post")
    print(f"[container] ✅ Image '{full_image}' built successfully.")


@task(description="Deploy image to a target server (docker load, compose up, crontab)")
def deploy(
    image: str = None,
    target: str = None,
    no_cache: bool = False,
    skip_build: bool = False,
) -> None:
    """
    Deploy a container image to a target server.

    Args:
        image:      container name or directory; omit for interactive picker
        target:     target server name defined in {docker-image}.yaml; omit to select
        no_cache:   rebuild image without cache before deploying
        skip_build: skip rebuilding the image archive if already present
    """
    c_def: Optional[ContainerDef] = resolve_container(image)
    if not c_def:
        c_def = _pick_container(action="deploy")
    if not c_def:
        return

    if not target:
        target = _pick_target(c_def)

    if not target:
        if not c_def.targets:
            print(
                f"[container] ❌ No deployment targets defined for '{c_def.image_name}' in "
                f"{c_def.yaml_path.name if c_def.yaml_path else 'yaml'}.",
                file=sys.stderr,
            )
        return

    if target not in c_def.targets:
        print(
            f"[container] ❌ Unknown target '{target}' for '{c_def.image_name}'. "
            f"Available: {', '.join(c_def.targets.keys())}",
            file=sys.stderr,
        )
        return

    t_cfg = c_def.targets[target]
    build_dir = get_docker_build_dir(c_def.image_name)
    archive_path = build_dir / f"{c_def.image_name}.tgz"

    # Build image and archive if missing or requested
    if not skip_build or not archive_path.is_file():
        _build_single_container(c_def, no_cache=no_cache, save=True)

    hook_point("container", "deploy", "pre")
    hook_point(c_def.dir_name, "deploy", "pre")

    print(f"\n[container] 🚀 Deploying '{c_def.image_name}' to target '{target}' ({t_cfg['user']}@{t_cfg['host']})")

    # 1. Prepare bundle
    bundle_dir = build_dir / "bundle"
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    # Copy archive into bundle
    shutil.copy2(archive_path, bundle_dir / f"{c_def.image_name}.tgz")

    # Copy docker-compose if configured
    compose_filename = t_cfg.get("compose")
    if compose_filename:
        compose_src = c_def.dir_path / compose_filename
        if not compose_src.is_file():
            compose_src = build_dir / compose_filename
        if compose_src.is_file():
            shutil.copy2(compose_src, bundle_dir / "docker-compose.yaml")
        else:
            print(f"[container] ⚠️ Warning: Compose file not found: {compose_filename}")

    # Prepare crontab
    target_dir = t_cfg.get("directory", "")
    cron_lines: list[str] = []
    for entry in c_def.crontab:
        resolved_entry = _resolve_pattern(
            entry,
            target_directory=target_dir,
            target_dir=target_dir,
            image=c_def.image_name,
            user=t_cfg.get("user", ""),
            host=t_cfg.get("host", ""),
        )
        cron_lines.append(resolved_entry)

    cron_begin = f"# BEGIN_TASK_CONTAINER {c_def.image_name}"
    cron_end = f"# END_TASK_CONTAINER {c_def.image_name}"
    cron_section = ""
    if cron_lines:
        cron_block = f"{cron_begin}\n" + "\n".join(cron_lines) + f"\n{cron_end}"
        cron_section = f"""
OLD_BLOCK="$(crontab -l 2>/dev/null | awk -v begin="{cron_begin}" -v end="{cron_end}" '
    $0 == begin {{ in_block = 1 }}
    in_block {{ print }}
    $0 == end {{ in_block = 0 }}
' || true)"
NEW_BLOCK="$(cat <<'__TASK_CONTAINER_CRON__'
{cron_block}
__TASK_CONTAINER_CRON__
)"
if [ "$OLD_BLOCK" = "$NEW_BLOCK" ]; then
    echo "[remote] Crontab entries unchanged; skipping crontab update."
else
    echo "[remote] Installing crontab entries..."
    CLEANED_CRON="$(crontab -l 2>/dev/null | awk -v begin="{cron_begin}" -v end="{cron_end}" '
        $0 == begin {{ pending_blank = 0; skip = 1; next }}
        $0 == end {{ skip = 0; next }}
        skip {{ next }}
        /^[[:space:]]*$/ {{ pending_blank = 1; next }}
        {{
            if (pending_blank && printed_any) print ""
            pending_blank = 0
            print
            printed_any = 1
        }}
    ' || true)"
    if [ -n "$CLEANED_CRON" ]; then
        printf '%s\\n\\n%s\\n' "$CLEANED_CRON" "$NEW_BLOCK" | crontab -
    else
        printf '%s\\n' "$NEW_BLOCK" | crontab -
    fi
fi
"""

    # 2. Generate deploy.sh
    deploy_script = f"""#!/usr/bin/env bash
set -e

WORKDIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
trap 'rm -rf "$WORKDIR"' EXIT

echo "[remote] Loading image {c_def.image_name}..."
docker load -i "$WORKDIR/{c_def.image_name}.tgz"

TARGET_DIR="{target_dir}"
if [ -n "$TARGET_DIR" ]; then
    mkdir -p "$TARGET_DIR"
    if [ -f "$WORKDIR/docker-compose.yaml" ]; then
        if [ -f "$TARGET_DIR/docker-compose.yaml" ]; then
            echo "[remote] Stopping previous compose services..."
            docker compose -f "$TARGET_DIR/docker-compose.yaml" down --remove-orphans 2>/dev/null || true
        fi
        cp "$WORKDIR/docker-compose.yaml" "$TARGET_DIR/docker-compose.yaml"
        echo "[remote] Starting new compose services..."
        docker compose -f "$TARGET_DIR/docker-compose.yaml" up -d --remove-orphans
    fi
fi

{cron_section}
docker image prune -f
echo "[remote] Deployment of {c_def.image_name} completed."
"""
    deploy_script_path = bundle_dir / "deploy.sh"
    deploy_script_path.write_text(deploy_script, encoding="utf-8")
    deploy_script_path.chmod(0o755)

    # 3. Transfer and execute
    host = t_cfg.get("host", "localhost")
    user = t_cfg.get("user", os.environ.get("USER", "root"))
    port = t_cfg.get("port", 22)

    if host in ("localhost", "127.0.0.1"):
        print("[container] Running local deployment...")
        shell(f"bash {deploy_script_path}")
    else:
        port_flag = f"-p {port}" if port != 22 else ""
        remote_tmp = f"/tmp/{c_def.image_name}"
        remote_cmd = (
            f"mkdir -p {remote_tmp} && "
            f"cd {remote_tmp} && "
            f"tar -xf - && "
            f"bash ./deploy.sh"
        )
        ssh_cmd = f"tar -C {bundle_dir} -cf - . | ssh {port_flag} {user}@{host} '{remote_cmd}'"
        print(f"[container] Streaming bundle over SSH to {user}@{host}...")
        shell(ssh_cmd)

    hook_point(c_def.dir_name, "deploy", "post")
    hook_point("container", "deploy", "post")
    print(f"[container] ✅ Successfully deployed {c_def.image_name} to {target} ({user}@{host}:{target_dir})")


@task(description="Start service(s) via docker compose up")
def start(image: str = None, target: str = None, detach: bool = True, build: bool = False, stop: bool = True) -> None:
    """
    Start container service(s).

    Args:
        image:  container name or directory; omit for interactive picker
        target: target name for remote execution (optional)
        detach: run in background (-d) [default: True]
        build:  rebuild before starting
    """
    c_def = resolve_container(image) or _pick_container(action="start")
    if not c_def:
        return

    detach_flag = "-d" if detach else ""

    if target and target in c_def.targets:
        t = c_def.targets[target]
        host, user, d = t["host"], t["user"], t["directory"]
        if host not in ("localhost", "127.0.0.1"):
            shell(f"ssh {user}@{host} 'cd {d} && docker compose up {extra}'")
            return

    if build:
        _build_single_container(c_def, no_cache=False, push=False, save=True)

    if stop:
        cmd = _compose_cmd_for(c_def, "stop", "", target_name=target)
        print(f"[container] stop: {cmd}")
        shell(cmd)

    cmd = _compose_cmd_for(c_def, "up", detach_flag, target_name=target)
    print(f"[container] start: {cmd}")
    shell(cmd)


@task(description="Stop service(s) via docker compose stop")
def stop(image: str = None, target: str = None) -> None:
    """
    Stop container service(s).

    Args:
        image:  container name or directory; omit for interactive picker
        target: target name for remote execution (optional)
    """
    c_def = resolve_container(image) or _pick_container(action="stop")
    if not c_def:
        return

    if target and target in c_def.targets:
        t = c_def.targets[target]
        host, user, d = t["host"], t["user"], t["directory"]
        if host not in ("localhost", "127.0.0.1"):
            shell(f"ssh {user}@{host} 'cd {d} && docker compose stop'")
            return

    cmd = _compose_cmd_for(c_def, "stop", target_name=target)
    print(f"[container] stop: {cmd}")
    shell(cmd)


@task(description="Restart service(s) via docker compose restart")
def restart(image: str = None, target: str = None) -> None:
    """
    Restart container service(s).

    Args:
        image:  container name or directory; omit for interactive picker
        target: target name for remote execution (optional)
    """
    c_def = resolve_container(image) or _pick_container(action="restart")
    if not c_def:
        return

    if target and target in c_def.targets:
        t = c_def.targets[target]
        host, user, d = t["host"], t["user"], t["directory"]
        if host not in ("localhost", "127.0.0.1"):
            shell(f"ssh {user}@{host} 'cd {d} && docker compose restart'")
            return

    cmd = _compose_cmd_for(c_def, "stop", target_name=target)
    print(f"[container] stop: {cmd}")
    shell(cmd)
    cmd = _compose_cmd_for(c_def, "up", target_name=target)
    print(f"[container] start: {cmd}")
    shell(cmd)


@task(description="Stop and remove containers/networks via docker compose down")
def down(image: str = None, target: str = None, volumes: bool = False) -> None:
    """
    Stop and remove containers.

    Args:
        image:   container name or directory; omit for interactive picker
        target:  target name for remote execution (optional)
        volumes: remove named volumes (-v)
    """
    c_def = resolve_container(image) or _pick_container(action="down")
    if not c_def:
        return

    v_flag = "--volumes" if volumes else ""

    if target and target in c_def.targets:
        t = c_def.targets[target]
        host, user, d = t["host"], t["user"], t["directory"]
        if host not in ("localhost", "127.0.0.1"):
            shell(f"ssh {user}@{host} 'cd {d} && docker compose down {v_flag}'")
            return

    cmd = _compose_cmd_for(c_def, "down", v_flag, target_name=target)
    print(f"[container] down: {cmd}")
    shell(cmd)


@task(description="Show logs for service(s)")
def logs(image: str = None, target: str = None, follow: bool = False, tail: int = 50) -> None:
    """
    Show container logs.

    Args:
        image:  container name or directory; omit for interactive picker
        target: target name for remote execution (optional)
        follow: follow log output (-f)
        tail:   number of lines to show from end (default: 50)
    """
    c_def = resolve_container(image) or _pick_container(action="show logs for")
    if not c_def:
        return

    follow_flag = "-f" if follow else ""
    extra = f"{follow_flag} --tail={tail}".strip()

    if target and target in c_def.targets:
        t = c_def.targets[target]
        host, user, d = t["host"], t["user"], t["directory"]
        if host not in ("localhost", "127.0.0.1"):
            shell(f"ssh {user}@{host} 'cd {d} && docker compose logs {extra}'")
            return

    cmd = _compose_cmd_for(c_def, "logs", extra, target_name=target)
    shell(cmd)


@task(description="Show status of compose services")
def status(image: str = None, target: str = None) -> None:
    """
    Show status of containers.

    Args:
        image:  container name or directory; omit for interactive picker
        target: target name for remote execution (optional)
    """
    c_def = resolve_container(image)
    if not c_def:
        unique = get_unique_containers()
        if len(unique) == 1:
            c_def = unique[0]

    if c_def and target and target in c_def.targets:
        t = c_def.targets[target]
        host, user, d = t["host"], t["user"], t["directory"]
        if host not in ("localhost", "127.0.0.1"):
            shell(f"ssh {user}@{host} 'cd {d} && docker compose ps'")
            return

    if c_def:
        cmd = _compose_cmd_for(c_def, "ps", target_name=target)
        shell(cmd)
    else:
        shell("docker compose ps")


@task(description="Push image to registry")
def push(image: str = None) -> None:
    """Push container image to ctx.docker_registry."""
    c_def = resolve_container(image) or _pick_container(action="push")
    if not c_def:
        return
    reg = ctx.get("docker_registry", "").rstrip("/")
    if not reg:
        print("[container] ctx.docker_registry is not set – cannot push.", file=sys.stderr)
        return
    full_image = f"{c_def.image_name}:{c_def.tag}"
    tagged = f"{reg}/{full_image}"
    shell(f"docker tag {full_image} {tagged}")
    shell(f"docker push {tagged}")


@task(description="Save image to gzipped tar archive ({image}.yyyy-mm-dd.HH:MM.tgz)")
def save(image: str = None, output: str = None) -> None:
    """Save container image to a .tgz archive file."""
    c_def = resolve_container(image) or _pick_container(action="save")
    if not c_def:
        return
    full_image = f"{c_def.image_name}:{c_def.tag}"
    if output:
        out_file = Path(output)
        print(f"[container] Saving {full_image} to {out_file}...")
        out_file.parent.mkdir(parents=True, exist_ok=True)
        shell(f"docker save {full_image} | gzip > {out_file}")
    else:
        build_dir = get_docker_build_dir(c_def.image_name)
        build_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d.%H:%M")
        archive_name = f"{c_def.image_name}.{timestamp}.tgz"
        archive_path = build_dir / archive_name
        symlink_path = build_dir / f"{c_def.image_name}.tgz"

        print(f"[container] Saving {full_image} to {archive_path}...")
        shell(f"docker save {full_image} | gzip > {archive_path}")

        print(f"[container] Updating symlink {symlink_path} -> {archive_name}...")
        if symlink_path.is_symlink() or symlink_path.exists():
            symlink_path.unlink()
        symlink_path.symlink_to(archive_name)
