#!/usr/bin/env python3
"""Create, verify and restore complete AutoTok runtime backups.

Backups include the full data directory (SQLite DB, cookie account JSON,
legacy sessions, video library, VPN configuration and persistent Chromium
profiles), plus selected project configuration. The archive contains account
cookies and proxy secrets; protect it like a password file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

FORMAT = "autotok-full-backup"
FORMAT_VERSION = 3
SUPPORTED_FORMAT_VERSIONS = {1, 2, 3}
CACHE_DIRS = {"Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache", "DawnCache", "Crashpad"}
PROJECT_EXCLUDED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "backups", ".backups", "dist", "build"}
PROJECT_EXCLUDED_FILES = {".coverage"}
TRANSIENT_NAMES = {"SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"}
DATA_BACKUP_DIRS = {"backups", ".backups"}
PRIVATE_DATA_DIRS = (
    "autotok",
    "autotok/accounts",
    "autotok/browser_profiles",
    "autotok/vpn_configs",
    "autotok/vpn_worker_mounts",
    "multilogin",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_free_space(root: Path, required_bytes: int, label: str) -> None:
    try:
        free = shutil.disk_usage(root).free
    except OSError as exc:
        raise OSError(f"cannot determine free space for {label} at {root}: {exc}") from exc
    if free < required_bytes:
        raise OSError(
            f"insufficient free space for {label}: need at least {required_bytes} bytes, "
            f"but only {free} bytes are available under {root}"
        )


def _safe_archive_name(name: str) -> str:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"unsafe archive path: {name!r}")
    return name


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _child_rel(rel_root: Path, name: str) -> str:
    return name if rel_root == Path(".") else (rel_root / name).as_posix()


def _exclusion(section: str, rel: str, reason: str) -> dict:
    return {"section": section, "path": f"{section}/{rel}", "reason": reason}


def _safe_data_symlink(data_dir: Path, link: Path) -> str | None:
    target = os.readlink(link)
    if os.path.isabs(target):
        return None
    resolved = Path(os.path.realpath(link.parent / target))
    if not _is_within(resolved, data_dir):
        return None
    return target


def _scan_data(data_dir: Path, include_env: bool) -> dict:
    files: list[tuple[Path, str]] = []
    symlinks: list[tuple[Path, str, str]] = []
    dirs: list[tuple[Path, str]] = []
    exclusions: list[dict] = []
    for root, dirnames, filenames in os.walk(data_dir, topdown=True, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(data_dir)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            dir_path = root_path / dirname
            rel = _child_rel(rel_root, dirname)
            if dir_path.is_symlink():
                target = os.readlink(dir_path)
                if os.path.isabs(target):
                    exclusions.append(_exclusion("data", rel, "absolute symlink is not portable"))
                else:
                    resolved = Path(os.path.realpath(dir_path.parent / target))
                    if _is_within(resolved, data_dir):
                        symlinks.append((dir_path, rel, target))
                    else:
                        exclusions.append(_exclusion("data", rel, "symlink escapes the data directory"))
                continue
            if dirname in CACHE_DIRS:
                exclusions.append(_exclusion("data", rel, "browser cache directory"))
                continue
            if rel_root == Path(".") and dirname in DATA_BACKUP_DIRS:
                exclusions.append(_exclusion("data", rel, "backup output directory"))
                continue
            kept_dirs.append(dirname)
            dirs.append((dir_path, rel))
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            path = root_path / filename
            rel = _child_rel(rel_root, filename)
            if path.is_symlink():
                target = _safe_data_symlink(data_dir, path)
                if target is None:
                    exclusions.append(_exclusion("data", rel, "unsafe or non-portable symlink"))
                else:
                    symlinks.append((path, rel, target))
                continue
            if not path.is_file():
                exclusions.append(_exclusion("data", rel, "not a regular file"))
                continue
            if rel in {"tiktok.db-wal", "tiktok.db-shm"}:
                exclusions.append(_exclusion("data", rel, "SQLite sidecar captured by the online backup snapshot"))
                continue
            if filename in TRANSIENT_NAMES or filename.endswith((".part", ".tmp")) or filename.startswith(".tmp-"):
                exclusions.append(_exclusion("data", rel, "transient file"))
                continue
            if filename == ".env" and not include_env:
                exclusions.append(_exclusion("data", rel, "environment file excluded by --exclude-env"))
                continue
            files.append((path, rel))
    return {"files": files, "symlinks": symlinks, "dirs": dirs, "exclusions": exclusions}


def _scan_project(project_dir: Path, data_dir: Path, output: Path, include_env: bool) -> dict:
    files: list[tuple[Path, str]] = []
    dirs: list[tuple[Path, str]] = []
    exclusions: list[dict] = []
    project_resolved = project_dir.resolve()
    data_resolved = data_dir.resolve()
    output_resolved = output.resolve()
    try:
        data_rel = data_resolved.relative_to(project_resolved)
    except ValueError:
        data_rel = None
    for root, dirnames, filenames in os.walk(project_dir, topdown=True, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(project_dir)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            dir_path = root_path / dirname
            rel = _child_rel(rel_root, dirname)
            rel_path = Path(rel)
            if dir_path.is_symlink():
                exclusions.append(_exclusion("project", rel, "project symlink is not restored"))
                continue
            if dirname in PROJECT_EXCLUDED_DIRS:
                exclusions.append(_exclusion("project", rel, "excluded project directory"))
                continue
            first = rel_path.parts[0] if rel_path.parts else ""
            if first.startswith(".autotok-restore-") or first.startswith(f".{data_resolved.name}.old-") or first.startswith(f".{data_resolved.name}.failed-restore-"):
                exclusions.append(_exclusion("project", rel, "restore staging or previous runtime data"))
                continue
            if data_rel is not None and (rel_path == data_rel or data_rel in rel_path.parents):
                exclusions.append(_exclusion("project", rel, "runtime data directory"))
                continue
            kept_dirs.append(dirname)
            dirs.append((dir_path, rel))
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            path = root_path / filename
            rel = _child_rel(rel_root, filename)
            if path.is_symlink():
                exclusions.append(_exclusion("project", rel, "project symlink is not restored"))
                continue
            if not path.is_file():
                exclusions.append(_exclusion("project", rel, "not a regular file"))
                continue
            if path.resolve() == output_resolved:
                continue
            if data_rel is not None:
                file_rel = Path(rel)
                if file_rel == data_rel or data_rel in file_rel.parents:
                    continue
            if any(part in PROJECT_EXCLUDED_DIRS for part in Path(rel).parts):
                continue
            if filename in PROJECT_EXCLUDED_FILES or path.suffix in {".pyc", ".pyo", ".tmp", ".part"}:
                exclusions.append(_exclusion("project", rel, "excluded project file"))
                continue
            if filename == ".env" and not include_env:
                exclusions.append(_exclusion("project", rel, "environment file excluded by --exclude-env"))
                continue
            files.append((path, rel))
    return {"files": files, "dirs": dirs, "exclusions": exclusions}


def _copy_member(archive: zipfile.ZipFile, content_source: Path, archive_name: str, metadata_source: Path | None = None) -> dict:
    """Stream one file into the ZIP while hashing the exact archived bytes."""
    content_before = content_source.stat()
    metadata_before = (metadata_source or content_source).stat()
    info = zipfile.ZipInfo(archive_name)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (stat.S_IFREG | stat.S_IMODE(metadata_before.st_mode)) << 16
    digest = hashlib.sha256()
    size = 0
    with content_source.open("rb") as src, archive.open(info, "w") as dst:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            dst.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    content_after = content_source.stat()
    if (content_before.st_size, content_before.st_mtime_ns, content_before.st_ino) != (content_after.st_size, content_after.st_mtime_ns, content_after.st_ino):
        raise RuntimeError(f"source changed while being backed up: {content_source}")
    if size != content_before.st_size:
        raise RuntimeError(f"source size changed while being backed up: {content_source}")
    return {
        "path": archive_name,
        "type": "file",
        "size": size,
        "sha256": digest.hexdigest(),
        "mode": stat.S_IMODE(metadata_before.st_mode),
        "uid": metadata_before.st_uid,
        "gid": metadata_before.st_gid,
        "mtime_ns": metadata_before.st_mtime_ns,
    }


def _write_symlink_member(archive: zipfile.ZipFile, link: Path, archive_name: str, target: str) -> dict:
    payload = os.fsencode(target)
    info = zipfile.ZipInfo(archive_name)
    info.compress_type = zipfile.ZIP_DEFLATED
    metadata = os.lstat(link)
    info.external_attr = (stat.S_IFLNK | stat.S_IMODE(metadata.st_mode)) << 16
    digest = hashlib.sha256(payload).hexdigest()
    with archive.open(info, "w") as dst:
        dst.write(payload)
    return {
        "path": archive_name,
        "type": "symlink",
        "size": len(payload),
        "sha256": digest,
        "target": target,
        "mode": stat.S_IMODE(metadata.st_mode),
        "uid": metadata.st_uid,
        "gid": metadata.st_gid,
        "mtime_ns": metadata.st_mtime_ns,
    }


def _sqlite_snapshot(source: Path, destination: Path) -> dict:
    """Create a transactionally consistent SQLite snapshot, including committed WAL data."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst, pages=256, sleep=0.05)
        result = dst.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"SQLite integrity check failed for {source}: {result}")
        table_count = dst.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        user_version = dst.execute("PRAGMA user_version").fetchone()[0]
        return {
            "path": "data/tiktok.db",
            "snapshot_method": "sqlite-online-backup-api",
            "integrity_check": "ok",
            "table_count": int(table_count),
            "user_version": int(user_version),
        }
    finally:
        dst.close()
        src.close()


