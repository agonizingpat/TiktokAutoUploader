"""Safe ZIP -> independent TikTok login session discovery for AutoTok.

Rules this module enforces (see tests/test_zip_importer.py):

* The archive is never extracted to disk and nothing inside it is executed.
  Entries are read into memory with hard size limits.
* JSON is parsed with ``json.loads`` on the complete document. No line
  splitting, no regex cookie extraction.
* One *cookie collection* (a cookie array, a ``{"cookies": [...]}`` wrapper,
  one account object, one session map) is the unit of ownership. A collection
  is one independent TikTok login only when every TikTok session token in it
  (``sessionid``, ``sessionid_ss``, ``sid_tt``, the sid inside ``sid_guard``)
  agrees on a single value and ``uid_tt`` is not contradictory.
* A collection holding several distinct sessionids (several sessionid cookies,
  or ``multi_sids`` entries for several user ids) is split: every sessionid
  becomes its own candidate with only its own session tokens plus the shared
  non-auth cookies. A single sessionid whose other tokens disagree is still
  AMBIGUOUS and rejected.
* TikTok and Instagram logins in one collection are split by platform.
* The same session found twice (same sessionid) is counted once.
* Cookie values never leave this module except inside ``SessionCandidate``
  objects used server-side to write the account file. ``public_report`` is the
  only thing sent to the frontend and contains no values.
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
from urllib.parse import unquote

MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 100 * 1024 * 1024
MAX_FILES = 500
MAX_JSON_BYTES = 10 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
MAX_COOKIES_PER_COLLECTION = 5000
MAX_IMPORTED_COOKIES_PER_SESSION = 500
MAX_JSON_DEPTH = 12

SESSION_TOKEN_COOKIES = ("sessionid", "sessionid_ss", "sid_tt")
AUTH_COOKIE_NAMES = {
    "sessionid", "sessionid_ss", "sid_tt", "sid_guard", "uid_tt", "uid_tt_ss",
    "multi_sids", "sid_ucp_v1", "ssid_ucp_v1", "cmpl_token", "passport_auth_status",
    "passport_auth_status_ss", "tt-target-idc", "store-idc", "tt_csrf_token",
}
_TIKTOK_DOMAIN_RE = re.compile(r"(?:^|\.)(?:tiktok|tiktokv|tiktokcdn|tiktokw)\.(?:com|us|eu)$", re.I)
_DOMAIN_RE = re.compile(r"^[a-z0-9.-]{1,253}$")
SAMESITE_MAP = {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None"}


class ImportArchiveError(ValueError):
    """The archive as a whole is rejected; nothing is imported."""


@dataclass
class SessionCandidate:
    source_file: str
    source_index: int
    cookies: list[dict[str, Any]]            # TikTok cookies of THIS login only (server-side)
    session_fingerprint: str                 # sha256(sessionid); never the value itself
    expected_uid: str | None = None          # TikTok user id this sessionid belongs to, if provable
    user_agent: str | None = None
    proxy: str | None = None
    account_hint: str | None = None
    tiktok_cookie_count: int = 0
    auth_cookie_names: list[str] = field(default_factory=list)
    non_tiktok_cookie_count: int = 0
    multi_sids_user_count: int = 0
    warnings: list[str] = field(default_factory=list)
    platform: str = "tiktok"                 # "tiktok" or "instagram" (detected from cookie domains)
    sub_index: int = 0                       # n-th independent login inside one cookie collection


@dataclass
class RejectedCollection:
    source_file: str
    source_index: int
    reason: str            # "ambiguous" | "expired" | "incomplete" | "duplicate"
    detail: str
    tiktok_cookie_count: int = 0


@dataclass
class ScanReport:
    json_files_found: int = 0
    json_files_parsed: int = 0
    cookie_collections_found: int = 0
    cookie_records_found: int = 0
    tiktok_cookie_records: int = 0
    non_tiktok_cookie_records: int = 0
    invalid_cookie_records: int = 0
    duplicate_cookie_records: int = 0
    expired_cookie_records: int = 0
    domains: set[str] = field(default_factory=set)
    sessionid_cookie_records: int = 0
    sessionid_ss_cookie_records: int = 0
    multi_sids_user_ids: int = 0
    duplicate_sessions: int = 0
    candidates: list[SessionCandidate] = field(default_factory=list)
    rejected: list[RejectedCollection] = field(default_factory=list)
    files_ignored: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------- cookies

def is_tiktok_domain(domain: str) -> bool:
    d = str(domain or "").strip().lstrip(".").lower()
    return bool(_TIKTOK_DOMAIN_RE.search(d))


def is_instagram_domain(domain: str) -> bool:
    d = str(domain or "").strip().lstrip(".").lower()
    return d == "instagram.com" or d.endswith(".instagram.com")


def _unix_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0:  # NaN, session markers (-1/0)
        return None
    if number > 100_000_000_000:  # milliseconds
        number /= 1000.0
    return number


def normalize_cookie(raw: Any) -> dict[str, Any] | None:
    """Return a Playwright-compatible cookie that keeps host-only semantics.

    ``hostOnly`` and ``session`` are stored explicitly so the browser seeder
    can reproduce the exact cookie. A domain cookie is ``.example.com``; a
    host-only cookie is ``example.com`` (Playwright treats a domain without a
    leading dot as host-only).
    """
    if not isinstance(raw, dict):
        return None
    name, value = raw.get("name"), raw.get("value")
    if not isinstance(name, str) or not name or len(name) > 256 or not isinstance(value, str) or len(value) > 8192:
        return None
    if any(ch in name for ch in "=;, \t\r\n") or any(ch in value for ch in ";\r\n"):
        return None
    domain_raw = raw.get("domain") if raw.get("domain") is not None else raw.get("host")
    if not isinstance(domain_raw, str) or not domain_raw.strip():
        return None  # never guess which website a cookie belongs to
    domain_raw = domain_raw.strip().lower()
    bare = domain_raw.lstrip(".")
    if not bare or not _DOMAIN_RE.fullmatch(bare) or ".." in bare:
        return None
    host_only = raw.get("hostOnly")
    if not isinstance(host_only, bool):
        host_only = not domain_raw.startswith(".")
    path = raw.get("path") if isinstance(raw.get("path"), str) and raw.get("path") else "/"
    if not path.startswith("/"):
        return None
    cookie: dict[str, Any] = {
        "name": name,
        "value": value,
        "domain": bare if host_only else "." + bare,
        "path": path,
        "hostOnly": host_only,
    }
    is_session = raw.get("session") is True
    expires = None
    if not is_session:
        expires = _unix_seconds(raw.get("expires") if raw.get("expires") is not None else raw.get("expirationDate"))
    if expires is None:
        cookie["session"] = True
    else:
        cookie["session"] = False
        cookie["expires"] = int(expires)
    cookie["secure"] = bool(raw.get("secure", False))
    cookie["httpOnly"] = bool(raw.get("httpOnly", False))
    same_site = raw.get("sameSite")
    if isinstance(same_site, str):
        mapped = SAMESITE_MAP.get(same_site.strip().lower())
        # Chromium rejects SameSite=None without Secure; leave it unspecified.
        if mapped and not (mapped == "None" and not cookie["secure"]):
            cookie["sameSite"] = mapped
    return cookie


def cookie_identity(cookie: dict[str, Any]) -> tuple[str, str, str, bool]:
    """Browser identity of a cookie: name + host-or-domain + path."""
    return (cookie["name"], cookie["domain"].lstrip("."), cookie["path"], bool(cookie.get("hostOnly")))


def _expired(cookie: dict[str, Any], now: float) -> bool:
    return not cookie.get("session") and isinstance(cookie.get("expires"), int) and cookie["expires"] <= now


def _sid_from_guard(value: str) -> str:
    return unquote(value).split("|", 1)[0].strip()


def parse_multi_sids(value: str) -> list[tuple[str, str]]:
    """``uid:sid|uid:sid`` (URL-encoded or not) -> [(uid, sid)]."""
    pairs = []
    for part in unquote(value or "").split("|"):
        if ":" in part:
            uid, sid = part.split(":", 1)
            if uid.strip().isdigit() and sid.strip():
                pairs.append((uid.strip(), sid.strip()))
    return pairs


def fingerprint(session_value: str) -> str:
    return hashlib.sha256(session_value.encode("utf-8")).hexdigest()


# ------------------------------------------------------------- JSON structure

def _looks_like_cookie_list(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    hits = sum(1 for i in value if isinstance(i, dict) and isinstance(i.get("name"), str) and "value" in i)
    return hits > 0 and hits * 2 >= len(value)


_META_KEYS = {
    "user_agent", "userAgent", "user-agent", "proxy", "proxy_url", "name", "username",
    "account", "account_name", "email", "password", "id", "label", "profile", "notes",
}


def _looks_like_session_map(node: Any) -> bool:
    return (isinstance(node, dict) and isinstance(node.get("sessionid"), str) and bool(node["sessionid"])
            and not any(isinstance(v, (list, dict)) for v in node.values()))


def _session_map_cookies(node: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for key, value in node.items():
        if (isinstance(key, str) and key not in _META_KEYS and isinstance(value, str) and value
                and re.fullmatch(r"[A-Za-z0-9_.\-]{1,100}", key)):
            out.append({"name": key, "value": value, "domain": ".tiktok.com", "path": "/", "hostOnly": False})
    return out


def cookie_collections(data: Any) -> Iterable[tuple[int, list[Any], dict[str, Any]]]:
    """Yield (index, raw cookie list, owning object) for each separate collection.

    Every list of cookie-shaped objects is one collection. Collections are never
    merged with each other and a collection is never split.
    """
    counter = [0]

    def rec(node: Any, owner: dict[str, Any], depth: int):
        if depth > MAX_JSON_DEPTH:
            return
        if _looks_like_cookie_list(node):
            idx = counter[0]; counter[0] += 1
            yield idx, node, owner
            return
        if isinstance(node, dict):
            if depth == 0 and isinstance(node.get("name"), str) and "value" in node and ("domain" in node or "host" in node):
                idx = counter[0]; counter[0] += 1
                yield idx, [node], {}
                return
            if _looks_like_session_map(node):
                idx = counter[0]; counter[0] += 1
                yield idx, _session_map_cookies(node), node
                return
            for value in node.values():
                yield from rec(value, node, depth + 1)
        elif isinstance(node, list):
            for item in node:
                yield from rec(item, owner, depth + 1)

    yield from rec(data, {}, 0)


def _meta(owner: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        v = owner.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()[:200]
    return None


# --------------------------------------------------------------- the analysis

_SHARED_AUTH_COOKIES = {"multi_sids", "tt-target-idc", "store-idc", "tt_csrf_token"}


def analyze_collection(name: str, index: int, raw_cookies: list[Any], owner: dict[str, Any],
                       report: ScanReport, seen: dict[str, str], now: float | None = None) -> None:
    now = time.time() if now is None else now
    label = f"{name} (collection {index + 1})"
    report.cookie_collections_found += 1
    if len(raw_cookies) > MAX_COOKIES_PER_COLLECTION:
        report.errors.append(f"{label}: more than {MAX_COOKIES_PER_COLLECTION} cookies; skipped")
        return
    unique: dict[tuple, dict[str, Any]] = {}
    conflicting_ids: set[tuple] = set()
    alt_tokens: list[dict[str, Any]] = []  # extra session tokens sharing name/domain/path with another
    for raw in raw_cookies:
        c = normalize_cookie(raw)
        if c is None:
            report.invalid_cookie_records += 1
            continue
        report.cookie_records_found += 1
        report.domains.add(c["domain"].lstrip("."))
        key = cookie_identity(c)
        if key in unique:
            report.duplicate_cookie_records += 1
            if unique[key]["value"] != c["value"]:
                conflicting_ids.add(key)
                if c["name"] in SESSION_TOKEN_COOKIES or c["name"] == "sid_guard":
                    alt_tokens.append(c)
            continue
        unique[key] = c
    cookies = list(unique.values())

    def has_sid(js: list[dict[str, Any]]) -> bool:
        return any(c["name"] == "sessionid" and c["value"] for c in js)

    # One collection may hold a TikTok AND an Instagram login: each is analyzed on its own.
    logins = []
    for platform, pred in (("tiktok", is_tiktok_domain), ("instagram", is_instagram_domain)):
        site = [c for c in cookies if pred(c["domain"])]
        alt = [c for c in alt_tokens if pred(c["domain"])]
        if platform == "tiktok" or has_sid(site + alt):
            logins.append((platform, pred, site, alt))
    insta_login = len(logins) > 1
    if insta_login and not has_sid(logins[0][2] + logins[0][3]):
        logins = logins[1:]  # only an Instagram login here; TikTok cookies are just "other websites"
    used = sum(len(site) for _, _, site, _ in logins)
    report.tiktok_cookie_records += used
    report.non_tiktok_cookie_records += len(cookies) - used
    for platform, pred, site, alt in logins:
        report.sessionid_cookie_records += sum(1 for c in site + alt if c["name"] == "sessionid")
        report.sessionid_ss_cookie_records += sum(1 for c in site + alt if c["name"] == "sessionid_ss")
        if site:
            conflicts = {k for k in conflicting_ids if pred(k[1])}
            _analyze_login(name, index, label, platform, site, alt, len(cookies) - len(site),
                           conflicts, owner, report, seen, now)


def _analyze_login(name: str, index: int, label: str, platform: str, site: list[dict[str, Any]],
                   alt: list[dict[str, Any]], other_count: int, conflicting_ids: set[tuple],
                   owner: dict[str, Any], report: ScanReport, seen: dict[str, str], now: float) -> None:
    pool = site + alt
    tk_count = len(site)

    def values(n: str) -> set[str]:
        return {c["value"] for c in pool if c["name"] == n and c["value"]}

    multi = [p for v in values("multi_sids") for p in parse_multi_sids(v)] if platform == "tiktok" else []
    multi_uids = {uid for uid, _ in multi}
    report.multi_sids_user_ids += len(multi_uids)
    # Every distinct sessionid (a cookie or a multi_sids entry) is one independent login.
    sids = list(dict.fromkeys([c["value"] for c in pool if c["name"] == "sessionid" and c["value"]]
                              + [s for _, s in multi]))

    def reject(reason: str, detail: str) -> None:
        report.rejected.append(RejectedCollection(name, index, reason, detail, tk_count))

    if len(sids) > 1:
        template = next((c for c in pool if c["name"] == "sessionid"), None) or \
            {"name": "sessionid", "value": "", "domain": ".tiktok.com", "path": "/", "hostOnly": False}
        shared = [c for c in site if c["name"] not in AUTH_COOKIE_NAMES or c["name"] in _SHARED_AUTH_COOKIES]
        for k, sid in enumerate(sids):
            own = [c for c in pool if (c["name"] in SESSION_TOKEN_COOKIES and c["value"] == sid)
                   or (c["name"] == "sid_guard" and _sid_from_guard(c["value"]) == sid)]
            warnings = [f"account {k + 1} of {len(sids)} independent logins found in this cookie collection"]
            if not any(c["name"] == "sessionid" for c in own):
                own += [dict(template, name=n, value=sid) for n in SESSION_TOKEN_COOKIES
                        if not any(c["name"] == n for c in own)]
                warnings.append("rebuilt from this account's multi_sids entry; login verification will confirm it")
            uid = None if platform == "instagram" else next((u for u, s in multi if s == sid), None)
            _add_candidate(name, index, f"{label} account {k + 1}", platform, shared + own, sid, uid,
                           other_count, len(multi_uids), owner, report, seen, now, warnings, sub_index=k)
        return

    session_tokens: set[str] = set()
    for n in SESSION_TOKEN_COOKIES:
        session_tokens |= values(n)
    session_tokens |= {_sid_from_guard(v) for v in values("sid_guard") if _sid_from_guard(v)}
    if len(session_tokens) > 1 or len(values("uid_tt")) > 1 or any(k[0] in AUTH_COOKIE_NAMES for k in conflicting_ids):
        reject("ambiguous", f"contains {max(len(session_tokens), 2)} different TikTok session tokens in one cookie collection; "
                            "AutoTok cannot tell which cookies belong to which login, so no profile is proposed")
        return
    if not sids:
        if session_tokens or multi:
            have = sorted({c["name"] for c in site if c["name"] in AUTH_COOKIE_NAMES})
            reject("incomplete", f"no sessionid cookie (found: {', '.join(have) or 'none'}); missing cookies are never invented")
        return
    warnings: list[str] = []
    if len(multi_uids) > 1:
        warnings.append(f"multi_sids lists {len(multi_uids)} TikTok user ids, but this collection holds only one "
                        "usable login session; only that one is imported")
    uid = next((u for u, s in multi if s == sids[0]), None)
    if platform == "instagram":
        uid = next(iter(values("ds_user_id")), None)
    _add_candidate(name, index, label, platform, site, sids[0], uid, other_count, len(multi_uids),
                   owner, report, seen, now, warnings)


def _add_candidate(name: str, index: int, label: str, platform: str, login_cookies: list[dict[str, Any]],
                   sid: str, expected_uid: str | None, other_count: int, multi_count: int,
                   owner: dict[str, Any], report: ScanReport, seen: dict[str, str], now: float,
                   warnings: list[str], sub_index: int = 0) -> None:
    sid_cookie = next(c for c in login_cookies if c["name"] == "sessionid" and c["value"] == sid)
    if _expired(sid_cookie, now):
        report.rejected.append(RejectedCollection(
            name, index, "expired", "sessionid expired before this import; the account needs a fresh login", len(login_cookies)))
        return
    fp = fingerprint(sid)
    if fp in seen:
        report.duplicate_sessions += 1
        report.rejected.append(RejectedCollection(name, index, "duplicate", f"same login as {seen[fp]}; counted once",
                                                  len(login_cookies)))
        return
    seen[fp] = label
    usable = [c for c in login_cookies if not _expired(c, now)]
    report.expired_cookie_records += len(login_cookies) - len(usable)
    if len(usable) > MAX_IMPORTED_COOKIES_PER_SESSION:
        usable = [c for c in usable if c["name"] in AUTH_COOKIE_NAMES] + \
                 [c for c in usable if c["name"] not in AUTH_COOKIE_NAMES][: MAX_IMPORTED_COOKIES_PER_SESSION]
        usable = usable[:MAX_IMPORTED_COOKIES_PER_SESSION]
        warnings.append(f"only the first {MAX_IMPORTED_COOKIES_PER_SESSION} TikTok cookies are imported")
    if not expected_uid:
        warnings.append("the TikTok user id for this session could not be determined from the cookies; "
                        "login can be confirmed but identity cannot be compared")
    if other_count:
        warnings.append(f"{other_count} cookies for other websites are not imported")
    report.candidates.append(SessionCandidate(
        source_file=name, source_index=index, cookies=usable, session_fingerprint=fingerprint(sid),
        expected_uid=expected_uid,
        user_agent=_meta(owner, "user_agent", "userAgent", "user-agent"),
        proxy=_meta(owner, "proxy", "proxy_url"),
        account_hint=_meta(owner, "username", "account", "account_name", "name", "label"),
        tiktok_cookie_count=len(usable),
        auth_cookie_names=sorted({c["name"] for c in usable if c["name"] in AUTH_COOKIE_NAMES}),
        non_tiktok_cookie_count=other_count,
        multi_sids_user_count=multi_count,
        warnings=warnings,
        platform=platform,
        sub_index=sub_index,
    ))


def inspect_json(name: str, raw: bytes, report: ScanReport, seen: dict[str, str], now: float | None = None) -> None:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        report.errors.append(f"{name}: not valid UTF-8 text; skipped")
        return
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        report.errors.append(f"{name}: malformed JSON at line {exc.lineno}, column {exc.colno}; skipped")
        return
    except RecursionError:
        report.errors.append(f"{name}: JSON is nested too deeply; skipped")
        return
    report.json_files_parsed += 1
    found = False
    for index, raw_cookies, owner in cookie_collections(data):
        found = True
        analyze_collection(name, index, raw_cookies, owner, report, seen, now)
    if not found:
        report.files_ignored.append(name)


# --------------------------------------------------------------------- ZIP IO

def _safe_member_name(name: str) -> bool:
    if not name or "\\" in name or "\x00" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return False
    return not any(part in ("", ".", "..") for part in PurePosixPath(name).parts)


def _read_capped(archive: zipfile.ZipFile, info: zipfile.ZipInfo, cap: int) -> bytes:
    with archive.open(info) as fh:
        data = fh.read(cap + 1)
    if len(data) > cap:
        raise ImportArchiveError(f"{info.filename}: entry is larger than its header claims; nothing was imported")
    return data


def scan_zip_bytes(blob: bytes, now: float | None = None) -> ScanReport:
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        raise ImportArchiveError("The uploaded ZIP is empty.")
    if len(blob) > MAX_ARCHIVE_BYTES:
        raise ImportArchiveError("ZIP exceeds the 25 MB upload limit.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(blob))
    except (zipfile.BadZipFile, OSError):
        raise ImportArchiveError("The uploaded file is not a valid ZIP archive.") from None
    report = ScanReport()
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_FILES:
            raise ImportArchiveError(f"ZIP contains too many entries (maximum {MAX_FILES}).")
        total = 0
        names_seen: set[str] = set()
        json_infos: list[zipfile.ZipInfo] = []
        for info in infos:
            folded = info.filename.rstrip("/").casefold()
            if folded in names_seen:
                raise ImportArchiveError(f"ZIP contains the path '{info.filename}' twice; nothing was imported.")
            names_seen.add(folded)
            if info.is_dir():
                continue
            if not _safe_member_name(info.filename):
                raise ImportArchiveError("ZIP contains an unsafe path (absolute or '..'); nothing was imported.")
            if stat.S_ISLNK((info.external_attr >> 16) & 0xFFFF):
                raise ImportArchiveError("ZIP contains a symbolic link; nothing was imported.")
            total += info.file_size
            if total > MAX_TOTAL_UNCOMPRESSED:
                raise ImportArchiveError("ZIP expands beyond the 100 MB safety limit.")
            if info.file_size and info.compress_size == 0:
                raise ImportArchiveError("ZIP contains an invalid compressed entry.")
            if info.file_size > 65536 and info.file_size / max(info.compress_size, 1) > MAX_COMPRESSION_RATIO:
                raise ImportArchiveError("ZIP compression ratio exceeds the safety limit (possible ZIP bomb).")
            lower = info.filename.lower()
            base = PurePosixPath(lower).name
            if base.startswith("._") or "__macosx/" in lower:
                continue
            if info.flag_bits & 0x1:
                report.errors.append(f"{info.filename}: entry is password-protected/encrypted; skipped")
                continue
            if lower.endswith(".json") or lower.endswith(".txt") or "." not in base:
                json_infos.append(info)
        seen: dict[str, str] = {}
        for info in json_infos:
            if info.file_size > MAX_JSON_BYTES:
                report.errors.append(f"{info.filename}: larger than the 10 MB per-file limit; skipped")
                continue
            try:
                raw = _read_capped(archive, info, MAX_JSON_BYTES)
            except ImportArchiveError:
                raise
            except (RuntimeError, zipfile.BadZipFile, OSError, NotImplementedError):
                report.errors.append(f"{info.filename}: could not be read (corrupt or unsupported compression); skipped")
                continue
            if not info.filename.lower().endswith(".json") and raw.lstrip()[:1] not in (b"{", b"["):
                continue
            report.json_files_found += 1
            inspect_json(info.filename, raw, report, seen, now)
    if report.json_files_found == 0:
        report.errors.append("No JSON files were found in the ZIP archive.")
    report.notes.append("Only website cookies are imported. Browser extensions, local storage and IndexedDB "
                        "are not in a cookie export and are not migrated.")
    return report


# ------------------------------------------------------------------ naming

def next_numeric_profile_names(existing_names: set[str], count: int) -> list[str]:
    """Lowest unused positive integers, never reusing an existing name."""
    used = {str(n).strip() for n in existing_names}
    result: list[str] = []
    candidate = 1
    while len(result) < max(0, count):
        if str(candidate) not in used:
            result.append(str(candidate))
            used.add(str(candidate))
        candidate += 1
    return result


def mask_uid(uid: str | None) -> str | None:
    return f"…{uid[-4:]}" if uid else None


def public_report(report: ScanReport) -> dict[str, Any]:
    """Frontend-safe summary. Contains no cookie values or session ids."""
    return {
        "json_files_found": report.json_files_found,
        "json_files_parsed": report.json_files_parsed,
        "cookie_collections_found": report.cookie_collections_found,
        "cookie_records_found": report.cookie_records_found,
        "domain_count": len(report.domains),
        "tiktok_cookie_records": report.tiktok_cookie_records,
        "non_tiktok_cookie_records": report.non_tiktok_cookie_records,
        "invalid_cookie_records": report.invalid_cookie_records,
        "duplicate_cookie_records": report.duplicate_cookie_records,
        "expired_cookie_records": report.expired_cookie_records,
        "sessionid_cookie_records": report.sessionid_cookie_records,
        "sessionid_ss_cookie_records": report.sessionid_ss_cookie_records,
        "multi_sids_user_ids": report.multi_sids_user_ids,
        "duplicate_sessions": report.duplicate_sessions,
        "independent_session_candidates": len(report.candidates),
        "candidates": [{
            "source_file": c.source_file,
            "source_index": c.source_index,
            "account_hint": c.account_hint,
            "platform": c.platform,
            "sub_index": c.sub_index,
            "has_sessionid": True,
            "tiktok_cookie_count": c.tiktok_cookie_count,
            "auth_cookie_names": c.auth_cookie_names,
            "non_tiktok_cookie_count": c.non_tiktok_cookie_count,
            "expected_uid_hint": mask_uid(c.expected_uid),
            "multi_sids_user_count": c.multi_sids_user_count,
            "session_expired": False,
            "status": "ready_to_import",
            "warnings": c.warnings,
        } for c in report.candidates],
        "rejected": [{
            "source_file": r.source_file, "source_index": r.source_index,
            "reason": r.reason, "detail": r.detail, "tiktok_cookie_count": r.tiktok_cookie_count,
        } for r in report.rejected],
        "files_ignored": report.files_ignored,
        "errors": report.errors,
        "notes": report.notes,
    }
