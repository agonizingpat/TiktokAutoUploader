"""Safe ZIP-to-TikTok-cookie discovery for AutoTok.

The scanner never extracts archives to disk, never returns cookie values, and
only creates a session candidate when one exported JSON cookie jar contains its
own non-empty TikTok ``sessionid``. A shared jar or ``multi_sids`` value is not
split into multiple accounts.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Iterable

MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 100 * 1024 * 1024
MAX_FILES = 500
MAX_JSON_BYTES = 10 * 1024 * 1024
MAX_COOKIES_PER_SESSION = 5000
TIKTOK_DOMAIN_RE = re.compile(r"(^|\.)tiktok(?:v|vcdn|cdn)?\.[a-z.]+$", re.I)
SAMESITE_MAP = {
    "strict": "Strict",
    "lax": "Lax",
    "none": "None",
    "no_restriction": "None",
    "unspecified": None,
}


class ImportArchiveError(ValueError):
    pass


@dataclass
class SessionCandidate:
    source_file: str
    source_index: int
    cookies: list[dict[str, Any]]
    user_agent: str | None = None
    proxy: str | None = None
    account_hint: str | None = None
    has_sessionid: bool = False
    tiktok_cookie_count: int = 0
    session_fingerprint: str = ""
    session_expired: bool = False
    warnings: list[str] = field(default_factory=list)


@dataclass
class ScanReport:
    json_files_found: int = 0
    cookie_records_found: int = 0
    tiktok_cookie_records: int = 0
    invalid_cookie_records: int = 0
    duplicate_cookie_records: int = 0
    non_tiktok_cookie_records: int = 0
    duplicate_sessions: int = 0
    candidates: list[SessionCandidate] = field(default_factory=list)
    files_ignored: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _safe_member_name(name: str) -> bool:
    if not name or "\\" in name or name.startswith("/"):
        return False
    p = PurePosixPath(name)
    return not any(part in ("", ".", "..") for part in p.parts)


_BINARY_EXPORT_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".mp3", ".wav",
    ".zip", ".7z", ".rar", ".tar", ".gz", ".pdf", ".exe", ".dll",
    ".so", ".bin", ".dat", ".woff", ".woff2", ".ttf", ".otf",
)
_TEXT_EXPORT_SUFFIXES = {".txt", ".har", ".cookies", ".cookie", ".ndjson", ".jsonl", ".text"}


def _maybe_text_export(name: str) -> bool:
    lower = name.lower()
    if lower.endswith(_BINARY_EXPORT_SUFFIXES):
        return False
    suffix = PurePosixPath(name).suffix.lower()
    return suffix in _TEXT_EXPORT_SUFFIXES or not suffix


def _is_tiktok_cookie(cookie: dict[str, Any]) -> bool:
    domain = str(cookie.get("domain") or "").strip().lstrip(".").lower()
    return domain == "tiktok.com" or domain.endswith(".tiktok.com") or bool(TIKTOK_DOMAIN_RE.fullmatch(domain))


def _unix_seconds(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    # Some exporters write milliseconds since epoch.
    if number > 10_000_000_000:
        number /= 1000.0
    return int(number)


def _normalize_cookie(raw: Any, report: ScanReport | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        if report is not None:
            report.invalid_cookie_records += 1
        return None
    name, value = raw.get("name"), raw.get("value")
    if not isinstance(name, str) or not name or not isinstance(value, str):
        if report is not None:
            report.invalid_cookie_records += 1
        return None
    expires = _unix_seconds(raw.get("expires") if raw.get("expires") is not None else raw.get("expirationDate"))
    cookie: dict[str, Any] = {
        "name": name,
        "value": value,
        "domain": str(raw.get("domain") or raw.get("host") or ".tiktok.com"),
        "path": str(raw.get("path") or "/"),
    }
    if expires is not None and expires > 0:
        cookie["expires"] = expires
    for key in ("httpOnly", "secure"):
        if key in raw:
            cookie[key] = bool(raw[key])
    same_site = raw.get("sameSite")
    if isinstance(same_site, str):
        mapped = SAMESITE_MAP.get(same_site.strip().lower())
        if mapped:
            cookie["sameSite"] = mapped
    return cookie


def _normalize_cookie_list(value: Any, report: ScanReport | None = None) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    valid: list[dict[str, Any]] = []
    for item in value:
        cookie = _normalize_cookie(item, report)
        if cookie is not None:
            valid.append(cookie)
    return valid or None


def _meta(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _looks_like_cookie_list(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    hits = 0
    for item in value:
        if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("value"), str):
            hits += 1
    return hits > 0 and hits * 2 >= len(value)


_SESSION_MAP_SKIP_KEYS = {
    "user_agent", "userAgent", "user-agent", "proxy", "proxy_url", "name",
    "username", "account", "account_name", "email", "password",
}


def _looks_like_session_map(node: Any) -> bool:
    return (
        isinstance(node, dict)
        and isinstance(node.get("sessionid"), str)
        and bool(node.get("sessionid"))
        and not any(_looks_like_cookie_list(v) for v in node.values())
    )


def _session_map_cookies(node: dict[str, Any]) -> list[dict[str, Any]]:
    cookies: list[dict[str, Any]] = []
    for key, value in node.items():
        if (not isinstance(key, str) or key in _SESSION_MAP_SKIP_KEYS
                or not isinstance(value, str) or not value
                or not re.fullmatch(r"[A-Za-z0-9_.\-]{1,100}", key)):
            continue
        cookies.append({"name": key, "value": value, "domain": ".tiktok.com", "path": "/"})
    return cookies


def _cookie_jars(data: Any) -> Iterable[tuple[int, list[dict[str, Any]], dict[str, Any]]]:
    """Yield (index, raw cookie list, metadata) for supported export shapes.

    Exporters use many wrappers: a bare cookie array, ``{"cookies": [...]}``,
    ``{"accounts": [{"cookies": [...]}]}``, nested ``data/results`` wrappers,
    or one JSON file containing several account objects. This walks the JSON
    and treats every list of cookie-shaped dicts as one independent jar.
    """
    counter = [0]

    def emit(node: Any, meta: dict[str, Any]) -> Iterable[tuple[int, list[dict[str, Any]], dict[str, Any]]]:
        idx = counter[0]
        counter[0] += 1
        yield idx, node, meta

    def rec(node: Any, meta: dict[str, Any], depth: int) -> Iterable[tuple[int, list[dict[str, Any]], dict[str, Any]]]:
        if depth > 8:
            return
        if _looks_like_cookie_list(node):
            yield from emit(node, meta)
            return
        if isinstance(node, dict):
            if (isinstance(node.get("name"), str) and isinstance(node.get("value"), str)
                    and any(k in node for k in ("domain", "path", "expires", "expirationDate", "host"))):
                yield from emit([node], meta)
                return
            if _looks_like_session_map(node):
                yield from emit(_session_map_cookies(node), node)
                return
            for value in node.values():
                yield from rec(value, node, depth + 1)
        elif isinstance(node, list):
            for item in node:
                yield from rec(item, meta, depth + 1)

    yield from rec(data, {}, 0)


def _session_cookie(cookies: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((c for c in cookies if _is_tiktok_cookie(c) and c.get("name") == "sessionid" and c.get("value")), None)


def _expired(cookie: dict[str, Any] | None) -> bool:
    if not cookie:
        return False
    expires = cookie.get("expires")
    return isinstance(expires, int) and expires > 0 and expires <= int(time.time())


def _fingerprint(session_value: str) -> str:
    return hashlib.sha256(session_value.encode("utf-8")).hexdigest()


def _inspect_json(name: str, raw: bytes, report: ScanReport, seen_sessions: set[str]) -> None:
    if len(raw) > MAX_JSON_BYTES:
        report.errors.append(f"{name}: JSON file exceeds the 10 MB limit")
        return
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        report.errors.append(f"{name}: invalid UTF-8 JSON")
        return
    found = False
    for index, raw_cookies, meta in _cookie_jars(data):
        found = True
        if len(raw_cookies) > MAX_COOKIES_PER_SESSION:
            report.errors.append(f"{name}: cookie collection exceeds the per-session limit")
            continue
        cookies = _normalize_cookie_list(raw_cookies, report)
        if not cookies:
            continue
        if len(cookies) > MAX_COOKIES_PER_SESSION:
            report.errors.append(f"{name}: cookie collection exceeds the per-session limit")
            continue
        report.cookie_records_found += len(cookies)
        tiktok = [c for c in cookies if _is_tiktok_cookie(c)]
        report.tiktok_cookie_records += len(tiktok)
        report.non_tiktok_cookie_records += len(cookies) - len(tiktok)
        seen_keys: set[tuple[str, str, str]] = set()
        for c in cookies:
            key = (str(c.get("name", "")), str(c.get("domain", "")), str(c.get("path", "/")))
            if key in seen_keys:
                report.duplicate_cookie_records += 1
            seen_keys.add(key)
        session_cookies = [c for c in tiktok if c.get("name") == "sessionid" and c.get("value")]
        if not session_cookies:
            if tiktok:
                report.errors.append(f"{name}: TikTok cookies found, but no independently usable sessionid was found")
            continue
        datacenter_cookies = [c for c in tiktok if c.get("name") == "tt-target-idc" and c.get("value")]
        seen_values: set[str] = set()
        for session in session_cookies:
            session_value = str(session.get("value"))
            local_fingerprint = _fingerprint(session_value)
            if local_fingerprint in seen_values:
                continue
            seen_values.add(local_fingerprint)
            session_expired = _expired(session)
            warnings = ["sessionid expiry is in the past; the account will likely require login"] if session_expired else []
            fingerprint = local_fingerprint
            if fingerprint in seen_sessions:
                report.duplicate_sessions += 1
                report.errors.append(f"{name}: duplicate TikTok session already found in this ZIP")
                continue
            seen_sessions.add(fingerprint)
            report.candidates.append(SessionCandidate(
                source_file=name,
                source_index=index,
                cookies=[session] + datacenter_cookies,
                user_agent=_meta(meta, "user_agent", "userAgent", "user-agent"),
                proxy=_meta(meta, "proxy", "proxy_url"),
                account_hint=_meta(meta, "name", "username", "account", "account_name"),
                has_sessionid=True,
                tiktok_cookie_count=len(tiktok),
                session_fingerprint=fingerprint,
                session_expired=session_expired,
                warnings=warnings,
            ))
    if not found:
        report.files_ignored.append(name)


def scan_zip_bytes(blob: bytes) -> ScanReport:
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        raise ImportArchiveError("The uploaded ZIP is empty.")
    if len(blob) > MAX_ARCHIVE_BYTES:
        raise ImportArchiveError("ZIP exceeds the 25 MB upload limit.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(blob))
    except (zipfile.BadZipFile, OSError):
        raise ImportArchiveError("The uploaded file is not a valid ZIP archive.") from None
    report = ScanReport()
    infos = archive.infolist()
    if len(infos) > MAX_FILES:
        raise ImportArchiveError("ZIP contains too many files (maximum 500).")
    total = 0
    forced_infos = []
    text_infos = []
    for info in infos:
        if info.is_dir():
            continue
        if not _safe_member_name(info.filename):
            raise ImportArchiveError("ZIP contains an unsafe path; nothing was extracted.")
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ImportArchiveError("ZIP contains a symbolic link; nothing was extracted.")
        total += info.file_size
        if total > MAX_TOTAL_UNCOMPRESSED:
            raise ImportArchiveError("ZIP expands beyond the 100 MB safety limit.")
        if info.file_size and info.compress_size == 0:
            raise ImportArchiveError("ZIP contains an invalid compressed entry.")
        if info.file_size > 1024 * 1024 and info.compress_size and info.file_size / info.compress_size > 200:
            raise ImportArchiveError("ZIP compression ratio exceeds the safety limit.")
        lower_name = info.filename.lower()
        if lower_name.endswith(".json"):
            forced_infos.append(info)
        elif _maybe_text_export(info.filename):
            text_infos.append(info)

    seen_sessions: set[str] = set()
    for info in forced_infos:
        report.json_files_found += 1
        try:
            raw = archive.read(info)
        except (RuntimeError, zipfile.BadZipFile, OSError):
            report.errors.append(f"{info.filename}: could not read JSON entry (possibly encrypted or corrupt)")
            continue
        _inspect_json(info.filename, raw, report, seen_sessions)
    for info in text_infos:
        try:
            raw = archive.read(info)
        except (RuntimeError, zipfile.BadZipFile, OSError):
            continue
        if raw.lstrip()[:1] not in (b"{", b"["):
            continue
        report.json_files_found += 1
        _inspect_json(info.filename, raw, report, seen_sessions)
    if report.json_files_found == 0:
        report.errors.append("No JSON files were found in the ZIP archive.")
    return report


def next_numeric_profile_names(existing_names: set[str], count: int) -> list[str]:
    """Allocate lowest available positive integer names without overwriting."""
    used = {str(n).strip() for n in existing_names}
    result: list[str] = []
    candidate = 1
    while len(result) < max(0, count):
        value = str(candidate)
        if value not in used:
            result.append(value)
            used.add(value)
        candidate += 1
    return result


def public_report(report: ScanReport) -> dict[str, Any]:
    """Safe response: never return cookie values or raw account secrets."""
    return {
        "json_files_found": report.json_files_found,
        "cookie_records_found": report.cookie_records_found,
        "tiktok_cookie_records": report.tiktok_cookie_records,
        "non_tiktok_cookie_records": report.non_tiktok_cookie_records,
        "invalid_cookie_records": report.invalid_cookie_records,
        "duplicate_cookie_records": report.duplicate_cookie_records,
        "duplicate_sessions": report.duplicate_sessions,
        "independent_session_candidates": len(report.candidates),
        "candidates": [{
            "source_file": c.source_file,
            "source_index": c.source_index,
            "account_hint": c.account_hint,
            "has_sessionid": c.has_sessionid,
            "tiktok_cookie_count": c.tiktok_cookie_count,
            "session_expired": c.session_expired,
            "status": "expired_session_candidate_requires_login" if c.session_expired else "session_candidate_requires_login_verification",
            "warnings": c.warnings,
        } for c in report.candidates],
        "files_ignored": report.files_ignored,
        "errors": report.errors,
    }
