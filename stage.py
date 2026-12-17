# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
package.py – Shared tasks for binary/script staging.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from tasks._core import ctx, hook_point, shell, task

import datetime
import hashlib
import json
import os
import re
import shutil
import sys


def find_binary(build_dir: Path, name: str) -> str | None:
    """Find the first file named `name` in build_root up to 2 levels deep."""
    for root, _, files in os.walk(build_dir):
        depth = root[len(str(build_dir)):].count(os.sep)
        if depth > 2:
            continue
        if name in files:
            return os.path.join(root, name)
    return None


def sha256_file(path: str) -> str:
    """Return SHA256 hash of a file."""
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_manifest(manifest_path: Path) -> dict:
    try:
        if os.path.exists(manifest_path):
            with open(manifest_path, 'r') as f:
                return json.load(f)
    except (json.JSONDecodeError, IOError) as e:
        print(f"⚠️  Warning: Could not read manifest ({manifest_path}): {e}")
    return {}


def _save_manifest(manifest_path: Path, manifest: dict) -> None:
    os.makedirs(os.path.dirname(manifest_path) or ".", exist_ok=True)
    with open(manifest_path, 'w') as f:
        json.dump(manifest, f, indent=2)
        f.write('\n')


def _strip_cmake_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _parse_cmake_vars(cmake_text: str) -> dict[str, list[str]]:
    vars_map: dict[str, list[str]] = {}
    cleaned = _strip_cmake_comments(cmake_text)
    for match in re.finditer(r"set\s*\(\s*([A-Za-z0-9_]+)\s+(.*?)\)", cleaned, re.DOTALL):
        vars_map[match.group(1)] = match.group(2).split()
    return vars_map


