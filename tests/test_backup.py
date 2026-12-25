import hashlib
import json
import os
import sqlite3
import stat
import zipfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from tools import autotok_backup
from tools.autotok_backup import (
    _copy_member,
    assess_backup,
    create_backup,
    main,
    restore_backup,
    restore_backup_detailed,
    verify_backup,
)


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _zip_members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path, "r") as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _write_zip(path: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)


def _manifest_entry(archive_name: str, payload: bytes, mode: int = 0o600) -> dict:
    return {
        "path": archive_name,
        "type": "file",
        "size": len(payload),
        "sha256": _sha256_bytes(payload),
        "mode": mode,
        "uid": os.getuid(),
        "gid": os.getgid(),
    }


def make_runtime(
    project: Path,
    *,
    accounts=("creator",),
    profiles=("creator",),
    videos=("clip.mp4",),
    vpn=True,
    env=True,
    data_env=True,
    secret=True,
) -> Path:
    data = project / "data"
    accounts_dir = data / "autotok" / "accounts"
    profiles_dir = data / "autotok" / "browser_profiles"
    videos_dir = data / "VideosDirPath"
    accounts_dir.mkdir(parents=True)
    videos_dir.mkdir(parents=True)
    for name in accounts:
        payload = {
            "name": name,
            "cookies": [{"name": "sessionid", "value": f"synthetic-sessionid-{name}", "domain": ".tiktok.com", "path": "/"}],
            "user_agent": "synthetic-agent",
            "proxy": "http://synthetic-user:synthetic-proxy-secret@127.0.0.1:8080" if name == accounts[0] else None,
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        path = accounts_dir / f"{name}.json"
        path.write_text(json.dumps(payload))
        os.chmod(path, 0o600)
    if profiles_dir.parent.exists():
        pass
    profiles_dir.mkdir(parents=True, exist_ok=True)
    for profile in profiles:
        profile_dir = profiles_dir / profile / "Default"
        (profile_dir / "Local Storage" / "leveldb").mkdir(parents=True)
        (profile_dir / "Cookies").write_bytes(b"synthetic-chromium-cookies")
        (profile_dir / "Local Storage" / "leveldb" / "000001.log").write_bytes(b"synthetic-leveldb")
    if secret:
        secret_path = data / "autotok" / ".callback_secret"
        secret_path.write_text("synthetic-callback-secret")
        os.chmod(secret_path, 0o600)
    if data_env:
        env_path = data / "autotok" / ".env"
        env_path.write_text("AUTOTOK_DATA_ENV=synthetic\n")
        os.chmod(env_path, 0o600)
    for video in videos:
        (videos_dir / video).write_bytes(f"video-bytes-{video}".encode())
    if vpn:
        vpn_dir = data / "autotok" / "vpn_configs"
        mounts_dir = data / "autotok" / "vpn_worker_mounts"
        vpn_dir.mkdir(parents=True, exist_ok=True)
        mounts_dir.mkdir(parents=True, exist_ok=True)
        (vpn_dir / "primary.conf").write_text("synthetic-vpn-config")
        (mounts_dir / "mounts.json").write_text('{"synthetic": true}')
    conn = sqlite3.connect(data / "tiktok.db")
    conn.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, username TEXT)")
    conn.execute("CREATE TABLE scheduled_uploads (id INTEGER PRIMARY KEY, account_id INTEGER, source_ref TEXT, status TEXT)")
    for name in accounts:
        conn.execute("INSERT INTO accounts(username) VALUES (?)", (name,))
    if accounts:
        conn.execute("INSERT INTO scheduled_uploads(account_id, source_ref, status) VALUES (1, 'VideosDirPath/clip.mp4', 'pending')")
    conn.commit()
    conn.close()

    (project / "app.py").write_text("VERSION = 'original'\n")
    (project / "docker-compose.yml").write_text("services: {}\n")
    (project / "web").mkdir(exist_ok=True)
    (project / "web" / "app.py").write_text("WEB = True\n")
    (project / ".git").mkdir(exist_ok=True)
    (project / ".git" / "private-index").write_text("must not be backed up")
    if env:
        (project / ".env").write_text("PROJECT_SECRET=original\n")
    return data