def _profile_names_from_rels(rels: set[str]) -> set[str]:
    names: set[str] = set()
    for rel in rels:
        parts = rel.split("/")
        if len(parts) >= 3 and parts[0] == "autotok" and parts[1] == "browser_profiles":
            names.add(parts[2])
    return names


def _runtime_inventory(data_entries: list[dict], data_dirs: list[tuple[Path, str]]) -> dict:
    file_rels = {entry["rel"] for entry in data_entries if entry["kind"] == "file"}
    all_rels = file_rels | {rel for _, rel in data_dirs}
    account_files = sorted(rel for rel in file_rels if rel.startswith("autotok/accounts/") and rel.endswith(".json") and rel.count("/") == 2)
    video_files = [rel for rel in file_rels if rel.startswith("VideosDirPath/")]
    sizes = {entry["rel"]: entry.get("size", 0) for entry in data_entries}
    db_entry = next((entry for entry in data_entries if entry["rel"] == "tiktok.db" and entry["kind"] == "file"), None)
    secret_entry = next((entry for entry in data_entries if entry["rel"] == "autotok/.callback_secret" and entry["kind"] == "file"), None)
    profiles_dir = "autotok/browser_profiles" in all_rels or any(rel.startswith("autotok/browser_profiles/") for rel in file_rels)
    inventory = {
        "database": db_entry is not None,
        "database_size": db_entry.get("size") if db_entry else 0,
        "account_store_directory": "autotok/accounts" in all_rels or bool(account_files),
        "account_files": len(account_files),
        "account_names": [Path(rel).stem for rel in account_files],
        "callback_secret": bool(secret_entry and secret_entry.get("size", 0) > 0),
        "browser_profiles_directory": profiles_dir,
        "browser_profile_count": len(_profile_names_from_rels(all_rels)),
        "browser_profile_files": sum(1 for rel in file_rels if rel.startswith("autotok/browser_profiles/")),
        "videos_directory": "VideosDirPath" in all_rels or bool(video_files),
        "video_files": len(video_files),
        "video_bytes": sum(sizes.get(rel, 0) for rel in video_files),
        "vpn_configs_directory": "autotok/vpn_configs" in all_rels or any(rel.startswith("autotok/vpn_configs/") for rel in file_rels),
        "vpn_config_files": sum(1 for rel in file_rels if rel.startswith("autotok/vpn_configs/")),
        "vpn_worker_mount_files": sum(1 for rel in file_rels if rel.startswith("autotok/vpn_worker_mounts/")),
    }
    inventory["recovery_ready"] = bool(
        inventory["database"]
        and inventory["account_store_directory"]
        and inventory["account_files"] > 0
        and (not inventory["browser_profiles_directory"] or inventory["callback_secret"])
    )
    return inventory


def _inventory_warnings(inventory: dict) -> list[str]:
    warnings: list[str] = []
    if not inventory.get("videos_directory"):
        warnings.append("video library directory is absent or empty")
    elif inventory.get("video_files", 0) == 0:
        warnings.append("video library contains no files")
    if inventory.get("browser_profiles_directory") and not inventory.get("callback_secret"):
        warnings.append("browser profiles are present without a callback secret")
    if not inventory.get("vpn_configs_directory"):
        warnings.append("VPN configuration directory is absent")
    return warnings


def _application_info(project_dir: Path) -> dict:
    info = {"name": "autotok", "version": None, "source_revision": None}
    init = project_dir / "autotok" / "__init__.py"
    try:
        match = re.search(r"__version__\s*=\s*['\"]([^'\"]+)", init.read_text(encoding="utf-8"))
        if match:
            info["version"] = match.group(1)
    except OSError:
        pass
    git_dir = project_dir / ".git"
    try:
        if git_dir.is_file():
            text = git_dir.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                git_dir = Path(text.split(":", 1)[1].strip())
                if not git_dir.is_absolute():
                    git_dir = (project_dir / git_dir).resolve()
        if git_dir.is_dir():
            head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
            if head.startswith("ref:"):
                ref = head.split(":", 1)[1].strip()
                ref_path = git_dir / ref
                if ref_path.is_file():
                    info["source_revision"] = ref_path.read_text(encoding="utf-8").strip()
                else:
                    packed = git_dir / "packed-refs"
                    if packed.is_file():
                        for line in packed.read_text(encoding="utf-8").splitlines():
                            if line.endswith(f" {ref}"):
                                info["source_revision"] = line.split()[0]
                                break
            elif re.fullmatch(r"[0-9a-f]{40}", head):
                info["source_revision"] = head
    except OSError:
        pass
    return info


def _planned_entries(data_scan: dict, project_scan: dict) -> list[dict]:
    entries: list[dict] = []
    for path, rel in data_scan["files"]:
        stat_result = path.stat()
        entries.append({"source": path, "archive_name": f"data/{rel}", "kind": "file", "rel": rel, "size": stat_result.st_size})
    for path, rel, target in data_scan["symlinks"]:
        entries.append({"source": path, "archive_name": f"data/{rel}", "kind": "symlink", "rel": rel, "target": target, "size": len(os.fsencode(target))})
    for path, rel in project_scan["files"]:
        stat_result = path.stat()
        entries.append({"source": path, "archive_name": f"project/{rel}", "kind": "file", "rel": rel, "size": stat_result.st_size})
    entries.sort(key=lambda item: item["archive_name"])
    return entries


def _iter_processes():
    proc = Path("/proc")
    if not proc.is_dir():
        return
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
            comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
            yield pid, comm, cmdline
        except OSError:
            continue


def _processes_using_path(root: Path) -> list[dict]:
    root_resolved = root.resolve()
    findings: list[dict] = []
    for pid, comm, cmdline in _iter_processes():
        matched = False
        if str(root_resolved) in cmdline:
            matched = True
        if not matched:
            fd_dir = Path("/proc") / str(pid) / "fd"
            try:
                for fd in fd_dir.iterdir():
                    try:
                        target = os.readlink(fd)
                    except OSError:
                        continue
                    if target == str(root_resolved) or target.startswith(str(root_resolved) + os.sep):
                        matched = True
                        break
            except OSError:
                pass
        if matched:
            findings.append({"pid": pid, "process": comm})
    return findings