def _extract_cmake_resources(cmake_text: str, target_name: str, func_name: str) -> list[str]:
    cleaned = _strip_cmake_comments(cmake_text)
    vars_map = _parse_cmake_vars(cmake_text)
    keywords = {"TARGET_NAME", "SCRIPT", "DESTINATION", "SOURCES", "INCLUDE", "LINK", "RESOURCES"}
    pattern = rf"{func_name}\s*\((.*?)\)"

    for match in re.finditer(pattern, cleaned, re.DOTALL):
        tokens = match.group(1).split()
        block_target = None
        block_script = None
        resources: list[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "TARGET_NAME" and i + 1 < len(tokens):
                block_target = tokens[i + 1]
                i += 2
            elif tok == "SCRIPT" and i + 1 < len(tokens):
                block_script = tokens[i + 1]
                i += 2
            elif tok == "RESOURCES":
                i += 1
                while i < len(tokens) and tokens[i] not in keywords:
                    item = tokens[i]
                    var_match = re.fullmatch(r"\$\{([A-Za-z0-9_]+)\}", item)
                    if var_match and var_match.group(1) in vars_map:
                        resources.extend(vars_map[var_match.group(1)])
                    else:
                        resources.append(item)
                    i += 1
            else:
                i += 1

        if target_name in (block_target, block_script):
            return resources
    return []


def _collect_resource_entries(base_dir: Path, items: list[str], file_folder: str) -> list[tuple[Path, str]]:
    entries: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for item in items:
        res_path = Path(item) if os.path.isabs(item) else (base_dir / item)
        res_path = res_path.resolve()
        if not res_path.exists():
            continue
        if res_path.is_dir():
            for child in sorted(res_path.iterdir()):
                if child.is_file() and child not in seen:
                    seen.add(child)
                    entries.append((child, res_path.name))
        elif res_path.is_file() and res_path not in seen:
            seen.add(res_path)
            entries.append((res_path, file_folder))
    return entries


def _discover_target_resources(target: str) -> list[tuple[Path, str]]:
    entries: list[tuple[Path, str]] = []

    apps_dir = Path(ctx.get_apps_dir())
    app_dir = apps_dir / target
    if app_dir.is_dir():
        cmake_file = app_dir / "CMakeLists.txt"
        items: list[str] = []
        if cmake_file.is_file():
            items.extend(_extract_cmake_resources(cmake_file.read_text(), target, "add_app"))
        if (app_dir / "resources").is_dir() and "resources" not in items:
            items.append("resources")
        entries.extend(_collect_resource_entries(app_dir, items, "resources"))

    scripts_dir = Path(ctx.get_scripts_dir())
    scripts_cmake = scripts_dir / "CMakeLists.txt"
    if scripts_cmake.is_file():
        script_items = _extract_cmake_resources(scripts_cmake.read_text(), target, "add_script")
        entries.extend(_collect_resource_entries(scripts_dir, script_items, "scripts"))

    return entries


def _stage_resource_file(src: Path, folder: str, manifest: dict, force: bool = False) -> bool:
    dest_path = ctx.get_staging_dir() / folder / src.name
    sha256 = sha256_file(str(src))
    now = datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')

    if not force and os.path.exists(dest_path):
        old_sha256 = sha256_file(str(dest_path))
        if old_sha256 == sha256:
            print(f"ℹ️  {folder}/{src.name}: already staged (identical resource). No change.")
            return False
        print(f"  replacing: sha256:{old_sha256[:16]}…")

    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
    shutil.copy2(src, dest_path)

    entry: dict[str, str] = {
        "type": "script" if folder == "scripts" else "resource",
        "source": os.path.abspath(src),
        "sha256": sha256,
        "approved": now,
    }
    if folder and folder != "scripts":
        entry["folder"] = folder
    manifest[src.name] = entry

    print(f"✅  {folder}/{src.name} → {dest_path}")
    print(f"    sha256: {sha256[:16]}…")
    return True


def _stage_target_resources(target: str, force: bool = False, file_filter: str = "", folder_override: str = "") -> int:
    entries = _discover_target_resources(target)
    if file_filter:
        entries = [(src, fld) for src, fld in entries if src.name == file_filter or src.as_posix().endswith(file_filter)]
        if not entries:
            print(f"❌ Resource '{file_filter}' not found for target '{target}'")
            sys.exit(1)

    if not entries:
        return 0

    manifest_path = ctx.get_staging_dir() / 'manifest.json'
    manifest = _load_manifest(manifest_path)
    for src, fld in entries:
        dest_folder = folder_override or fld
        _stage_resource_file(src, dest_folder, manifest, force=force)
    _save_manifest(manifest_path, manifest)
    return len(entries)


@task(default=False, description="Stage a built binary (and its resources unless --no-resources), updating manifest.")
def bin(
    name: str,
    build_type: str = "RelWithDebInfo",
    force: bool = False,
    no_resources: bool = False,
    variant: str = "",
    target: str = "",
) -> None:
    resolved_build_type = f"{build_type}-{variant}" if variant else build_type
    build_dir = ctx.get_build_dir(build_type, variant=variant or None)
    dest_path = ctx.get_staging_dir() / 'bin' / name
    manifest_path = ctx.get_staging_dir() / 'manifest.json'

    print(f"[stage.bin] build_dir={build_dir}")
    print(f"[stage.bin] dest_path={dest_path}")
    print(f"[stage.bin] manifest_path={manifest_path}")

    # 1. Locate source binary
    src = find_binary(build_dir, name)
    if not src:
        print(f"❌ Binary '{name}' not found under {build_dir}")
        sys.exit(1)

    # 2. Compute hash & mtime
    sha256 = sha256_file(src)
    built_time = datetime.datetime.fromtimestamp(os.path.getmtime(src)).strftime('%Y-%m-%dT%H:%M:%S')
    now = datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')

    # 3. Check if dest exists and has identical hash → skip binary copy
    skip_binary = False
    if not force and os.path.exists(dest_path):
        old_sha256 = sha256_file(dest_path)
        if old_sha256 == sha256:
            print(f"ℹ️  {name}: already staged (identical binary). No change.")
            skip_binary = True
        else:
            print(f"  replacing: sha256:{old_sha256[:16]}…")

    if not skip_binary:
        # 4. Copy file (preserving metadata: timestamps, permissions)
        os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
        shutil.copy2(src, dest_path)

        # 5. Update manifest
        manifest = _load_manifest(manifest_path)
        manifest[name] = {
            "type": "binary",
            "config": resolved_build_type,
            "source": os.path.abspath(src),
            "sha256": sha256,
            "built": built_time,
            "approved": now
        }
        _save_manifest(manifest_path, manifest)

        # Success output
        print(f"✅  {name} → {dest_path}")
        print(f"    sha256: {sha256[:16]}…")

    if not no_resources:
        res_target = target or name
        if _stage_target_resources(res_target, force=force) == 0 and not target and variant:
            app_dir_name = Path(src).parent.name
            if app_dir_name and app_dir_name != res_target:
                _stage_target_resources(app_dir_name, force=force)


@task(default=False, description="Stage a script (and its resources unless --no-resources) and update manifest.")
def script(
    name: str,
    force: bool = False,
    no_resources: bool = False
) -> None:
    scripts_dir = ctx.get_scripts_dir()
    dest_path = ctx.get_staging_dir() / 'scripts' / name
    manifest_path = ctx.get_staging_dir() / 'manifest.json'

    src = os.path.join(scripts_dir, name)

    # 1. Check source exists
    if not os.path.isfile(src):
        print(f"❌ Script '{name}' not found at {src}")
        sys.exit(1)

    # 2. Compute hash
    sha256 = sha256_file(src)
    now = datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')

    # 3. Skip if identical (unless --force)
    skip_script = False
    if not force and os.path.exists(dest_path):
        old_sha256 = sha256_file(dest_path)
        if old_sha256 == sha256:
            print(f"ℹ️  {name}: already staged (identical). No change.")
            skip_script = True
        else:
            print(f"  replacing: sha256:{old_sha256[:16]}…")

    if not skip_script:
        # 4. Ensure dest directory exists and copy
        dest_dir = os.path.dirname(dest_path)
        if dest_dir:
            os.makedirs(dest_dir, exist_ok=True)
        shutil.copy2(src, dest_path)

        # 5. Update manifest
        manifest = _load_manifest(manifest_path)
        manifest[name] = {
            "type": "script",
            "source": os.path.abspath(src),
            "sha256": sha256,
            "approved": now
        }
        _save_manifest(manifest_path, manifest)

        # Success
        rel_dest = os.path.relpath(dest_path, os.getcwd()) if os.getcwd() in os.path.abspath(dest_path) else dest_path
        print(f"✅  {name} → {rel_dest}")
        print(f"    sha256: {sha256[:16]}…")

    if not no_resources:
        _stage_target_resources(name, force=force)


@task(default=False, description="Stage resources for a target (all or --file) or a direct file/directory path.")
def resource(
    target: str,
    file: str = "",
    folder: str = "",
    force: bool = False
) -> None:
    target_path = Path(target)
    if target_path.exists():
        manifest_path = ctx.get_staging_dir() / 'manifest.json'
        manifest = _load_manifest(manifest_path)
        if target_path.is_dir():
            dest_folder = folder or target_path.name
            files = sorted(p for p in target_path.iterdir() if p.is_file())
            if file:
                files = [p for p in files if p.name == file]
            if not files:
                print(f"❌ No matching resource files found in {target_path}")
                sys.exit(1)
            for p in files:
                _stage_resource_file(p, dest_folder, manifest, force=force)
        else:
            dest_folder = folder or (target_path.parent.name if target_path.parent.name else "resources")
            _stage_resource_file(target_path, dest_folder, manifest, force=force)
        _save_manifest(manifest_path, manifest)
        return

    count = _stage_target_resources(target, force=force, file_filter=file, folder_override=folder)
    if count == 0:
        print(f"❌ No resources found for target '{target}'")
        sys.exit(1)


@task(default=True, description="List binaries and scripts from the manifest.")
def list() -> None:
    manifest_path = ctx.get_staging_dir() / 'manifest.json'

    print(f"Staging manifest: {manifest_path}")
    if not os.path.exists(manifest_path) or os.path.getsize(manifest_path) == 0:
        print("  (nothing staged yet)")
    else:
        with open(manifest_path) as f:
            try:
                m = json.load(f)
            except json.JSONDecodeError:
                m = {}
        if not m:
            print("  (nothing staged yet)")
        for name, info in sorted(m.items()):
            print(f"  {name}")
            print(f"      approved : {info.get('approved', '?')}")
            print(f"      built    : {info.get('built', '?')}")
            print(f"      config   : {info.get('config', '?')}")
            print(f"      sha256   : {info.get('sha256', '?')[:16]}…")
            print()


@task(default=False, description="Update manifest with files already staged.")
def sync() -> None:
    staging_dir = ctx.get_staging_dir()
    manifest_path = ctx.get_staging_dir() / 'manifest.json'

    with open(manifest_path, 'r' if os.path.exists(manifest_path) else 'w') as f:
        try:
            m = json.load(f)
        except Exception:
            m = {}

    now = datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
    found_files = set()

    for root, _, files in os.walk(staging_dir):
        for f in files:
            if f == "manifest.json":
                continue
            filepath = os.path.join(root, f)
            relpath = os.path.relpath(filepath, staging_dir)
        
            with open(filepath, 'rb') as file_obj:
                sha256 = hashlib.sha256(file_obj.read()).hexdigest()
            
            mtime = datetime.datetime.fromtimestamp(os.path.getmtime(filepath)).strftime('%Y-%m-%dT%H:%M:%S')
            name = f
            found_files.add(name)
        
            if name in m:
                if m[name].get('sha256') != sha256:
                    m[name]['sha256'] = sha256
                    m[name]['approved'] = now
                    m[name]['built'] = mtime
                    if 'source' not in m[name]:
                        m[name]['source'] = "manual"
            else:
                folder = relpath.split(os.sep)[0] if os.sep in relpath else ''
                file_type = "binary" if folder == "bin" else "script" if folder == "scripts" else "resource"
                if folder == "tasks": file_type = "task"
            
                m[name] = {
                    "type": file_type,
                    "source": "manual",
                    "sha256": sha256,
                    "built": mtime,
                    "approved": now
                }
                if folder and folder not in ["bin", "scripts"]:
                    m[name]["folder"] = folder

    keys_to_remove = [k for k in m.keys() if k not in found_files]
    for k in keys_to_remove:
        del m[k]

    with open(manifest_path, 'w') as f:
        json.dump(m, f, indent=2)
        f.write('\n')

    print("✅  Manifest synced with current staging directory contents.")
    if keys_to_remove:
        print(f"ℹ️   Removed {len(keys_to_remove)} orphaned entries.")