def test_backup_verify_and_restore_data_and_env(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = project / "backups" / "backup.zip"

    create_backup(data, archive, project, include_env=True)
    manifest = verify_backup(archive)
    assert manifest["format_version"] == 3
    assert manifest["includes_environment_file"] is True
    assert manifest["runtime_inventory"]["database"] is True
    assert manifest["runtime_inventory"]["callback_secret"] is True
    assert manifest["database_snapshot"]["integrity_check"] == "ok"
    assert manifest["application"]["name"] == "autotok"

    (data / "autotok" / "accounts" / "creator.json").write_text("corrupted")
    (data / "VideosDirPath" / "clip.mp4").unlink()
    safety = restore_backup(archive, data, project, project / "backups", restore_env=True)
    assert safety is not None and safety.is_file()
    assert (data / "autotok" / "accounts" / "creator.json").read_text() == json.dumps({
        "name": "creator",
        "cookies": [{"name": "sessionid", "value": "synthetic-sessionid-creator", "domain": ".tiktok.com", "path": "/"}],
        "user_agent": "synthetic-agent",
        "proxy": "http://synthetic-user:synthetic-proxy-secret@127.0.0.1:8080",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    })
    assert (data / "VideosDirPath" / "clip.mp4").read_bytes() == b"video-bytes-clip.mp4"
    assert (project / ".env").read_text() == "PROJECT_SECRET=original\n"
    conn = sqlite3.connect(data / "tiktok.db")
    assert conn.execute("SELECT username FROM accounts").fetchall() == [("creator",)]
    assert conn.execute("SELECT status FROM scheduled_uploads").fetchall() == [("pending",)]
    conn.close()
    assert (data / "autotok" / ".callback_secret").stat().st_mode & 0o777 == 0o600
    assert (data / "autotok" / "accounts" / "creator.json").stat().st_mode & 0o777 == 0o600
    assert (data / "autotok" / "browser_profiles" / "creator").stat().st_mode & 0o777 == 0o700


def test_backup_manifest_includes_detailed_inventory_and_exclusions(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project, accounts=("one", "two"), profiles=("one", "two"), videos=("a.mp4", "b.mp4"))
    cache = data / "autotok" / "browser_profiles" / "one" / "Cache"
    cache.mkdir(parents=True)
    (cache / "data_0").write_bytes(b"cache")
    (data / "autotok" / "browser_profiles" / "one" / "SingletonLock").write_text("lock")
    empty = data / "autotok" / "vpn_configs" / "empty.d"
    empty.mkdir()
    archive = tmp_path / "full.zip"

    create_backup(data, archive, project, include_env=True)
    manifest = verify_backup(archive)
    inventory = manifest["runtime_inventory"]
    assert inventory["account_files"] == 2
    assert inventory["browser_profile_count"] == 2
    assert inventory["video_files"] == 2
    assert inventory["video_bytes"] == len(b"video-bytes-a.mp4") + len(b"video-bytes-b.mp4")
    assert inventory["vpn_config_files"] >= 1
    assert inventory["vpn_worker_mount_files"] >= 1
    assert inventory["recovery_ready"] is True
    names = {item["path"] for item in manifest["files"]}
    assert not any("Cache/data_0" in name or "SingletonLock" in name for name in names)
    assert any(item["path"] == "data/autotok/vpn_configs/empty.d" for item in manifest["directories"])
    reasons = {(item["section"], item["path"], item["reason"]) for item in manifest["exclusions"]}
    assert ("data", "data/autotok/browser_profiles/one/Cache", "browser cache directory") in reasons
    assert any(reason == "transient file" for _section, _path, reason in reasons)
    file_entry = next(item for item in manifest["files"] if item["path"] == "data/VideosDirPath/a.mp4")
    assert file_entry["uid"] == os.getuid()
    assert file_entry["gid"] == os.getgid()
    assert file_entry["mode"] == (data / "VideosDirPath" / "a.mp4").stat().st_mode & 0o777


def test_empty_account_directory_is_reported_not_recovery_ready(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project, accounts=(), profiles=(), videos=())
    archive = tmp_path / "empty-accounts.zip"
    create_backup(data, archive, project, include_env=False)
    manifest = verify_backup(archive)
    assert manifest["runtime_inventory"]["account_files"] == 0
    assert manifest["runtime_inventory"]["recovery_ready"] is False
    report = assess_backup(archive)
    assert report["recovery_readiness"]["ready"] is False
    with pytest.raises(ValueError, match="not marked recovery-ready"):
        restore_backup(archive, data, project, tmp_path / "safety", restore_env=False)
    assert (data / "tiktok.db").is_file()


def test_symlinks_are_backed_up_when_safe_and_reported_when_not(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    videos = data / "VideosDirPath"
    (videos / "clip.mp4").write_bytes(b"video-bytes-clip.mp4")
    os.symlink("clip.mp4", videos / "linked.mp4")
    os.symlink("/etc/passwd", data / "autotok" / "accounts" / "outside.json")
    archive = tmp_path / "symlinks.zip"

    create_backup(data, archive, project, include_env=False)
    manifest = verify_backup(archive)
    by_path = {item["path"]: item for item in manifest["files"]}
    assert by_path["data/VideosDirPath/linked.mp4"]["type"] == "symlink"
    assert by_path["data/VideosDirPath/linked.mp4"]["target"] == "clip.mp4"
    assert "data/autotok/accounts/outside.json" not in by_path
    assert any(item["path"] == "data/autotok/accounts/outside.json" and "symlink" in item["reason"] for item in manifest["exclusions"])

    (videos / "linked.mp4").unlink()
    (data / "autotok" / "accounts" / "creator.json").write_text("changed")
    restore_backup(archive, data, project, tmp_path / "safety", restore_env=False)
    assert (videos / "linked.mp4").is_symlink()
    assert os.readlink(videos / "linked.mp4") == "clip.mp4"
    assert not (data / "autotok" / "accounts" / "outside.json").exists()


def test_private_files_and_empty_directories_survive_restore(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    empty_profile = data / "autotok" / "browser_profiles" / "empty-profile"
    empty_profile.mkdir()
    archive = tmp_path / "private.zip"
    create_backup(data, archive, project, include_env=False)
    shutil_target = data / "autotok" / "browser_profiles" / "empty-profile"
    import shutil
    shutil.rmtree(shutil_target)
    (data / "autotok" / "accounts" / "creator.json").unlink()
    restore_backup(archive, data, project, tmp_path / "safety", restore_env=False)
    assert shutil_target.is_dir()
    assert (data / "autotok" / "accounts" / "creator.json").stat().st_mode & 0o777 == 0o600
    assert (data / "autotok" / ".callback_secret").stat().st_mode & 0o777 == 0o600


def test_copy_member_detects_source_change(tmp_path, monkeypatch):
    source = tmp_path / "changing.bin"
    source.write_bytes(b"original")
    real_stat = Path.stat
    calls = {"count": 0}

    def fake_stat(self, *args, **kwargs):
        if self == source:
            calls["count"] += 1
            if calls["count"] >= 3:
                real = real_stat(self)
                return SimpleNamespace(st_size=real.st_size, st_mtime_ns=real.st_mtime_ns + 1, st_ino=real.st_ino)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    with zipfile.ZipFile(tmp_path / "out.zip", "w") as archive:
        with pytest.raises(RuntimeError, match="source changed"):
            _copy_member(archive, source, "data/changing.bin")


def test_backup_rejects_output_inside_data_directory(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    with pytest.raises(ValueError, match="outside the data directory"):
        create_backup(data, data / "backup.zip", project, include_env=False)


def test_verify_rejects_tampered_member(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)

    members = _zip_members(archive)
    assert len(b"video-bytes-clip.mp4") == len(b"video-bytes-EVIL.mp4")
    members["data/VideosDirPath/clip.mp4"] = b"video-bytes-EVIL.mp4"
    _write_zip(archive, members)
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_backup(archive)


def test_verify_rejects_missing_manifest(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    members = _zip_members(archive)
    del members["backup_manifest.json"]
    _write_zip(archive, members)
    with pytest.raises(ValueError, match="manifest"):
        verify_backup(archive)


def test_verify_rejects_duplicate_archive_members(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    members = _zip_members(archive)
    duplicate = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(duplicate, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
        for name, payload in members.items():
            zipped.writestr(name, payload)
        zipped.writestr("data/tiktok.db", b"duplicate")
    with pytest.raises(ValueError, match="duplicate member names"):
        verify_backup(duplicate)


def test_verify_rejects_invalid_archive_path(tmp_path):
    payload = b"x"
    manifest = {
        "format": "autotok-full-backup",
        "format_version": 3,
        "created_at": "2026-01-01T00:00:00+00:00",
        "files": [_manifest_entry("data/../evil", payload)],
    }
    archive = tmp_path / "bad-path.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("data/../evil", payload)
        zipped.writestr("backup_manifest.json", json.dumps(manifest))
    with pytest.raises(ValueError):
        verify_backup(archive)


def test_verify_rejects_truncated_zip(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    truncated = tmp_path / "truncated.zip"
    payload = archive.read_bytes()
    truncated.write_bytes(payload[: len(payload) // 2])
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        verify_backup(truncated)


def test_verify_rejects_size_and_hash_mismatches(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    members = _zip_members(archive)
    manifest = json.loads(members["backup_manifest.json"])
    target = next(item for item in manifest["files"] if item["path"] == "data/VideosDirPath/clip.mp4")

    bad_size = json.loads(json.dumps(manifest))
    next(item for item in bad_size["files"] if item["path"] == "data/VideosDirPath/clip.mp4")["size"] += 1
    members["backup_manifest.json"] = json.dumps(bad_size).encode()
    _write_zip(tmp_path / "size.zip", members)
    with pytest.raises(ValueError, match="size mismatch"):
        verify_backup(tmp_path / "size.zip")

    bad_hash = json.loads(json.dumps(manifest))
    next(item for item in bad_hash["files"] if item["path"] == "data/VideosDirPath/clip.mp4")["sha256"] = "0" * 64
    members["backup_manifest.json"] = json.dumps(bad_hash).encode()
    _write_zip(tmp_path / "hash.zip", members)
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_backup(tmp_path / "hash.zip")


def test_verify_rejects_unmanifested_entry(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    members = _zip_members(archive)
    members["data/VideosDirPath/extra.txt"] = b"extra"
    _write_zip(archive, members)
    with pytest.raises(ValueError, match="unmanifested archive entries"):
        verify_backup(archive)


def test_env_is_preserved_by_default_and_restored_explicitly(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project, data_env=True, env=True)
    archive = tmp_path / "env.zip"
    create_backup(data, archive, project, include_env=True)

    (project / ".env").write_text("PROJECT_SECRET=current\n")
    (data / "autotok" / ".env").write_text("AUTOTOK_DATA_ENV=current\n")
    report = restore_backup_detailed(archive, data, project, tmp_path / "safety", restore_env=False)
    assert (project / ".env").read_text() == "PROJECT_SECRET=current\n"
    assert (data / ".autotok" / ".env").exists() is False
    assert (data / "autotok" / ".env").read_text() == "AUTOTOK_DATA_ENV=current\n"
    assert "data/autotok/.env" in report["preserved_env_files"]

    report = restore_backup_detailed(archive, data, project, tmp_path / "safety2", restore_env=True)
    assert (project / ".env").read_text() == "PROJECT_SECRET=original\n"
    assert (data / "autotok" / ".env").read_text() == "AUTOTOK_DATA_ENV=synthetic\n"
    assert "project/.env" in report["restored_env_files"]
    assert "data/autotok/.env" in report["restored_env_files"]


def test_callback_secret_is_preserved_when_old_archive_lacks_it(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    current_secret = "current-callback-secret"
    (data / "autotok" / ".callback_secret").write_text(current_secret)

    db_payload = (data / "tiktok.db").read_bytes()
    account_payload = (data / "autotok" / "accounts" / "creator.json").read_bytes()
    profile_payload = (data / "autotok" / "browser_profiles" / "creator" / "Default" / "Cookies").read_bytes()
    video_payload = (data / "VideosDirPath" / "clip.mp4").read_bytes()
    project_payload = (project / "app.py").read_bytes()
    members = {
        "data/tiktok.db": db_payload,
        "data/autotok/accounts/creator.json": account_payload,
        "data/autotok/browser_profiles/creator/Default/Cookies": profile_payload,
        "data/VideosDirPath/clip.mp4": video_payload,
        "project/app.py": project_payload,
    }
    manifest = {
        "format": "autotok-full-backup",
        "format_version": 1,
        "created_at": "2026-01-01T00:00:00+00:00",
        "includes_environment_file": False,
        "files": [_manifest_entry(name, payload) for name, payload in members.items()],
    }
    members["backup_manifest.json"] = json.dumps(manifest).encode()
    archive = tmp_path / "v1-no-secret.zip"
    _write_zip(archive, members)

    report = restore_backup_detailed(archive, data, project, tmp_path / "safety", restore_env=False)
    assert report["callback_secret"] == "preserved-current"
    assert (data / "autotok" / ".callback_secret").read_text() == current_secret


def test_v3_backup_can_be_downgraded_to_v2_manifest_for_compatibility(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "v3.zip"
    create_backup(data, archive, project, include_env=False)
    members = _zip_members(archive)
    manifest = json.loads(members["backup_manifest.json"])
    manifest["format_version"] = 2
    members["backup_manifest.json"] = json.dumps(manifest).encode()
    v2 = tmp_path / "v2.zip"
    _write_zip(v2, members)
    assert verify_backup(v2)["format_version"] == 2
    report = restore_backup_detailed(v2, data, project, tmp_path / "safety", restore_env=False)
    assert report["callback_secret"] == "restored"
    assert (data / "autotok" / "accounts" / "creator.json").is_file()


def test_restore_rejects_tampered_archive_without_touching_live_data(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    members = _zip_members(archive)
    members["data/autotok/accounts/creator.json"] = b"tampered"
    _write_zip(archive, members)
    before = (data / "autotok" / "accounts" / "creator.json").read_text()
    with pytest.raises(ValueError):
        restore_backup(archive, data, project, tmp_path / "safety", restore_env=False)
    assert (data / "autotok" / "accounts" / "creator.json").read_text() == before


def test_failed_staged_validation_leaves_live_installation_untouched(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    (data / "autotok" / "accounts" / "creator.json").write_text("live-account")
    (project / "app.py").write_text("live source")
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    (data / "autotok" / "accounts" / "creator.json").write_text("live-account")

    def fail_validation(*args, **kwargs):
        raise RuntimeError("simulated staged validation failure")

    monkeypatch.setattr(autotok_backup, "_validate_staged_data", fail_validation)
    with pytest.raises(RuntimeError, match="simulated staged validation failure"):
        restore_backup(archive, data, project, tmp_path / "safety", restore_env=False)
    assert (data / "autotok" / "accounts" / "creator.json").read_text() == "live-account"
    assert (project / "app.py").read_text() == "live source"


def test_failed_data_swap_rolls_back_original_data_and_project(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    (data / "autotok" / "accounts" / "creator.json").write_text("live-account")
    (project / "app.py").write_text("live source")
    real_replace = os.replace

    def fail_staged_swap(src, dst):
        if Path(dst) == data and Path(src).parent.name.startswith(".autotok-restore-"):
            raise OSError("simulated staged data swap failure")
        return real_replace(src, dst)

    monkeypatch.setattr(autotok_backup.os, "replace", fail_staged_swap)
    with pytest.raises(OSError, match="simulated staged data swap failure"):
        restore_backup(archive, data, project, tmp_path / "safety", restore_env=False)
    assert (data / "autotok" / "accounts" / "creator.json").read_text() == "live-account"
    assert (project / "app.py").read_text() == "live source"
    assert (data / "autotok" / "browser_profiles" / "creator" / "Default" / "Cookies").is_file()


def test_failed_project_replacement_rolls_back_data_and_project(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    (data / "autotok" / "accounts" / "creator.json").write_text("live-account")
    (project / "app.py").write_text("live source")
    real_replace = os.replace
    failed = {"done": False}

    def fail_once(src, dst):
        if Path(dst) == project / "app.py" and not failed["done"]:
            failed["done"] = True
            raise OSError("simulated project write failure")
        return real_replace(src, dst)

    monkeypatch.setattr(autotok_backup.os, "replace", fail_once)
    with pytest.raises(OSError, match="simulated project write failure"):
        restore_backup(archive, data, project, tmp_path / "safety", restore_env=False)
    assert (data / "autotok" / "accounts" / "creator.json").read_text() == "live-account"
    assert (project / "app.py").read_text() == "live source"
    assert (data / "VideosDirPath" / "clip.mp4").is_file()


def test_failed_post_restore_validation_rolls_back_everything(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)
    (data / "autotok" / "accounts" / "creator.json").write_text("live-account")
    (project / "app.py").write_text("live source")

    def fail_project_validation(*args, **kwargs):
        raise RuntimeError("simulated post-restore validation failure")

    monkeypatch.setattr(autotok_backup, "_validate_project_files", fail_project_validation)
    with pytest.raises(RuntimeError, match="simulated post-restore validation failure"):
        restore_backup(archive, data, project, tmp_path / "safety", restore_env=False)
    assert (data / "autotok" / "accounts" / "creator.json").read_text() == "live-account"
    assert (project / "app.py").read_text() == "live source"
    assert (data / "VideosDirPath" / "clip.mp4").read_bytes() == b"video-bytes-clip.mp4"


def test_assess_backup_does_not_expose_secret_values(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=True)
    report = assess_backup(archive)
    assert report["archive_integrity"] == "valid"
    assert report["manifest_valid"] is True
    assert report["recovery_readiness"]["ready"] is True
    assert report["recovery_possible_on_another_machine"] is True
    rendered = json.dumps(report, sort_keys=True)
    for secret in ("synthetic-sessionid-creator", "synthetic-callback-secret", "synthetic-proxy-secret", "PROJECT_SECRET=original"):
        assert secret not in rendered


def test_cli_create_verify_and_inspect_synthetic_backup(tmp_path, capsys):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "cli-backup.zip"
    assert main([
        "create",
        "--data-dir", str(data),
        "--project-dir", str(project),
        "--output", str(archive),
        "--exclude-env",
        "--allow-active-processes",
    ]) == 0
    assert archive.is_file()
    assert main(["verify", str(archive)]) == 0
    assert main(["inspect", "--json", str(archive)]) == 0
    output = capsys.readouterr().out
    assert "recovery_readiness" in output
    assert "synthetic-sessionid-creator" not in output


def test_full_synthetic_installation_backup_restore_and_verify(tmp_path):
    install = tmp_path / "install"
    install.mkdir()
    data = make_runtime(install, accounts=("alpha", "beta"), profiles=("alpha", "beta"), videos=("one.mp4", "two.mp4"))
    (install / ".env").write_text("PROJECT_SECRET=install-original\n")
    backup_dir = install / "backups"
    archive = backup_dir / "synthetic.zip"

    create_backup(data, archive, install, include_env=True)
    report = assess_backup(archive)
    assert report["recovery_readiness"]["ready"] is True
    assert report["inventory"]["account_files"] == 2
    assert report["inventory"]["browser_profile_count"] == 2
    assert report["inventory"]["video_files"] == 2
    assert report["inventory"]["vpn_config_files"] >= 1

    # Damage the synthetic installation without touching any real AutoTok data.
    (data / "tiktok.db").unlink()
    (data / "autotok" / "accounts" / "alpha.json").write_text("damaged")
    (data / "VideosDirPath" / "one.mp4").unlink()
    profile_file = data / "autotok" / "browser_profiles" / "beta" / "Default" / "Cookies"
    profile_file.unlink()
    (install / "app.py").write_text("damaged source")
    (install / ".env").write_text("PROJECT_SECRET=install-current\n")

    restore_report = restore_backup_detailed(archive, data, install, backup_dir, restore_env=False)
    assert restore_report["safety_backup"] is not None
    assert restore_report["previous_data"] is not None

    assert (data / "autotok" / "accounts" / "alpha.json").is_file()
    assert json.loads((data / "autotok" / "accounts" / "alpha.json").read_text())["name"] == "alpha"
    assert (data / "autotok" / ".callback_secret").read_text() == "synthetic-callback-secret"
    assert profile_file.read_bytes() == b"synthetic-chromium-cookies"
    assert (data / "VideosDirPath" / "one.mp4").read_bytes() == b"video-bytes-one.mp4"
    assert (data / "autotok" / "vpn_configs" / "primary.conf").read_text() == "synthetic-vpn-config"
    conn = sqlite3.connect(data / "tiktok.db")
    assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM scheduled_uploads").fetchone()[0] == 1
    conn.close()
    assert (install / "app.py").read_text() == "VERSION = 'original'\n"
    assert (install / ".env").read_text() == "PROJECT_SECRET=install-current\n"

    # The previous damaged runtime tree was preserved, not deleted.
    preserved = Path(restore_report["previous_data"])
    assert preserved.is_dir()
    assert (preserved / "autotok" / "accounts" / "alpha.json").read_text() == "damaged"


def test_create_backup_refuses_to_overwrite_existing_archive(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "exists.zip"
    create_backup(data, archive, project, include_env=False)
    before = archive.read_bytes()
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        create_backup(data, archive, project, include_env=False)
    assert archive.read_bytes() == before
    create_backup(data, archive, project, include_env=False, allow_overwrite=True)
    assert archive.is_file()


def test_create_backup_checks_free_space_before_writing(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "no-space.zip"
    monkeypatch.setattr(autotok_backup.shutil, "disk_usage", lambda _path: SimpleNamespace(free=1))
    with pytest.raises(OSError, match="insufficient free space"):
        create_backup(data, archive, project, include_env=False)
    assert not archive.exists()


def test_cli_output_path_modes_and_invalid_archive(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    monkeypatch.chdir(project)

    assert main([
        "create", "--data-dir", str(data), "--project-dir", str(project),
        "--exclude-env", "--allow-active-processes",
    ]) == 0
    default_backups = list((project / "backups").glob("AutoTok-backup-*.zip"))
    assert len(default_backups) == 1

    assert main([
        "create", "--data-dir", str(data), "--project-dir", str(project),
        "--output", "backups/rel backup.zip", "--exclude-env", "--allow-active-processes",
    ]) == 0
    assert (project / "backups" / "rel backup.zip").is_file()

    absolute = tmp_path / "abs backup.zip"
    assert main([
        "create", "--data-dir", str(data), "--project-dir", str(project),
        "--output", str(absolute), "--exclude-env", "--allow-active-processes",
    ]) == 0
    assert absolute.is_file()
    assert main(["verify", str(absolute)]) == 0

    assert main([
        "create", "--data-dir", str(data), "--project-dir", str(project),
        "--output", str(absolute), "--exclude-env", "--allow-active-processes",
    ]) == 1
    assert absolute.is_file()

    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    assert main(["verify", str(bad)]) == 1
    capsys.readouterr()


def test_restore_recovers_interrupted_old_data_and_cleans_stage(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data = make_runtime(project)
    archive = tmp_path / "backup.zip"
    create_backup(data, archive, project, include_env=False)

    old = data.with_name(".data.old-20260101-000000-000000")
    os.replace(data, old)
    stage = data.parent / ".autotok-restore-12345"
    stage.mkdir()

    report = restore_backup_detailed(archive, data, project, tmp_path / "safety", restore_env=False)
    assert any("recovered interrupted restore" in warning for warning in report["warnings"])
    assert (data / "tiktok.db").is_file()
    assert (data / "autotok" / "accounts" / "creator.json").is_file()
    assert not old.exists()
    assert not stage.exists()