def check_browser_processes(data_dir: Path) -> None:
    profile_root = data_dir / "autotok" / "browser_profiles"
    if not profile_root.exists():
        return
    findings = _processes_using_path(profile_root)
    if findings:
        details = ", ".join(f"{item['process']} (pid {item['pid']})" for item in findings[:10])
        raise RuntimeError(f"browser processes are still using {profile_root}: {details}. Stop AutoTok/noVNC services and local browser profiles first.")


def create_backup(
    data_dir: Path,
    output: Path,
    project_dir: Path,
    include_env: bool = True,
    check_processes: bool = False,
    allow_overwrite: bool = False,
) -> Path:
    data_dir = data_dir.expanduser().resolve()
    output = output.expanduser().resolve()
    project_dir = project_dir.expanduser().resolve()
    if not data_dir.is_dir():
        raise FileNotFoundError(f"data directory does not exist: {data_dir}")
    if output == data_dir or data_dir in output.parents:
        raise ValueError("backup output must be outside the data directory")
    if (output.exists() or output.is_symlink()) and not allow_overwrite:
        raise FileExistsError(f"refusing to overwrite existing backup: {output} (use --allow-overwrite to replace it)")
    if check_processes:
        check_browser_processes(data_dir)
    output.parent.mkdir(parents=True, exist_ok=True)

    data_scan = _scan_data(data_dir, include_env)
    if not project_dir.is_dir():
        raise FileNotFoundError(f"project directory does not exist: {project_dir}")
    project_scan = _scan_project(project_dir, data_dir, output, include_env)
    planned = _planned_entries(data_scan, project_scan)
    data_planned = [entry for entry in planned if entry["archive_name"].startswith("data/")]
    if not data_planned:
        raise ValueError("refusing to create a backup without runtime data")
    planned_bytes = sum(int(entry.get("size", 0)) for entry in planned)
    _ensure_free_space(output.parent, planned_bytes + max(64 * 1024 * 1024, planned_bytes // 100), "backup archive")
    data_dirs = [(path, f"data/{rel}") for path, rel in data_scan["dirs"]]
    inventory = _runtime_inventory(data_planned, data_dirs)
    environment_files = sorted(entry["archive_name"] for entry in planned if PurePosixPath(entry["archive_name"]).name == ".env")
    directories = sorted(
        [{"path": f"data/{rel}", "mode": stat.S_IMODE(path.stat().st_mode), "uid": path.stat().st_uid, "gid": path.stat().st_gid} for path, rel in data_scan["dirs"]]
        + [{"path": f"project/{rel}", "mode": stat.S_IMODE(path.stat().st_mode), "uid": path.stat().st_uid, "gid": path.stat().st_gid} for path, rel in project_scan["dirs"]],
        key=lambda item: item["path"],
    )
    exclusions = sorted(data_scan["exclusions"] + project_scan["exclusions"], key=lambda item: (item["section"], item["path"], item["reason"]))

    manifest = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tool": {"name": "tools/autotok_backup.py", "format_version": FORMAT_VERSION},
        "application": _application_info(project_dir),
        "data_directory_name": data_dir.name,
        "project_directory_name": project_dir.name,
        "includes_environment_file": bool(environment_files),
        "environment_files": environment_files,
        "runtime_inventory": inventory,
        "inventory_warnings": _inventory_warnings(inventory),
        "database_snapshot": None,
        "directories": directories,
        "exclusions": exclusions,
        "files": [],
    }

    fd, temp_name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".tmp", dir=output.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with tempfile.TemporaryDirectory(prefix="autotok-sqlite-snapshot-") as snapshot_dir:
            snapshot_root = Path(snapshot_dir)
            with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
                for entry in planned:
                    archive_name = _safe_archive_name(entry["archive_name"])
                    source = entry["source"]
                    if entry["kind"] == "symlink":
                        manifest["files"].append(_write_symlink_member(archive, source, archive_name, entry["target"]))
                        continue
                    if archive_name == "data/tiktok.db":
                        snapshot = snapshot_root / "tiktok.db"
                        manifest["database_snapshot"] = _sqlite_snapshot(source, snapshot)
                        manifest["files"].append(_copy_member(archive, snapshot, archive_name, metadata_source=source))
                    else:
                        manifest["files"].append(_copy_member(archive, source, archive_name))
                manifest["statistics"] = {
                    "file_count": len(manifest["files"]),
                    "total_bytes": sum(item.get("size", 0) for item in manifest["files"]),
                    "data_file_count": sum(1 for item in manifest["files"] if item["path"].startswith("data/")),
                    "project_file_count": sum(1 for item in manifest["files"] if item["path"].startswith("project/")),
                    "symlink_count": sum(1 for item in manifest["files"] if item.get("type") == "symlink"),
                }
                archive.writestr("backup_manifest.json", json.dumps(manifest, indent=2).encode("utf-8"))
        os.chmod(temp_path, 0o600)
        verify_backup(temp_path)
        os.replace(temp_path, output)
        os.chmod(output, 0o600)
        return output
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def _validate_manifest_file_item(item: dict, version: int) -> str:
    try:
        name = _safe_archive_name(item["path"])
        size = item["size"]
        digest = item["sha256"]
    except (KeyError, TypeError) as exc:
        raise ValueError("manifest contains an invalid file entry") from exc
    if not isinstance(size, int) or size < 0 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("manifest contains an invalid file entry")
    if item.get("type", "file") not in {"file", "symlink"}:
        raise ValueError(f"unsupported manifest entry type: {item.get('type')}")
    parts = PurePosixPath(name).parts
    if not parts or parts[0] not in {"data", "project"}:
        raise ValueError(f"unsupported archive section: {name}")
    if parts[0] == "data":
        if len(parts) < 2:
            raise ValueError(f"invalid data path in backup: {name}")
    elif len(parts) < 2 or parts[1] in PROJECT_EXCLUDED_DIRS or parts[1] == "data":
        raise ValueError(f"invalid or excluded project path in backup: {name}")
    return name


def verify_backup(archive_path: Path) -> dict:
    archive_path = archive_path.expanduser().resolve()
    try:
        archive = zipfile.ZipFile(archive_path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"invalid or truncated ZIP archive: {archive_path}") from exc
    with archive:
        bad = archive.testzip()
        if bad:
            raise ValueError(f"corrupt ZIP member: {bad}")
        try:
            manifest = json.loads(archive.read("backup_manifest.json"))
        except (KeyError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
            raise ValueError("backup manifest is missing or invalid") from exc
        if not isinstance(manifest, dict):
            raise ValueError("backup manifest is invalid")
        version = manifest.get("format_version")
        if manifest.get("format") != FORMAT or version not in SUPPORTED_FORMAT_VERSIONS:
            raise ValueError("unsupported AutoTok backup format/version")
        names = archive.namelist()
        members = set(names)
        if len(names) != len(members):
            raise ValueError("archive contains duplicate member names")
        listed: set[str] = set()
        data_file_count = 0
        files = manifest.get("files")
        if not isinstance(files, list):
            raise ValueError("manifest files list is missing or invalid")
        for item in files:
            if not isinstance(item, dict):
                raise ValueError("manifest contains an invalid file entry")
            name = _validate_manifest_file_item(item, version)
            if name in listed:
                raise ValueError(f"duplicate manifest path: {name}")
            listed.add(name)
            if PurePosixPath(name).parts[0] == "data":
                data_file_count += 1
            if name not in members:
                raise ValueError(f"backup member is missing: {name}")
            digest = hashlib.sha256()
            size = 0
            with archive.open(name, "r") as payload:
                for chunk in iter(lambda: payload.read(1024 * 1024), b""):
                    size += len(chunk)
                    digest.update(chunk)
            if size != item["size"]:
                raise ValueError(f"size mismatch: {name}")
            if digest.hexdigest() != item["sha256"]:
                raise ValueError(f"checksum mismatch: {name}")
        if data_file_count == 0:
            raise ValueError("backup contains no runtime data files")
        for section in ("directories", "exclusions"):
            entries = manifest.get(section, [])
            if not isinstance(entries, list):
                raise ValueError(f"manifest {section} list is invalid")
            seen_paths: set[str] = set()
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                    raise ValueError(f"manifest {section} entry is invalid")
                entry_name = _safe_archive_name(entry["path"])
                if entry_name in seen_paths:
                    raise ValueError(f"duplicate manifest {section} path: {entry_name}")
                seen_paths.add(entry_name)
                parts = PurePosixPath(entry_name).parts
                if not parts or parts[0] not in {"data", "project"} or len(parts) < 2:
                    raise ValueError(f"invalid manifest {section} path: {entry_name}")
        allowed = {"backup_manifest.json"} | listed
        extras = members - allowed
        if extras:
            raise ValueError(f"unmanifested archive entries: {', '.join(sorted(extras)[:5])}")
        return manifest


def _manifest_inventory(manifest: dict) -> dict:
    inventory = manifest.get("runtime_inventory")
    if isinstance(inventory, dict):
        return inventory
    files = manifest.get("files", [])
    rels = {PurePosixPath(item["path"]).relative_to("data").as_posix() for item in files if PurePosixPath(item["path"]).parts[0] == "data"}
    file_rels = {PurePosixPath(item["path"]).relative_to("data").as_posix() for item in files if PurePosixPath(item["path"]).parts[0] == "data" and item.get("type", "file") == "file"}
    account_files = [rel for rel in file_rels if rel.startswith("autotok/accounts/") and rel.endswith(".json") and rel.count("/") == 2]
    video_files = [rel for rel in file_rels if rel.startswith("VideosDirPath/")]
    video_file_set = set(video_files)
    return {
        "database": "tiktok.db" in file_rels,
        "account_store_directory": "autotok/accounts" in rels or bool(account_files),
        "account_files": len(account_files),
        "callback_secret": "autotok/.callback_secret" in file_rels,
        "browser_profiles_directory": "autotok/browser_profiles" in rels or any(rel.startswith("autotok/browser_profiles/") for rel in file_rels),
        "browser_profile_count": len(_profile_names_from_rels(rels)),
        "browser_profile_files": sum(1 for rel in file_rels if rel.startswith("autotok/browser_profiles/")),
        "videos_directory": "VideosDirPath" in rels or bool(video_files),
        "video_files": len(video_files),
        "video_bytes": sum(item.get("size", 0) for item in files if PurePosixPath(item["path"]).parts[0] == "data" and PurePosixPath(item["path"]).relative_to("data").as_posix() in video_file_set),
        "vpn_configs_directory": "autotok/vpn_configs" in rels or any(rel.startswith("autotok/vpn_configs/") for rel in file_rels),
        "vpn_config_files": sum(1 for rel in file_rels if rel.startswith("autotok/vpn_configs/")),
        "vpn_worker_mount_files": sum(1 for rel in file_rels if rel.startswith("autotok/vpn_worker_mounts/")),
        "recovery_ready": False,
    }


def _extract_db_member(archive: zipfile.ZipFile, destination: Path) -> dict | None:
    try:
        member = archive.getinfo("data/tiktok.db")
    except KeyError:
        return None
    with archive.open(member) as src, destination.open("wb") as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
    try:
        conn = sqlite3.connect(f"file:{destination}?mode=ro", uri=True, timeout=20)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            tables = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"present": True, "integrity_check": f"error: {exc}", "table_count": 0, "user_version": 0}
    ok = bool(integrity and integrity[0] == "ok")
    return {"present": True, "integrity_check": "ok" if ok else str(integrity), "table_count": int(tables), "user_version": int(user_version)}


def _read_archive_json(archive: zipfile.ZipFile, name: str) -> dict | None:
    try:
        payload = json.loads(archive.read(name))
    except (KeyError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def assess_backup(archive_path: Path, manifest: dict | None = None, assume_verified: bool = False) -> dict:
    archive_path = archive_path.expanduser().resolve()
    if manifest is None or not assume_verified:
        manifest = verify_backup(archive_path)
    inventory = _manifest_inventory(manifest)
    version = manifest.get("format_version", 1)
    checks: list[dict] = []
    warnings: list[str] = []

    def check(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    check("archive_integrity", "ok", "ZIP structure, manifest, sizes and SHA-256 checksums verified")
    check("manifest_valid", "ok", f"format={manifest.get('format')} version={version}")

    manifest_files = manifest.get("files", [])
    account_files = [item["path"] for item in manifest_files if item["path"].startswith("data/autotok/accounts/") and item["path"].endswith(".json") and item.get("type", "file") == "file"]
    data_rels = {PurePosixPath(item["path"]).relative_to("data").as_posix() for item in manifest_files if PurePosixPath(item["path"]).parts[0] == "data"}
    profile_names = _profile_names_from_rels(data_rels)
    video_entries = [item for item in manifest_files if PurePosixPath(item["path"]).parts[0] == "data" and PurePosixPath(item["path"]).relative_to("data").as_posix().startswith("VideosDirPath/")]
    vpn_entries = [item for item in manifest_files if PurePosixPath(item["path"]).parts[0] == "data" and (PurePosixPath(item["path"]).relative_to("data").as_posix().startswith("autotok/vpn_configs/") or PurePosixPath(item["path"]).relative_to("data").as_posix().startswith("autotok/vpn_worker_mounts/"))]
    env_entries = [item["path"] for item in manifest_files if PurePosixPath(item["path"]).name == ".env"]
    secret_entry = next((item for item in manifest_files if item["path"] == "data/autotok/.callback_secret"), None)

    inspect_tmp_dir = archive_path.parent if os.access(archive_path.parent, os.W_OK) else None
    with zipfile.ZipFile(archive_path, "r") as archive:
        with tempfile.TemporaryDirectory(prefix="autotok-inspect-db-", dir=inspect_tmp_dir) as tmp:
            db_info = _extract_db_member(archive, Path(tmp) / "tiktok.db")
        if db_info is None:
            check("database", "failed", "data/tiktok.db is missing")
        elif db_info["integrity_check"] != "ok":
            check("database", "failed", f"SQLite integrity_check returned {db_info['integrity_check']}")
        else:
            check("database", "ok", f"SQLite integrity ok; tables={db_info['table_count']}; user_version={db_info['user_version']}")

        valid_accounts = 0
        invalid_accounts = 0
        accounts_with_proxy = 0
        for name in account_files:
            payload = _read_archive_json(archive, name)
            if payload is None or not isinstance(payload.get("name"), str) or not isinstance(payload.get("cookies", []), list):
                invalid_accounts += 1
                continue
            valid_accounts += 1
            if payload.get("proxy"):
                accounts_with_proxy += 1
        expected_accounts = inventory.get("account_files", len(account_files))
        if expected_accounts and valid_accounts == expected_accounts and invalid_accounts == 0:
            check("accounts", "ok", f"{valid_accounts} account JSON files parsed")
        elif valid_accounts:
            check("accounts", "warning", f"{valid_accounts} valid account JSON files; {invalid_accounts} unreadable")
        else:
            check("accounts", "failed", "no readable account JSON files")

    if profile_names:
        if secret_entry and secret_entry.get("size", 0) > 0:
            check("browser_profiles", "ok", f"{len(profile_names)} persistent browser profile(s); callback secret present")
        else:
            check("browser_profiles", "failed", "browser profiles are present without a non-empty callback secret")
    else:
        check("browser_profiles", "ok", "no persistent browser profiles in archive")

    if inventory.get("videos_directory"):
        video_bytes = sum(item.get("size", 0) for item in video_entries)
        if video_entries:
            check("videos", "ok", f"{len(video_entries)} video file(s), {video_bytes} bytes")
        else:
            check("videos", "warning", "video library directory is present but contains no files")
    else:
        check("videos", "warning", "video library directory is absent")

    if vpn_entries:
        check("vpn", "ok", f"{len(vpn_entries)} VPN config/mount file(s); {accounts_with_proxy} account(s) have proxy assignments")
    elif inventory.get("vpn_configs_directory"):
        check("vpn", "warning", "VPN configuration directory is present but contains no files")
    else:
        check("vpn", "warning", "VPN configuration directory is absent")

    if env_entries:
        check("environment", "ok", f"{len(env_entries)} .env file(s) included; values are not reported")
    else:
        check("environment", "warning", "no .env file is included; current environment must be supplied on the target")

    manual_steps: list[str] = []
    if not env_entries:
        manual_steps.append("Provide the target machine's .env or restore it separately; the archive does not include one.")
    if os.environ.get("AUTOTOK_CALLBACK_SECRET") and not secret_entry:
        manual_steps.append("AUTOTOK_CALLBACK_SECRET is set in this environment but is not stored in the archive; configure it on the target machine.")
    if version < FORMAT_VERSION:
        manual_steps.append("This is an older backup format; directory metadata may be incomplete, so verify empty directories after restore.")
    dependencies = {
        "python": sys.version.split()[0],
        "sqlite3": True,
        "docker": shutil.which("docker") is not None,
    }
    missing_dependencies = [name for name, present in (("docker", dependencies["docker"]),) if not present]
    if missing_dependencies:
        warnings.append("docker CLI was not found; service-managed restore/health checks will be unavailable")
        manual_steps.append("Install Docker or restore the data/project files manually.")

    failed = [item for item in checks if item["status"] == "failed"]
    warned = [item for item in checks if item["status"] == "warning"]
    ready = not failed and bool(inventory.get("database")) and int(inventory.get("account_files") or 0) > 0
    if profile_names and not (secret_entry and secret_entry.get("size", 0) > 0):
        ready = False
    project_file_count = sum(1 for item in manifest_files if item["path"].startswith("project/"))
    return {
        "archive": str(archive_path),
        "archive_integrity": "valid",
        "manifest_valid": True,
        "format": manifest.get("format"),
        "format_version": version,
        "created_at": manifest.get("created_at"),
        "application": manifest.get("application", {}),
        "runtime_data_completeness": {
            "status": "failed" if failed else ("warning" if warned else "ok"),
            "checks": checks,
        },
        "recovery_readiness": {
            "ready": ready,
            "manual_steps": manual_steps,
            "warnings": warnings + [f"{item['name']}: {item['detail']}" for item in warned],
        },
        "inventory": {
            "database": inventory.get("database"),
            "database_size": inventory.get("database_size", 0),
            "account_files": inventory.get("account_files"),
            "browser_profile_count": inventory.get("browser_profile_count", len(profile_names)),
            "video_files": inventory.get("video_files", len(video_entries)),
            "video_bytes": inventory.get("video_bytes", sum(item.get("size", 0) for item in video_entries)),
            "vpn_config_files": inventory.get("vpn_config_files"),
            "vpn_worker_mount_files": inventory.get("vpn_worker_mount_files"),
            "accounts_with_proxy": accounts_with_proxy,
            "environment_files": env_entries,
        },
        "dependencies": dependencies,
        "missing_dependencies": missing_dependencies,
        "recovery_possible_on_another_machine": ready and project_file_count > 0,
    }


def _write_safety_backup(data_dir: Path, backup_dir: Path, project_dir: Path) -> Path | None:
    if not data_dir.exists() or not any(data_dir.iterdir()):
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return create_backup(data_dir, backup_dir / f"AutoTok-before-restore-{stamp}.zip", project_dir, include_env=True)


def _count_files_under(root: Path, relative: str) -> int:
    base = root / relative
    if not base.is_dir():
        return 0
    return sum(1 for path in base.rglob("*") if path.is_file() and not path.is_symlink())


def _validate_account_file(path: Path) -> None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid account JSON file: {path.name}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("name"), str) or not isinstance(payload.get("cookies", []), list):
        raise ValueError(f"invalid account JSON file: {path.name}")


def _validate_staged_data(data_dir: Path, manifest: dict | None = None, require_recovery_ready: bool = False, require_callback_secret: bool = False) -> None:
    if not data_dir.is_dir() or not any(data_dir.iterdir()):
        raise ValueError("restored data directory is empty")
    version = manifest.get("format_version", 1) if manifest else 1
    inventory = manifest.get("runtime_inventory", {}) if manifest else {}
    db = data_dir / "tiktok.db"
    if require_recovery_ready or inventory.get("database") or db.is_file():
        if not db.is_file():
            raise ValueError("restored backup is missing the live database")
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=20)
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise ValueError(f"restored SQLite database failed integrity_check: {result}")
        finally:
            conn.close()

    accounts = data_dir / "autotok" / "accounts"
    account_files = [p for p in accounts.glob("*.json") if p.is_file() and not p.is_symlink()] if accounts.is_dir() else []
    if version >= 2 and inventory.get("account_files") is not None and len(account_files) != inventory["account_files"]:
        raise ValueError(f"account file count mismatch: expected {inventory['account_files']}, found {len(account_files)}")
    for account_file in account_files:
        _validate_account_file(account_file)

    profiles = data_dir / "autotok" / "browser_profiles"
    profile_dirs = [p for p in profiles.iterdir() if p.is_dir() and not p.is_symlink()] if profiles.is_dir() else []
    secret = data_dir / "autotok" / ".callback_secret"
    secret_ok = False
    if secret.is_file() and not secret.is_symlink():
        try:
            secret_ok = bool(secret.read_bytes().strip())
        except OSError:
            secret_ok = False
    if (require_callback_secret or (require_recovery_ready and profile_dirs)) and profile_dirs and not secret_ok:
        raise ValueError("restored browser profiles are missing their callback secret")
    if require_recovery_ready and (not db.is_file() or not account_files):
        raise ValueError("restored backup is missing the live database or account JSON files")

    if version >= 2:
        videos = data_dir / "VideosDirPath"
        if inventory.get("videos_directory"):
            if not videos.is_dir():
                raise ValueError("restored backup is missing the video library directory")
            expected_videos = inventory.get("video_files")
            if expected_videos is not None and _count_files_under(data_dir, "VideosDirPath") != expected_videos:
                raise ValueError("restored video file count does not match the backup manifest")
        if inventory.get("vpn_configs_directory") and not (data_dir / "autotok" / "vpn_configs").exists():
            raise ValueError("restored backup is missing autotok/vpn_configs")
        if inventory.get("browser_profiles_directory") and not profiles.is_dir():
            raise ValueError("restored backup is missing the browser profile directory")
        if inventory.get("account_store_directory") and not accounts.is_dir():
            raise ValueError("restored backup is missing the account store directory")


def _private_permissions(data_dir: Path) -> None:
    for relative in PRIVATE_DATA_DIRS:
        directory = data_dir / relative
        if directory.is_dir() and not directory.is_symlink():
            for current in (directory, *directory.rglob("*")):
                if current.is_dir() and not current.is_symlink():
                    os.chmod(current, 0o700)
    sensitive_files = [
        data_dir / "autotok" / ".callback_secret",
        data_dir / "autotok" / ".env",
    ]
    accounts_dir = data_dir / "autotok" / "accounts"
    if accounts_dir.is_dir() and not accounts_dir.is_symlink():
        sensitive_files.extend(path for path in accounts_dir.glob("*.json") if path.is_file() and not path.is_symlink())
    for sensitive in sensitive_files:
        if sensitive.exists() and not sensitive.is_symlink():
            os.chmod(sensitive, 0o600)


def _apply_manifest_directories(root: Path, manifest: dict, section_prefix: str) -> None:
    for item in manifest.get("directories", []):
        path_name = item.get("path", "")
        parts = PurePosixPath(path_name).parts
        if len(parts) < 2 or parts[0] != section_prefix:
            continue
        target = root.joinpath(*parts[1:])
        target.mkdir(parents=True, exist_ok=True)
        mode = int(item.get("mode", 0o755)) & 0o777
        os.chmod(target, mode)
        if os.geteuid() == 0 and item.get("uid") is not None and item.get("gid") is not None:
            try:
                os.chown(target, int(item["uid"]), int(item["gid"]))
            except OSError:
                pass


def _read_preserved_file(path: Path) -> bytes | None:
    try:
        if path.is_file() and not path.is_symlink():
            return path.read_bytes()
    except OSError:
        return None
    return None


def _write_preserved_file(path: Path, payload: bytes | None) -> None:
    if payload is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            Path(tmp).unlink()
        except FileNotFoundError:
            pass


def _safe_project_parent(project_dir: Path, target: Path) -> list[Path]:
    try:
        rel_parent = target.parent.relative_to(project_dir)
    except ValueError as exc:
        raise ValueError(f"project restore path escapes project directory: {target}") from exc
    missing: list[Path] = []
    cursor = project_dir
    parts = list(rel_parent.parts) if str(rel_parent) != "." else []
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"refusing to restore through symlink: {cursor}")
        if not cursor.exists():
            missing.append(cursor)
        elif not cursor.is_dir():
            raise ValueError(f"project restore parent is not a directory: {cursor}")
    if missing:
        candidate = project_dir
        for part in parts[: len(parts) - len(missing) + 1]:
            candidate = candidate / part
        if not _is_within(candidate.resolve(), project_dir):
            raise ValueError(f"project restore path escapes project directory: {target}")
    return missing


def _rollback_project_changes(changes: list[tuple[Path, Path | None, tuple[int, int]]], created_dirs: list[Path], temp_targets: list[Path]) -> list[str]:
    errors: list[str] = []
    for temp in temp_targets:
        try:
            temp.unlink(missing_ok=True)
        except OSError as exc:
            errors.append(f"{temp}: {exc}")
    for target, saved, owner in reversed(changes):
        try:
            if saved is None:
                if target.is_symlink() or target.is_file():
                    target.unlink(missing_ok=True)
            else:
                temp = target.with_name(f".{target.name}.rollback-tmp")
                shutil.copy2(saved, temp)
                if os.geteuid() == 0:
                    os.chown(temp, owner[0], owner[1])
                os.replace(temp, target)
        except Exception as exc:
            errors.append(f"{target}: {exc}")
    for directory in reversed(created_dirs):
        try:
            directory.rmdir()
        except OSError:
            pass
    return errors


def _rollback_data(data_dir: Path, old_data: Path, moved_old: bool) -> tuple[bool, list[str]]:
    errors: list[str] = []
    failed_data = data_dir.with_name(f".{data_dir.name}.failed-restore-{os.getpid()}-{datetime.now().strftime('%f')}")
    try:
        if data_dir.exists():
            os.replace(data_dir, failed_data)
        if moved_old and old_data.exists():
            os.replace(old_data, data_dir)
            moved_old = False
        if failed_data.exists():
            shutil.rmtree(failed_data, ignore_errors=True)
        return moved_old, errors
    except Exception as exc:
        errors.append(f"runtime data rollback failed for {data_dir} (previous data at {old_data}, failed data at {failed_data}): {exc}")
        return moved_old, errors


def _preserve_previous_data(old_data: Path, backup_dir: Path, stamp: str) -> tuple[Path | None, str | None]:
    if not old_data.exists():
        return None, None
    backup_dir.mkdir(parents=True, exist_ok=True)
    destination = backup_dir / f"{old_data.name}.preserved-{stamp}"
    suffix = 1
    while destination.exists():
        destination = backup_dir / f"{old_data.name}.preserved-{stamp}-{suffix}"
        suffix += 1
    try:
        os.replace(old_data, destination)
        return destination, None
    except OSError:
        try:
            shutil.move(str(old_data), str(destination))
            return destination, None
        except Exception as exc:
            return old_data, str(exc)


def _validate_project_files(prepared: list[tuple[Path, Path, str]], manifest_by_path: dict[str, dict]) -> None:
    for _prepared_target, target, archive_name in prepared:
        item = manifest_by_path.get(archive_name)
        if not item:
            raise ValueError(f"restored project file is not present in the manifest: {archive_name}")
        if not target.is_file() or target.is_symlink():
            raise ValueError(f"restored project file is missing: {target}")
        if _sha256(target) != item["sha256"]:
            raise ValueError(f"restored project file checksum mismatch: {archive_name}")


def _unique_backup_destination(backup_dir: Path, name: str) -> Path:
    destination = backup_dir / name
    suffix = 1
    while destination.exists():
        destination = backup_dir / f"{name}-{suffix}"
        suffix += 1
    return destination


def _recover_interrupted_restore(data_dir: Path, backup_dir: Path, warnings: list[str]) -> None:
    parent = data_dir.parent
    old_dirs = sorted(parent.glob(f".{data_dir.name}.old-*"), key=lambda path: path.name)
    failed_dirs = sorted(parent.glob(f".{data_dir.name}.failed-restore-*"), key=lambda path: path.name)
    stage_dirs = sorted(parent.glob(".autotok-restore-*"), key=lambda path: path.name)
    if not old_dirs and not failed_dirs and not stage_dirs:
        return

    if not data_dir.exists():
        candidates = [path for path in old_dirs if path.is_dir() and not path.is_symlink()]
        if len(candidates) == 1:
            os.replace(candidates[0], data_dir)
            warnings.append(f"recovered interrupted restore by moving {candidates[0].name} back to {data_dir}")
            old_dirs = [path for path in old_dirs if path != candidates[0]]
        elif len(candidates) > 1:
            raise RuntimeError(
                "data directory is missing and multiple interrupted-restore copies exist; "
                "manual recovery is required: " + ", ".join(path.name for path in candidates)
            )
        elif failed_dirs:
            raise RuntimeError(
                "data directory is missing and only failed-restore remnants exist; manual recovery is required: "
                + ", ".join(path.name for path in failed_dirs)
            )

    if old_dirs or failed_dirs:
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            warnings.append(f"cannot preserve interrupted-restore data because backup dir is unavailable: {exc}")
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            for orphan in [*old_dirs, *failed_dirs]:
                if not orphan.exists():
                    continue
                try:
                    destination = _unique_backup_destination(backup_dir, f"{orphan.name}.interrupted-{stamp}")
                    os.replace(orphan, destination)
                    warnings.append(f"preserved interrupted-restore data at {destination}")
                except OSError as exc:
                    warnings.append(f"could not preserve interrupted-restore data {orphan}: {exc}")

    for stage in stage_dirs:
        if stage.is_dir() and not stage.is_symlink():
            shutil.rmtree(stage, ignore_errors=True)


def restore_backup_detailed(
    archive_path: Path,
    data_dir: Path,
    project_dir: Path,
    backup_dir: Path,
    restore_env: bool = False,
) -> dict:
    manifest = verify_backup(archive_path)
    data_dir = data_dir.expanduser().resolve()
    project_dir = project_dir.expanduser().resolve()
    backup_dir = backup_dir.expanduser().resolve()
    data_dir.parent.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    check_browser_processes(data_dir)

    version = manifest.get("format_version", 1)
    require_ready = version in {2, 3}
    inventory = manifest.get("runtime_inventory", {})
    if require_ready and inventory.get("recovery_ready") is not True:
        raise ValueError("refusing to restore an archive that is not marked recovery-ready")

    warnings: list[str] = []
    _recover_interrupted_restore(data_dir, backup_dir, warnings)
    safety_backup = _write_safety_backup(data_dir, backup_dir, project_dir)
    manifest_files = manifest.get("files", [])
    data_bytes = sum(int(item.get("size", 0)) for item in manifest_files if str(item.get("path", "")).startswith("data/"))
    project_bytes = sum(int(item.get("size", 0)) for item in manifest_files if str(item.get("path", "")).startswith("project/"))
    restore_required = data_bytes + (2 * project_bytes) + max(128 * 1024 * 1024, (data_bytes + project_bytes) // 10)
    _ensure_free_space(data_dir.parent, restore_required, "restore staging area")
    stage_parent = Path(tempfile.mkdtemp(prefix=".autotok-restore-", dir=data_dir.parent))
    staged_data = stage_parent / data_dir.name
    staged_data.mkdir()
    staged_env_root = stage_parent / "env-files"
    staged_env_root.mkdir()
    staged_project = stage_parent / "project-files"
    staged_project.mkdir()
    rollback_project = stage_parent / "rollback-project"
    rollback_project.mkdir()
    restored_env_files: list[str] = []
    preserved_env_files: list[str] = []
    old_data = data_dir.with_name(f".{data_dir.name}.old-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}")
    moved_old = False
    data_swapped = False
    project_changes: list[tuple[Path, Path | None, tuple[int, int]]] = []
    created_project_dirs: list[Path] = []
    temp_targets: list[Path] = []
    prepared: list[tuple[Path, Path, str]] = []
    preserved_data_env: dict[str, bytes | None] = {}
    preserve_callback_secret = False
    callback_secret_state = "absent"

    try:
        manifest_by_path = {item["path"]: item for item in manifest.get("files", [])}
        with zipfile.ZipFile(archive_path, "r") as archive:
            seen: set[str] = set()
            for item in manifest.get("files", []):
                name = _safe_archive_name(item["path"])
                parts = PurePosixPath(name).parts
                if parts[0] == "data":
                    rel = Path(*parts[1:])
                    target = staged_data / rel
                else:
                    rel = Path(*parts[1:])
                    target = staged_env_root / rel if rel.name == ".env" else staged_project / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                expected_size = int(item["size"])
                expected_hash = item["sha256"]
                digest = hashlib.sha256()
                size = 0
                if item.get("type") == "symlink":
                    payload = archive.read(name)
                    size = len(payload)
                    digest.update(payload)
                    if size != expected_size or digest.hexdigest() != expected_hash:
                        raise ValueError(f"archive member changed during restore: {name}")
                    link_target = os.fsdecode(payload)
                    link_path = PurePosixPath(link_target)
                    resolved = Path(os.path.realpath(target.parent / link_target))
                    if link_path.is_absolute() or ".." in link_path.parts or not _is_within(resolved, staged_data):
                        raise ValueError(f"unsafe symlink target in backup: {name}")
                    target.symlink_to(link_target)
                else:
                    with archive.open(name) as src, target.open("wb") as dst:
                        for chunk in iter(lambda: src.read(1024 * 1024), b""):
                            dst.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                    if size != expected_size or digest.hexdigest() != expected_hash:
                        raise ValueError(f"archive member changed during restore: {name}")
                if item.get("type") != "symlink":
                    os.chmod(target, int(item.get("mode", 0o600)) & 0o777)
                    if os.geteuid() == 0 and item.get("uid") is not None and item.get("gid") is not None:
                        try:
                            os.chown(target, int(item["uid"]), int(item["gid"]))
                        except OSError:
                            pass
                seen.add(name)
            missing = set(manifest_by_path) - seen
            if missing:
                raise ValueError(f"archive members missing during restore: {', '.join(sorted(missing)[:5])}")
            extra = set(archive.namelist()) - {"backup_manifest.json"} - seen
            if extra:
                raise ValueError(f"unmanifested archive entries during restore: {', '.join(sorted(extra)[:5])}")

        _apply_manifest_directories(staged_data, manifest, "data")
        _apply_manifest_directories(staged_project, manifest, "project")
        _private_permissions(staged_data)

        staged_profiles = staged_data / "autotok" / "browser_profiles"
        staged_profile_dirs = [p for p in staged_profiles.iterdir() if p.is_dir() and not p.is_symlink()] if staged_profiles.is_dir() else []
        staged_secret = staged_data / "autotok" / ".callback_secret"
        archived_secret = _read_preserved_file(staged_secret)
        archived_secret_ok = bool(archived_secret and archived_secret.strip())
        current_secret_path = data_dir / "autotok" / ".callback_secret"
        current_secret = _read_preserved_file(current_secret_path)
        current_secret_ok = bool(current_secret and current_secret.strip())
        if staged_profile_dirs and not (archived_secret_ok or current_secret_ok):
            raise ValueError("restore would leave browser profiles without a callback secret")
        preserve_callback_secret = bool(staged_profile_dirs and not archived_secret_ok and current_secret_ok)
        callback_secret_state = "restored" if archived_secret_ok else ("preserved-current" if preserve_callback_secret else "absent")
        if preserve_callback_secret:
            warnings.append("archive has no valid callback secret; the current callback secret will be preserved")
        elif archived_secret_ok and current_secret_ok and archived_secret != current_secret:
            warnings.append("callback secret differs from the current installation; browser callbacks issued before restore will be invalid")

        data_env_rels = [PurePosixPath(item["path"]).relative_to("data").as_posix() for item in manifest.get("files", []) if PurePosixPath(item["path"]).parts[0] == "data" and PurePosixPath(item["path"]).name == ".env"]
        for rel in data_env_rels:
            preserved_data_env[rel] = _read_preserved_file(data_dir / rel)
        if data_env_rels and not restore_env:
            preserved_env_files.extend(f"data/{rel}" for rel in data_env_rels)
            warnings.append(".env file(s) in the data directory were not restored; current environment preserved")
        if restore_env and not any(item["path"] == "project/.env" or PurePosixPath(item["path"]).name == ".env" for item in manifest.get("files", [])):
            warnings.append("restore --restore-env was requested but the archive contains no .env file; current .env preserved")

        _validate_staged_data(
            staged_data,
            manifest,
            require_recovery_ready=require_ready,
            require_callback_secret=bool(staged_profile_dirs and not (archived_secret_ok or current_secret_ok)),
        )

        project_env_files = sorted(path for path in staged_env_root.rglob("*") if path.is_file())
        project_sources = sorted(path for path in staged_project.rglob("*") if path.is_file())
        if restore_env:
            project_sources.extend(project_env_files)
        manifest_project_dirs = [item for item in manifest.get("directories", []) if PurePosixPath(item.get("path", "")).parts[:1] == ("project",)]
        for item in manifest_project_dirs:
            rel = Path(*PurePosixPath(item["path"]).parts[1:])
            target_dir = project_dir / rel
            _safe_project_parent(project_dir, target_dir / ".keep")
            cursor = project_dir
            for part in rel.parts:
                cursor = cursor / part
                if not cursor.exists():
                    cursor.mkdir()
                    created_project_dirs.append(cursor)

        for index, source in enumerate(project_sources):
            if source in project_env_files:
                rel = source.relative_to(staged_env_root)
                archive_name = f"project/{rel.as_posix()}"
            else:
                rel = source.relative_to(staged_project)
                archive_name = f"project/{rel.as_posix()}"
            target = project_dir / rel
            if target.is_symlink():
                raise ValueError(f"refusing to replace symlinked project file: {target}")
            if target.exists() and not target.is_file():
                raise ValueError(f"refusing to replace non-file project path: {target}")
            missing_dirs = _safe_project_parent(project_dir, target)
            for directory in missing_dirs:
                directory.mkdir(parents=True, exist_ok=False)
                created_project_dirs.append(directory)
            prepared_target = stage_parent / f"project-new-{index}"
            shutil.copy2(source, prepared_target)
            item = manifest_by_path.get(archive_name, {})
            if rel.name == ".env":
                os.chmod(prepared_target, 0o600)
            if target.exists() and target.is_file() and not target.is_symlink():
                original_stat = target.stat()
                owner = (original_stat.st_uid, original_stat.st_gid)
                saved = rollback_project / str(index)
                shutil.copy2(target, saved)
                project_changes.append((target, saved, owner))
            else:
                uid = item.get("uid")
                gid = item.get("gid")
                if uid is None or gid is None:
                    parent_stat = target.parent.stat() if target.parent.exists() else project_dir.stat()
                    uid, gid = parent_stat.st_uid, parent_stat.st_gid
                project_changes.append((target, None, (int(uid), int(gid))))
            prepared.append((prepared_target, target, archive_name))

        if data_dir.exists():
            os.replace(data_dir, old_data)
            moved_old = True
        os.replace(staged_data, data_dir)
        data_swapped = True

        if not restore_env:
            for rel, payload in preserved_data_env.items():
                _write_preserved_file(data_dir / rel, payload)
        if preserve_callback_secret:
            _write_preserved_file(data_dir / "autotok" / ".callback_secret", current_secret)
            os.chmod(data_dir / "autotok" / ".callback_secret", 0o600)
        _private_permissions(data_dir)
        _validate_staged_data(data_dir, manifest, require_recovery_ready=require_ready)

        for index, (prepared_target, target, _archive_name) in enumerate(prepared):
            temp_target = target.with_name(f".{target.name}.restore-{os.getpid()}-{index}")
            temp_targets.append(temp_target)
            shutil.copy2(prepared_target, temp_target)
            owner = project_changes[index][2]
            if os.geteuid() == 0:
                os.chown(temp_target, owner[0], owner[1])
            os.replace(temp_target, target)
        _validate_project_files(prepared, manifest_by_path)

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        preserved_old_data, preserve_error = _preserve_previous_data(old_data, backup_dir, stamp)
        if preserve_error:
            warnings.append(f"previous runtime data could not be moved into the backup directory: {preserve_error}")
        moved_old = False

        if restore_env:
            restored_env_files = [archive_name for _prepared_target, _target, archive_name in prepared if PurePosixPath(archive_name).name == ".env"]
            restored_env_files.extend(f"data/{rel}" for rel in data_env_rels)
            restored_env_files = sorted(set(restored_env_files))
        return {
            "safety_backup": safety_backup,
            "previous_data": preserved_old_data,
            "warnings": warnings,
            "restored_env_files": restored_env_files,
            "preserved_env_files": preserved_env_files,
            "callback_secret": callback_secret_state,
        }
    except Exception as original_error:
        rollback_errors: list[str] = []
        if project_changes:
            rollback_errors.extend(_rollback_project_changes(project_changes, created_project_dirs, temp_targets))
        if data_swapped or moved_old:
            moved_old, data_errors = _rollback_data(data_dir, old_data, moved_old)
            rollback_errors.extend(data_errors)
        if rollback_errors:
            message = (
                f"restore failed ({original_error}); rollback also reported: "
                + "; ".join(rollback_errors)
            )
            if safety_backup:
                message += f". Pre-restore safety backup: {safety_backup}"
            message += f". Keep recovery material under {backup_dir} until the installation is verified."
            raise RuntimeError(message) from original_error
        if safety_backup:
            try:
                original_error.add_note(f"pre-restore safety backup: {safety_backup}")
                if old_data.exists():
                    original_error.add_note(f"previous runtime data remnant: {old_data}")
            except Exception:
                pass
        raise
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)


def restore_backup(
    archive_path: Path,
    data_dir: Path,
    project_dir: Path,
    backup_dir: Path,
    restore_env: bool = False,
) -> Path | None:
    report = restore_backup_detailed(archive_path, data_dir, project_dir, backup_dir, restore_env=restore_env)
    safety = report.get("safety_backup")
    return Path(safety) if safety else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create, verify, inspect or restore a complete AutoTok backup")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="create a full runtime backup")
    create.add_argument("--data-dir", type=Path, default=Path("data"))
    create.add_argument("--output", type=Path, default=None)
    create.add_argument("--project-dir", type=Path, default=Path("."))
    create.add_argument("--exclude-env", action="store_true", help="do not include .env files")
    create.add_argument("--allow-active-processes", action="store_true", help="do not check for browser processes using the profile directory")
    create.add_argument("--allow-overwrite", action="store_true", help="replace an existing file at --output")
    verify = sub.add_parser("verify", help="verify archive integrity and recovery readiness")
    verify.add_argument("archive", type=Path)
    inspect = sub.add_parser("inspect", help="print a detailed non-destructive recovery report")
    inspect.add_argument("archive", type=Path)
    inspect.add_argument("--json", action="store_true", help="print the full report as JSON")
    restore = sub.add_parser("restore", help="restore data after stopping AutoTok services")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--data-dir", type=Path, default=Path("data"))
    restore.add_argument("--project-dir", type=Path, default=Path("."))
    restore.add_argument("--backup-dir", type=Path, default=Path("backups"))
    restore.add_argument("--restore-env", action="store_true", help="also replace current .env files with backed-up copies")
    args = parser.parse_args(argv)

    try:
        if args.command == "create":
            output = args.output or Path("backups") / f"AutoTok-backup-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.zip"
            result = create_backup(
                args.data_dir,
                output,
                args.project_dir,
                include_env=not args.exclude_env,
                check_processes=not args.allow_active_processes,
                allow_overwrite=args.allow_overwrite,
            )
            manifest = verify_backup(result)
            report = assess_backup(result, manifest=manifest, assume_verified=True)
            print(f"Backup created and verified: {result}")
            print(f"Files: {len(manifest['files'])}; includes .env: {manifest['includes_environment_file']}")
            inventory = manifest.get("runtime_inventory", {})
            print("Runtime inventory:", json.dumps(inventory, sort_keys=True))
            print(f"Archive integrity: valid; manifest: valid; recovery-ready: {report['recovery_readiness']['ready']}")
            for warning in report["recovery_readiness"]["warnings"]:
                print(f"WARNING: {warning}", file=sys.stderr)
            for step in report["recovery_readiness"]["manual_steps"]:
                print(f"MANUAL: {step}", file=sys.stderr)
            return 0 if report["recovery_readiness"]["ready"] else 2
        if args.command in {"verify", "inspect"}:
            report = assess_backup(args.archive)
            if args.command == "inspect" and args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                print(f"Backup integrity verified: {args.archive}")
                print(f"Created: {report.get('created_at')}; format version: {report.get('format_version')}")
                print(f"Runtime completeness: {report['runtime_data_completeness']['status']}")
                print(f"Recovery-ready: {report['recovery_readiness']['ready']}")
                print(f"Recovery possible on another machine: {report['recovery_possible_on_another_machine']}")
                for warning in report["recovery_readiness"]["warnings"]:
                    print(f"WARNING: {warning}")
                for step in report["recovery_readiness"]["manual_steps"]:
                    print(f"MANUAL: {step}")
            if args.command == "verify" and not report["recovery_readiness"]["ready"]:
                return 2
            return 0
        report = restore_backup_detailed(args.archive, args.data_dir, args.project_dir, args.backup_dir, restore_env=args.restore_env)
        manifest = verify_backup(args.archive)
        print("Restore completed and post-restore validation passed. Restart AutoTok services and verify accounts, videos and schedules.")
        if report.get("safety_backup"):
            print(f"Pre-restore safety backup: {report['safety_backup']}")
        if report.get("previous_data"):
            print(f"Previous runtime data preserved at: {report['previous_data']}")
        if report.get("restored_env_files"):
            print("Restored .env file(s): " + ", ".join(report["restored_env_files"]))
        elif report.get("preserved_env_files"):
            print("Preserved current .env file(s): " + ", ".join(report["preserved_env_files"]))
        if manifest.get("includes_environment_file") and not args.restore_env:
            print("The archive contains .env file(s), but they were not restored. Use --restore-env if you want to restore them.")
        for warning in report.get("warnings", []):
            print(f"WARNING: {warning}", file=sys.stderr)
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
