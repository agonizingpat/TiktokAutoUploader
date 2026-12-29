"""CRUD for TikTok accounts and persistent browser profiles. A profile can
exist with an empty cookie jar before TikTok login; browser profile storage is
kept independently from login state. The browser-login flow remains available
for users who want to create an account by logging in immediately.
"""
from __future__ import annotations

import contextlib
import io
import zipfile
import hmac
import httpx
import os
import re
import threading
import time
import uuid
from typing import Any, List

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status, Body, Header, Query
from sqlmodel import Session, select

from api.db import get_session, now_utc
from api.models import Account, FYPEvent, FYPSession, ScheduledUpload
from api.models_video_link_tasks import VideoLinkTask
from api.schemas import (
    AccountCreate, AccountRead, AccountUpdate, AccountVpnUpdate, BrowserProfileCookieSyncRequest, SessionCheckResponse,
)
from api.services import account_store, activity as activity_log, login_verifier, novnc_client, profile_names, vpn_manager_client, vpn_pool, zip_cookie_importer
from api.routers.login import profile_callback_token
from autotok import Client
from autotok.accounts import Account as SavedAccount
from autotok.errors import AutotokError, NotLoggedInError

router = APIRouter(prefix="/api/accounts", tags=["accounts"])
_vpn_assignment_lock = threading.RLock()
_CLOSING_WAIT_SECONDS = 15.0
_CLOSING_POLL_SECONDS = 1.0


def to_read(acct: Account) -> AccountRead:
    proxy = account_store.get_proxy(acct.username)
    data = AccountRead.model_validate(acct).model_dump()
    data["proxy"] = proxy.masked() if proxy else None
    return AccountRead(**data)


def _get(session: Session, account_id: int) -> Account:
    acct = session.get(Account, account_id)
    if not acct:
        raise HTTPException(status_code=404, detail="account not found")
    return acct


def _own_live_profiles(profiles: list[dict], username: str) -> tuple[dict | None, dict | None]:
    """(starting/active profile, stopping profile) reported for this username."""
    mine = [p for p in profiles if p.get("username") == username]
    current = next((p for p in mine if p.get("status") in ("starting", "active")), None)
    closing = next((p for p in mine if p.get("status") == "stopping"), None)
    return current, closing


def _all_profile_browsers() -> dict:
    profiles = []
    novnc_available = True
    try:
        profiles.extend(novnc_client.profile_browsers().get("profiles", []))
    except Exception:
        novnc_available = False
    vpn_available = True
    try:
        profiles.extend(vpn_manager_client.profile_browsers().get("profiles", []))
    except Exception:
        vpn_available = False
    return {"profiles": profiles, "vpn_manager_available": vpn_available, "novnc_available": novnc_available}


@router.get("", response_model=List[AccountRead])
def list_accounts(session: Session = Depends(get_session)):
    return [to_read(a) for a in session.exec(select(Account).order_by(Account.username)).all()]


@router.get("/browser-profiles")
def list_browser_profiles(session: Session = Depends(get_session)):
    """List persistent browsers and clear DB session markers for closed profiles."""
    state = _all_profile_browsers()
    if not state.get("novnc_available", True) and not state.get("vpn_manager_available", True):
        raise HTTPException(status_code=502, detail="Could not read browser status")
    result = {"profiles": state.get("profiles", [])}
    active = {
        item.get("username"): item.get("session_id")
        for item in result.get("profiles", [])
        if item.get("status") in ("starting", "active", "stopping")
    }
    novnc_available = state.get("novnc_available", True)
    vpn_available = state.get("vpn_manager_available", True)
    changed = False
    for acct in session.exec(select(Account)).all():
        reported_session = active.get(acct.username)
        if not acct.browser_session_id or reported_session == acct.browser_session_id:
            continue
        if acct.vpn_config_id:
            if not vpn_available:
                continue
            # A VPN worker can be starting before its profile is visible to the
            # manager. Do not clear the signed session marker during that gap.
            if reported_session is None:
                continue
        elif not novnc_available:
            continue
        acct.browser_session_id = None
        session.add(acct)
        changed = True
    if changed:
        session.commit()
    return result


def _open_usernames() -> set[str]:
    """Usernames whose profile browser is running right now (live session can be checked)."""
    try:
        state = _all_profile_browsers()
    except Exception:
        return set()
    return {p.get("username") for p in state.get("profiles", []) if p.get("status") in ("starting", "active")}


def _has_session_or_open_browser(acct: Account, open_names: set[str]) -> bool:
    if acct.username in open_names:
        return True
    return account_store.exists(acct.username) and account_store.has_valid_session(acct.username)


def _import_group(session: Session, filename: str | None, kind: str, account_ids: list[int],
                  name: str | None = None) -> dict | None:
    """Put the accounts created by one import into a group named after the uploaded file."""
    from api.models_account_groups import AccountGroup, AccountGroupMember

    ids = [i for i in account_ids if i]
    if not ids:
        return None
    stem = (name or "").strip() or os.path.splitext(os.path.basename(filename or ""))[0]
    name = re.sub(r"[^A-Za-z0-9 ._-]+", "-", stem).strip(" .-_")[:60]
    try:
        if not name:
            existing = {g.name for g in session.exec(select(AccountGroup)).all()}
            n = 1
            while f"{kind}-{n}" in existing:
                n += 1
            name = f"{kind}-{n}"
        group = session.exec(select(AccountGroup).where(AccountGroup.name == name)).first()
        if group is None:
            group = AccountGroup(name=name, notes=f"Created by {kind.upper()} import")
            session.add(group)
            session.commit()
            session.refresh(group)
        have = {m.account_id for m in session.exec(
            select(AccountGroupMember).where(AccountGroupMember.group_id == group.id)).all()}
        for aid in ids:
            if aid not in have:
                session.add(AccountGroupMember(group_id=group.id, account_id=aid))
        group.updated_at = now_utc()
        session.add(group)
        session.commit()
        activity_log.record(source="system", level="info",
                            message=f"import: added {len(ids)} account(s) to group '{name}'")
        return {"id": group.id, "name": group.name}
    except Exception as exc:
        session.rollback()
        activity_log.record(source="system", level="error",
                            message=f"import: could not add accounts to a group ({type(exc).__name__})")
        return None


def _is_instagram_domain(domain: str) -> bool:
    d = str(domain or "").lower().lstrip(".")
    return d == "instagram.com" or d.endswith(".instagram.com")


def _detect_platform(cookies: Any) -> str:
    """instagram when the only login cookie is an instagram.com sessionid, else tiktok."""
    def has_session(pred) -> bool:
        return any(isinstance(c, dict) and c.get("name") == "sessionid" and c.get("value") and pred(str(c.get("domain", "")))
                   for c in (cookies or []))
    if has_session(_is_instagram_domain) and not has_session(lambda d: "tiktok.com" in d.lower()):
        return "instagram"
    return "tiktok"


def _skip_reason(owner: str, db_names: set[str]) -> str:
    """Why an uploaded session was not imported: always a real identity match, never a count."""
    if owner in db_names:
        return f"same login session (identical sessionid) as existing profile {owner}"
    return (f"same login session as the saved session file '{owner}', which has no profile in the list "
            "(use Scan saved sessions to restore it)")


_zip_import_lock = threading.RLock()


def _read_zip_upload(file: UploadFile) -> bytes:
    blob = file.file.read(zip_cookie_importer.MAX_ARCHIVE_BYTES + 1)
    if len(blob) > zip_cookie_importer.MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail="ZIP exceeds the 25 MB upload limit.")
    # A plain .json export (already extracted) is accepted too: wrap it in an
    # in-memory ZIP so it goes through exactly the same session detection.
    name = (file.filename or "").lower()
    if name.endswith(".json") or (blob[:2] != b"PK" and blob.lstrip()[:1] in (b"[", b"{")):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(os.path.basename(file.filename or "") or "cookies.json", blob)
        return buf.getvalue()
    return blob


def _scan_zip_upload(file: UploadFile):
    blob = _read_zip_upload(file)
    try:
        return zip_cookie_importer.scan_zip_bytes(blob)
    except zip_cookie_importer.ImportArchiveError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _existing_profile_names(session: Session) -> set[str]:
    names = {acct.username for acct in session.exec(select(Account)).all()}
    names.update(account_store.list_usernames_on_disk())
    return names


def _existing_session_owners(session: Session) -> dict[str, str]:
    """sha256(sessionid) -> profile name, from the DB and from account files."""
    owners: dict[str, str] = {}
    for acct in session.exec(select(Account)).all():
        if acct.session_fingerprint:
            owners[acct.session_fingerprint] = acct.username
    for name in account_store.list_usernames_on_disk():
        try:
            sid = account_store.load(name).session_id
        except Exception:
            continue
        if sid:
            owners.setdefault(zip_cookie_importer.fingerprint(sid), name)
    return owners


@contextlib.contextmanager
def _cross_process_import_lock():
    """Serialize ZIP imports across threads and processes (api restarts, double clicks)."""
    with _zip_import_lock:
        root = account_store.store().root
        root.mkdir(parents=True, exist_ok=True)
        with open(root / ".zip-import.lock", "a+") as fh:
            try:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            yield


def _create_profile_for_candidate(session: Session, candidate, used_names: set[str], surname: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {
        "source_file": candidate.source_file, "source_index": candidate.source_index,
        "username": None, "status": "failed", "account_id": None, "error": None,
        "cookie_count": len(candidate.cookies), "verification": login_verifier.PENDING,
    }
    try:
        saved = SavedAccount(name="probe", cookies=list(candidate.cookies),
                             user_agent=candidate.user_agent, proxy=candidate.proxy)
    except Exception:
        try:
            saved = SavedAccount(name="probe", cookies=list(candidate.cookies), user_agent=candidate.user_agent)
            result["warning"] = "the proxy in this export was invalid and was not saved"
        except Exception:
            result["error"] = "invalid account data for this session"
            return result
    if not saved.has_session:
        result["error"] = "this session has no usable sessionid"
        return result
    for _attempt in range(50):
        name = zip_cookie_importer.next_numeric_profile_names(used_names, 1)[0]
        used_names.add(name)
        saved.name = name
        try:
            path = account_store.store().save_new(saved)  # atomic: never replaces a file
        except FileExistsError:
            continue
        except Exception:
            result["error"] = "could not create the profile's session file"
            return result
        break
    else:
        result["error"] = "no free profile number found"
        return result
    result["username"] = name
    acct = Account(
        username=name, cookie_path=str(path), has_valid_session=False,
        login_status=login_verifier.PENDING, login_detail="cookies imported; not yet checked in a browser",
        expected_uid=candidate.expected_uid or "", session_fingerprint=candidate.session_fingerprint,
        import_source=(f"{candidate.source_file}#{candidate.source_index + 1}"
                       + (f".{candidate.sub_index + 1}" if getattr(candidate, "sub_index", 0) else ""))[:300],
        platform=getattr(candidate, "platform", "tiktok") or "tiktok",
        surname=(surname or "").strip()[:80],
    )
    acct.display_name = profile_names.unique_display_name(session, acct.platform, candidate.account_hint)
    vpn_pool.auto_assign(acct, session)
    try:
        session.add(acct)
        session.commit()
        session.refresh(acct)
    except Exception:
        session.rollback()
        result["error"] = "session file saved but database registration failed; use Import from disk to recover it"
        result["file_preserved"] = True
        return result
    result.update({"status": "imported", "account_id": acct.id})
    return result


@router.post("/import-zip/preview")
def preview_zip_import(file: UploadFile = File(...), session: Session = Depends(get_session)):
    """Scan an uploaded ZIP and return a secret-free import preview."""
    try:
        report = _scan_zip_upload(file)
    finally:
        file.file.close()
    owners = _existing_session_owners(session)
    db_names = {a.username for a in session.exec(select(Account)).all()}
    new = [c for c in report.candidates if c.session_fingerprint not in owners]
    proposed = zip_cookie_importer.next_numeric_profile_names(_existing_profile_names(session), len(new))
    names = iter(proposed)
    public = zip_cookie_importer.public_report(report)
    for item, cand in zip(public["candidates"], report.candidates):
        owner = owners.get(cand.session_fingerprint)
        item["already_imported_as"] = owner
        item["proposed_name"] = None if owner else next(names)
        if owner:
            item["status"] = "already_imported"
            item["skip_reason"] = _skip_reason(owner, db_names)
    return {
        "report": public,
        "proposed_names": proposed,
        "existing_account_count": len(_existing_profile_names(session)),
        "max_archive_bytes": zip_cookie_importer.MAX_ARCHIVE_BYTES,
    }


@router.post("/import-zip/commit", status_code=status.HTTP_201_CREATED)
def commit_zip_import(
    file: UploadFile = File(...),
    verify: bool = Query(default=True),
    group_name: str | None = Query(default=None, max_length=80),
    surname: str | None = Query(default=None, max_length=80),
    platform: str = Query(default="auto", pattern="^(auto|tiktok|instagram)$"),
    session: Session = Depends(get_session),
):
    """Create one isolated persistent profile per independent session in the ZIP.

    Each session is handled on its own, so one failure never touches the others.
    Sessions already imported (same sessionid) are skipped, so re-uploading the
    same ZIP retries only the ones that failed.
    """
    try:
        report = _scan_zip_upload(file)
    finally:
        file.file.close()
    if not report.candidates:
        raise HTTPException(status_code=400, detail="No independent TikTok login sessions were found in this ZIP.")
    results: list[dict[str, Any]] = []
    with _cross_process_import_lock():
        owners = _existing_session_owners(session)
        used = _existing_profile_names(session)
        db_names = {a.username for a in session.exec(select(Account)).all()}
        for candidate in report.candidates:
            if platform != "auto" and candidate.platform != platform:
                results.append({
                    "source_file": candidate.source_file, "source_index": candidate.source_index,
                    "username": None, "status": "failed", "account_id": None,
                    "error": f"this is a {candidate.platform} login, not {platform}; nothing was created",
                    "cookie_count": len(candidate.cookies), "verification": "not_run",
                })
                continue
            # Duplicates are matched only by real identity: the hash of this login's sessionid.
            owner = owners.get(candidate.session_fingerprint)
            if owner:
                results.append({
                    "source_file": candidate.source_file, "source_index": candidate.source_index,
                    "username": owner, "status": "already_imported", "account_id": None, "error": None,
                    "reason": _skip_reason(owner, db_names),
                    "cookie_count": len(candidate.cookies), "verification": "unchanged",
                })
                continue
            try:
                r = _create_profile_for_candidate(session, candidate, used, surname or "")
            except Exception:
                session.rollback()
                r = {"source_file": candidate.source_file, "source_index": candidate.source_index,
                     "username": None, "status": "failed", "account_id": None,
                     "error": "unexpected error for this session", "cookie_count": 0, "verification": "not_run"}
            if r["status"] == "imported":
                owners[candidate.session_fingerprint] = r["username"]
            results.append(r)
    created_ids = [r["account_id"] for r in results if r["status"] == "imported"]
    kind = "json" if (file.filename or "").lower().endswith(".json") else "zip"
    group = _import_group(session, file.filename, kind, created_ids, name=group_name)
    if verify and created_ids:
        login_verifier.schedule(created_ids)
    elif created_ids:
        for r in results:
            if r["status"] == "imported":
                r["verification"] = "not_run"
    return {
        "results": results,
        "imported_count": len(created_ids),
        "already_imported_count": sum(1 for r in results if r["status"] == "already_imported"),
        "failed_count": sum(1 for r in results if r["status"] == "failed"),
        "verification": "running" if verify and created_ids else "not_run",
        "group": group,
        "report": zip_cookie_importer.public_report(report),
    }


@router.post("/{account_id}/verify-login")
def verify_account_login(account_id: int, session: Session = Depends(get_session)):
    """Re-check one profile's TikTok login in its own real browser (runs in background)."""
    acct = _get(session, account_id)
    if not _has_session_or_open_browser(acct, _open_usernames()):
        acct.login_status = login_verifier.MANUAL_LOGIN_REQUIRED
        acct.login_detail = "this profile has no saved TikTok session; log in in its browser"
        acct.login_checked_at = now_utc()
        session.add(acct); session.commit()
        activity_log.record(source="login", level="warning", account=acct.username,
                            message="login check: no saved TikTok session and the browser is closed - manual login required")
        return {"queued": False, "login_status": acct.login_status}
    if not acct.session_fingerprint and account_store.exists(acct.username):
        acct.session_fingerprint = zip_cookie_importer.fingerprint(account_store.load(acct.username).session_id or "")
        session.add(acct); session.commit()
    queued = login_verifier.schedule([acct.id])
    return {"queued": bool(queued), "login_status": login_verifier.PENDING if queued else acct.login_status}


@router.post("/verify-all")
def verify_all_logins(session: Session = Depends(get_session)):
    """Re-check every profile's TikTok login, one real browser at a time (background)."""
    ids: list[int] = []
    no_session = 0
    open_names = _open_usernames()
    for acct in session.exec(select(Account)).all():
        if not _has_session_or_open_browser(acct, open_names):
            acct.login_status = login_verifier.MANUAL_LOGIN_REQUIRED
            acct.login_detail = "this profile has no saved TikTok session; log in in its browser"
            acct.login_checked_at = now_utc()
            session.add(acct)
            no_session += 1
            activity_log.record(source="login", level="warning", account=acct.username,
                                message="login check: no saved TikTok session and the browser is closed - manual login required")
            continue
        if not acct.session_fingerprint and account_store.exists(acct.username):
            acct.session_fingerprint = zip_cookie_importer.fingerprint(account_store.load(acct.username).session_id or "")
            session.add(acct)
        ids.append(acct.id)
    session.commit()
    queued = login_verifier.schedule(ids) if ids else []
    return {"total": len(ids) + no_session, "queued": len(queued),
            "already_running": len(ids) - len(queued), "no_session": no_session,
            "account_ids": ids}


@router.post("/{account_id}/vpn/new-usa", response_model=AccountRead)
def assign_new_usa_vpn(account_id: int, session: Session = Depends(get_session)):
    """Give this profile a brand-new Proton WireGuard config (USA) in place of its old one."""
    acct = _get(session, account_id)
    state = _all_profile_browsers()
    if any(p.get("username") == acct.username and p.get("status") in ("starting", "active", "stopping")
           for p in state.get("profiles", [])):
        raise HTTPException(status_code=409, detail="Close this browser profile before giving it a new VPN IP.")
    problem = vpn_pool.provision_problem()
    activity_log.record(source="system", level="info", account=acct.username, message="New USA IP requested")
    new_id = vpn_pool.provision_config(acct.username)
    if not new_id:
        raise HTTPException(status_code=503, detail="Could not create a new USA Proton config: "
                            + (problem or "protonvpn-wg-confgen failed (check Proton credentials / device limit)"))
    with _vpn_assignment_lock:
        old = acct.vpn_config_id
        if old:
            with contextlib.suppress(Exception):
                vpn_manager_client.close_profile(acct.id, acct.username)
        acct.vpn_config_id = new_id
        acct.updated_at = now_utc()
        session.add(acct)
        session.commit()
        session.refresh(acct)
    activity_log.record(source="system", level="info", account=acct.username,
                        message=f"new USA Proton VPN config {new_id[:8]} assigned (replaced {old[:8] if old else 'none'})")
    return to_read(acct)


@router.post("/{account_id}/browser-profile/open-vps")
def open_account_browser_profile_on_vps(account_id: int, session: Session = Depends(get_session)):
    """Open this profile's browser on the VPS AutoTok deployment (AUTOTOK_VPS_API_URL). Never falls back to local."""
    acct = _get(session, account_id)
    vps = os.getenv("AUTOTOK_VPS_API_URL", "").strip().rstrip("/")
    if not vps:
        raise HTTPException(status_code=400, detail="Open on VPS is not set up: set AUTOTOK_VPS_API_URL to the VPS AutoTok address (e.g. https://app.example.com)")
    headers = {"X-Requested-With": "autotok"}
    token = os.getenv("AUTOTOK_VPS_API_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with httpx.Client(timeout=110, follow_redirects=False) as client:
            listed = client.get(f"{vps}/api/accounts", headers=headers)
            if listed.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"VPS AutoTok at {vps} answered HTTP {listed.status_code} when listing profiles")
            match = next((a for a in listed.json() if a.get("username") == acct.username
                          and (a.get("platform") or "tiktok") == acct.platform), None)
            if not match:
                raise HTTPException(status_code=404, detail=f"Profile '{acct.username}' does not exist on the VPS AutoTok ({vps}); import it there first")
            opened = client.post(f"{vps}/api/accounts/{match['id']}/browser-profile/open", headers=headers)
    except httpx.HTTPError as exc:
        activity_log.record(source="browser", level="error", account=acct.username,
                            message=f"VPS AutoTok unreachable: {type(exc).__name__}")
        raise HTTPException(status_code=502, detail=f"VPS AutoTok at {vps} is unreachable ({type(exc).__name__}); nothing was opened locally") from None
    except ValueError:
        raise HTTPException(status_code=502, detail=f"VPS AutoTok at {vps} did not return a profile list") from None
    if opened.status_code >= 400:
        try:
            detail = opened.json().get("detail") or f"HTTP {opened.status_code}"
        except Exception:
            detail = f"HTTP {opened.status_code}"
        raise HTTPException(status_code=opened.status_code if opened.status_code in (404, 409) else 502, detail=f"VPS: {detail}")
    data = opened.json()
    vnc = str(data.get("vnc_url") or "")
    data["vnc_url"] = vnc if vnc.startswith("http") else f"{vps}{vnc}"
    data["target"] = "vps"
    activity_log.record(source="browser", level="info", account=acct.username, message=f"profile browser opened on the VPS ({vps})")
    return data


@router.post("/vpn/backfill")
def backfill_account_vpns(session: Session = Depends(get_session)):
    """Give every existing account without a Proton config one (each attempt is logged)."""
    with _vpn_assignment_lock:
        return vpn_pool.backfill_missing(session)


@router.get("/{account_id}/vpn/status")
def account_vpn_status(account_id: int, session: Session = Depends(get_session)):
    """Live exit IP of this profile's VPN worker, to prove it is not the machine's own IP."""
    acct = _get(session, account_id)
    if not acct.vpn_config_id:
        return {"vpn_config_id": None, "vpn_status": "none", "vpn_ip": None,
                "detail": "no Proton config assigned - use New USA IP"}
    try:
        prof = vpn_manager_client.profile_status(acct.id, acct.username)  # also stores vpn_ip/vpn_error
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"VPN manager unavailable: {exc}") from None
    session.refresh(acct)
    if prof is None:
        return {"vpn_config_id": acct.vpn_config_id, "vpn_status": "stopped", "vpn_ip": acct.vpn_ip or None,
                "error": acct.vpn_error or None,
                "detail": "profile browser is not running; open it to see its live exit IP"}
    return {"vpn_config_id": acct.vpn_config_id, "vpn_status": prof.get("vpn_status"),
            "vpn_ip": prof.get("vpn_ip"), "vpn_ipv6": prof.get("vpn_ipv6"), "error": prof.get("error"),
            "detail": "live exit IP reported by this profile's own WireGuard worker"}


@router.post("/import-json", response_model=AccountRead, status_code=status.HTTP_201_CREATED)
def import_json_account(
    payload: Any = Body(...),
    account_name: str | None = Query(default=None),
    source_name: str | None = Query(default=None, max_length=255),
    group_name: str | None = Query(default=None, max_length=80),
    surname: str | None = Query(default=None, max_length=80),
    session: Session = Depends(get_session),
):
    """Import a named account object or a raw browser cookie array without overwriting."""
    if isinstance(payload, list):
        name = account_name
        cookies = payload
        user_agent = None
        proxy = None
    elif isinstance(payload, dict):
        name = payload.get("name") or account_name
        cookies = payload.get("cookies")
        user_agent = payload.get("user_agent")
        proxy = payload.get("proxy")
    else:
        raise HTTPException(status_code=400, detail="Expected an account JSON object or cookie array.")

    if not isinstance(name, str) or not name.strip():
        raise HTTPException(status_code=400, detail="Enter an account name for this cookie export.")

    name = name.strip()

    if not isinstance(cookies, list) or not cookies or len(cookies) > 500:
        raise HTTPException(status_code=400, detail="Invalid account JSON: cookies must be a non-empty list of at most 500 entries.")

    if not all(
        isinstance(cookie, dict)
        and isinstance(cookie.get("name"), str)
        and isinstance(cookie.get("value"), str)
        for cookie in cookies
    ):
        raise HTTPException(status_code=400, detail="Invalid account JSON: each cookie must have a string name and value.")

    try:
        saved = SavedAccount(
            name=name,
            cookies=cookies,
            user_agent=user_agent,
            proxy=proxy,
        )
    except (TypeError, ValueError, AutotokError):
        raise HTTPException(status_code=400, detail="Invalid account name or unsupported account data.") from None

    if not saved.has_session:
        raise HTTPException(status_code=400, detail="This JSON does not contain a sessionid cookie.")

    username = saved.name
    existing = session.exec(select(Account).where(Account.username == username)).first()
    if existing or account_store.exists(username):
        raise HTTPException(status_code=409, detail=f"Account '{username}' already exists. No files were changed.")

    try:
        path = account_store.store().save_new(saved)
    except FileExistsError:
        raise HTTPException(status_code=409, detail=f"Account '{username}' already has a session file. No files were changed.") from None
    except OSError:
        raise HTTPException(status_code=500, detail="Could not create the imported session file.") from None

    try:
        acct = Account(
            username=username,
            cookie_path=str(path),
            has_valid_session=saved.has_session,
            platform=_detect_platform(cookies),
            surname=(surname or "").strip()[:80],
        )
        vpn_pool.auto_assign(acct, session)
        session.add(acct)
        session.commit()
        session.refresh(acct)
    except Exception:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail="The session file was saved, but database registration failed. The file was preserved."
        ) from None

    _import_group(session, source_name, "json", [acct.id], name=group_name)
    return to_read(acct)


@router.post("/browser-profile/create", response_model=AccountRead, status_code=status.HTTP_201_CREATED)
def create_persistent_browser_profile(payload: AccountCreate, session: Session = Depends(get_session)):
    """Create a persistent browser identity before the user has logged into TikTok."""
    username = payload.username.strip()
    existing = session.exec(select(Account).where(Account.username == username)).first()
    if existing or account_store.exists(username):
        raise HTTPException(status_code=409, detail=f"Account/profile '{username}' already exists. No files were changed.")
    saved = SavedAccount(name=username, cookies=[])
    try:
        path = account_store.store().save_new(saved)
    except FileExistsError:
        raise HTTPException(status_code=409, detail=f"Account/profile '{username}' already exists. No files were changed.") from None
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not create persistent profile: {exc}") from None
    acct = Account(
        username=username, display_name=payload.display_name, cookie_path=str(path),
        has_valid_session=False,
    )
    vpn_pool.auto_assign(acct, session)
    try:
        session.add(acct)
        session.commit()
        session.refresh(acct)
    except Exception:
        session.rollback()
        # Preserve the newly-created profile data for recovery; never overwrite it.
        raise HTTPException(status_code=500, detail="Profile data was created but database registration failed; the profile file was preserved.") from None
    return to_read(acct)


@router.put("/{account_id}/vpn", response_model=AccountRead)
def assign_account_vpn(account_id: int, payload: AccountVpnUpdate, session: Session = Depends(get_session)):
    from api.routers.vpn import VPN_CONFIG_LOCK, _read_config
    with _vpn_assignment_lock, VPN_CONFIG_LOCK:
        acct = _get(session, account_id)
        config_id = payload.vpn_config_id
        if config_id:
            if not re.fullmatch(r"[a-f0-9]{32}", config_id):
                raise HTTPException(status_code=400, detail="Invalid VPN configuration ID.")
            _read_config(config_id)
            other = session.exec(select(Account).where(Account.vpn_config_id == config_id, Account.id != account_id)).first()
            if other:
                raise HTTPException(status_code=409, detail=f"This WireGuard configuration is already assigned to '{other.username}'.")
        state = _all_profile_browsers()
        if (acct.vpn_config_id or config_id) and not state.get("vpn_manager_available", True):
            raise HTTPException(status_code=503, detail="VPN manager is unavailable; VPN assignment was not changed.")
        if any(p.get("username") == acct.username and p.get("status") in ("starting", "active", "stopping") for p in state.get("profiles", [])):
            raise HTTPException(status_code=409, detail="Close this browser profile before changing its VPN assignment.")
        if acct.vpn_config_id and acct.vpn_config_id != config_id:
            try:
                vpn_manager_client.close_profile(acct.id, acct.username)
            except Exception:
                raise HTTPException(status_code=502, detail="Could not stop the previous VPN worker; assignment was not changed.") from None
        acct.vpn_config_id = config_id
        acct.updated_at = now_utc()
        session.add(acct)
        session.commit()
        session.refresh(acct)
        return to_read(acct)


@router.post("/{account_id}/browser-profile/open", status_code=status.HTTP_202_ACCEPTED)
def open_account_browser_profile(account_id: int, session: Session = Depends(get_session)):
    """Open a visible persistent Chromium profile seeded from this account's cookies."""
    acct = _get(session, account_id)
    # A browser profile is a durable local browser identity, not proof of a TikTok login.
    # Ensure even legacy DB-only accounts have a safe empty account-store file.
    try:
        saved = account_store.load(acct.username)
    except AutotokError:
        if account_store.exists(acct.username):
            raise HTTPException(status_code=400, detail="The saved account data could not be read.") from None
        try:
            saved = SavedAccount(name=acct.username, cookies=[])
            account_store.store().save_new(saved)
        except FileExistsError:
            saved = account_store.load(acct.username)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Could not initialize browser profile: {exc}") from None
    acct.cookie_path = account_store.file_path(acct.username)
    acct.has_valid_session = saved.has_session
    # Reuse the session id if this account already has an active browser.
    profiles_known = True
    try:
        profile_state = _all_profile_browsers()
        if getattr(acct, "vpn_config_id", None) and not profile_state.get("vpn_manager_available", True):
            raise HTTPException(status_code=503, detail="VPN manager is unavailable; the assigned VPN browser was not started.")
        current_profiles = profile_state.get("profiles", [])
    except HTTPException:
        raise
    except Exception:
        current_profiles = []
        profiles_known = False
    current, closing = _own_live_profiles(current_profiles, acct.username)
    # A stop in progress normally finishes within seconds: wait for it instead of failing at once.
    deadline = time.monotonic() + _CLOSING_WAIT_SECONDS
    while closing and time.monotonic() < deadline:
        time.sleep(_CLOSING_POLL_SECONDS)
        try:
            current_profiles = _all_profile_browsers().get("profiles", [])
        except Exception:
            break
        current, closing = _own_live_profiles(current_profiles, acct.username)
    if closing:
        raise HTTPException(status_code=409, detail=f"This account browser is still closing after {_CLOSING_WAIT_SECONDS:.0f}s. Try again in a moment.")
    stored = acct.browser_session_id
    if profiles_known and stored and not (current and current.get("session_id") == stored):
        # No live browser carries the stored id (crash, deploy restart, manual close):
        # it is a stale marker, not a conflict. Clear it and continue.
        acct.browser_session_id = None
        activity_log.record(source="browser", level="info", account=acct.username,
                            message="cleared a stale browser session marker; no live browser had that id")
    if current and current.get("session_id"):
        sid = current["session_id"]  # this account's own live browser: reuse it
    elif not profiles_known and acct.browser_session_id:
        sid = acct.browser_session_id
    else:
        sid = uuid.uuid4().hex
    acct.browser_session_id = sid
    session.add(acct)
    session.commit()
    token = profile_callback_token(acct.username, sid)
    api_base = os.getenv("API_PUBLIC_URL", "http://api:8000").rstrip("/")
    callback = f"{api_base}/api/accounts/{acct.id}/browser-profile/sync?session_id={sid}"
    try:
        if getattr(acct, "vpn_config_id", None):
            result = vpn_manager_client.open_profile(
                acct.id, acct.username, session_id=sid,
                callback_token=token, vpn_config_id=acct.vpn_config_id,
            )
        else:
            result = novnc_client.open_profile(
                acct.username, session_id=sid, callback_url=callback, callback_token=token
            )
    except Exception as exc:
        acct.browser_session_id = None
        session.add(acct)
        session.commit()
        activity_log.record(source="browser", level="error", account=acct.username,
                            message=f"profile browser could not open: {exc}")
        raise HTTPException(status_code=502, detail=f"Could not open account browser: {exc}") from None
    if result.get("session_id") != sid:
        # The browser service kept another session for this account. Reuse it only
        # when it is verifiably live for this account; otherwise it is a real conflict.
        returned = result.get("session_id")
        live = result.get("status") in ("starting", "active")
        if returned and not live:
            try:
                mine, _ = _own_live_profiles(_all_profile_browsers().get("profiles", []), acct.username)
                live = bool(mine and mine.get("session_id") == returned)
            except Exception:
                live = False
        if not (returned and live):
            acct.browser_session_id = None
            session.add(acct)
            session.commit()
            raise HTTPException(status_code=409, detail="A previous browser session is still active. Close it and try again.")
        acct.browser_session_id = returned
        session.add(acct)
        session.commit()
    result["vnc_url"] = (
        vpn_manager_client.build_vnc_url(acct.id, result["session_id"])
        if getattr(acct, "vpn_config_id", None) else novnc_client.build_vnc_url(result["session_id"])
    )
    activity_log.record(source="browser", level="info", account=acct.username,
                        message="persistent browser profile opened")
    return result


@router.post("/{account_id}/browser-profile/sync")
def sync_account_browser_profile(
    account_id: int,
    payload: BrowserProfileCookieSyncRequest,
    session_id: str = Query(min_length=32, max_length=32, pattern=r"^[a-f0-9]{32}$"),
    profile_token: str = Header(default="", alias="X-AutoTok-Profile-Token"),
    session: Session = Depends(get_session),
):
    """Accept changed TikTok cookies only from the signed persistent browser session."""
    acct = _get(session, account_id)
    expected = profile_callback_token(acct.username, session_id)
    if acct.browser_session_id != session_id or not hmac.compare_digest(profile_token, expected):
        raise HTTPException(status_code=403, detail="invalid or stale browser profile callback token")
    cookies = [
        c for c in payload.cookies
        if isinstance(c, dict) and isinstance(c.get("name"), str)
        and isinstance(c.get("value"), str)
        and (str(c.get("domain", "")).lower().lstrip(".") == "tiktok.com"
             or str(c.get("domain", "")).lower().lstrip(".").endswith(".tiktok.com")
             or _is_instagram_domain(str(c.get("domain", ""))))
    ]
    if len(cookies) > 500:
        raise HTTPException(status_code=400, detail="browser profile provided too many TikTok cookies")
    try:
        try:
            saved = account_store.load(acct.username)
        except AutotokError:
            if account_store.exists(acct.username):
                raise
            saved = SavedAccount(name=acct.username, cookies=[])
        incoming_has_session = any(
            c.get("name") == "sessionid" and c.get("value")
            for c in cookies
        )
        # A persistent browser can be temporarily logged out (or expose an
        # incomplete cookie snapshot during startup/shutdown). Never let that
        # snapshot destroy the last known authenticated session on disk.
        # Brand-new profiles still accept logged-out cookie jars; a later
        # snapshot containing sessionid will replace them normally.
        if saved.has_session and not incoming_has_session:
            acct.cookie_path = account_store.file_path(acct.username)
            acct.has_valid_session = True
            acct.updated_at = now_utc()
            session.add(acct)
            session.commit()
            return {
                "ok": True,
                "username": acct.username,
                "cookie_count": len(saved.cookies),
                "preserved_existing_session": True,
                "reason": "incoming browser snapshot did not contain sessionid",
            }
        saved.cookies = cookies
        if payload.user_agent:
            saved.user_agent = payload.user_agent
        account_store.store().save(saved)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not save updated browser session: {exc}") from None
    acct.cookie_path = account_store.file_path(acct.username)
    acct.has_valid_session = saved.has_session
    acct.updated_at = now_utc()
    session.add(acct)
    session.commit()
    return {
        "ok": True,
        "username": acct.username,
        "cookie_count": len(cookies),
        "preserved_existing_session": False,
    }


@router.delete("/{account_id}/browser-profile", status_code=status.HTTP_202_ACCEPTED)
def close_account_browser_profile(account_id: int, session: Session = Depends(get_session)):
    acct = _get(session, account_id)
    try:
        result = (
            vpn_manager_client.close_profile(acct.id, acct.username)
            if getattr(acct, "vpn_config_id", None) else novnc_client.close_profile(acct.username)
        )
        if result.get("status") == "closed":
            acct.browser_session_id = None
            session.add(acct)
            session.commit()
        activity_log.record(source="browser", level="info", account=acct.username,
                            message="persistent browser profile close requested")
        return result
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not close account browser: {exc}") from None


@router.get("/{account_id}", response_model=AccountRead)
def get_account(account_id: int, session: Session = Depends(get_session)):
    return to_read(_get(session, account_id))


@router.post("", response_model=AccountRead, status_code=status.HTTP_201_CREATED)
def create_account(payload: AccountCreate, session: Session = Depends(get_session)):
    # Require the session file to already exist. This endpoint is how CLI-
    # created sessions get promoted into the DB; it is NOT how new logins happen.
    if not account_store.exists(payload.username):
        raise HTTPException(
            status_code=400,
            detail=(
                f"No saved session for '{payload.username}'. "
                "Log in first (autotok login, or /api/login/browser/start)."
            ),
        )
    existing = session.exec(select(Account).where(Account.username == payload.username)).first()
    if existing:
        raise HTTPException(status_code=409, detail="account with that username already exists")

    acct = Account(
        username=payload.username,
        display_name=payload.display_name,
        cookie_path=account_store.file_path(payload.username),
        has_valid_session=account_store.has_valid_session(payload.username),
    )
    vpn_pool.auto_assign(acct, session)
    session.add(acct)
    session.commit()
    session.refresh(acct)
    activity_log.record(source="system", level="info", account=acct.username,
                        message="account added to dashboard")
    return to_read(acct)


@router.patch("/{account_id}", response_model=AccountRead)
def update_account(
    account_id: int,
    payload: AccountUpdate,
    session: Session = Depends(get_session),
):
    acct = _get(session, account_id)
    if payload.display_name is not None:
        acct.display_name = profile_names.unique_display_name(
            session, acct.platform, payload.display_name, exclude_id=acct.id) or None
    if payload.surname is not None:
        acct.surname = payload.surname.strip()[:80]
    if payload.proxy is not None:
        try:
            account_store.set_proxy(acct.username, payload.proxy or None)
        except AutotokError as e:
            raise HTTPException(status_code=400, detail=str(e))
    acct.updated_at = now_utc()
    session.add(acct)
    session.commit()
    session.refresh(acct)
    return to_read(acct)


@router.post("/{account_id}/check", response_model=SessionCheckResponse)
def check_account_session(account_id: int, session: Session = Depends(get_session)):
    """Ask TikTok whether the saved session still works (through the account's proxy).

    Only TikTok rejecting the session marks it invalid; a network or proxy
    failure is reported as 502 and leaves the stored state alone."""
    acct = _get(session, account_id)
    if not account_store.exists(acct.username):
        valid = False
    else:
        try:
            valid = Client.from_account(acct.username).check_session()
        except NotLoggedInError:
            valid = False
        except AutotokError as e:
            activity_log.record(source="login", level="warning", account=acct.username,
                                message=f"session check could not reach TikTok: {e}")
            raise HTTPException(status_code=502, detail=str(e)) from None
    acct.has_valid_session = valid
    acct.updated_at = now_utc()
    session.add(acct)
    session.commit()
    activity_log.record(
        source="login",
        level="success" if valid else "warning",
        account=acct.username,
        message="session check: valid" if valid else "session check: TikTok session is no longer valid",
    )
    return SessionCheckResponse(valid=valid)


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(account_id: int, session: Session = Depends(get_session)):
    acct = _get(session, account_id)
    rows = session.exec(select(ScheduledUpload).where(ScheduledUpload.account_id == acct.id)).all()
    if any(r.status in ("pending", "running") for r in rows):
        raise HTTPException(
            status_code=409,
            detail="this account has pending or running scheduled uploads; cancel them first",
        )
    link_tasks = session.exec(select(VideoLinkTask).where(VideoLinkTask.account_id == acct.id)).all()
    if any(r.status in ("scheduled", "running") for r in link_tasks):
        raise HTTPException(
            status_code=409,
            detail="this account has scheduled or running video save/copy tasks; delete them first",
        )
    fyp_rows = session.exec(select(FYPSession).where(FYPSession.account_id == acct.id)).all()
    if any(r.status not in ("completed", "stopped", "failed", "blocked") for r in fyp_rows):
        raise HTTPException(
            status_code=409,
            detail="this account has an active or unfinished FYP session; stop it first",
        )
    # Delete DB rows first — if file deletion fails afterwards the user can
    # still re-import. The reverse is harder to recover from.
    account_id = acct.id
    username = acct.username
    vpn_config_id = acct.vpn_config_id
    for r in rows:  # finished schedule history for this account
        session.delete(r)
    for r in link_tasks:  # finished save/copy history for this account
        session.delete(r)
    session.flush()  # the rows reference the account, so they must go first
    for r in fyp_rows:
        for ev in session.exec(select(FYPEvent).where(FYPEvent.session_id == r.id)).all():
            session.delete(ev)
        session.delete(r)
    session.flush()
    session.delete(acct)
    session.commit()
    try:
        if vpn_config_id:
            vpn_manager_client.close_profile(account_id, username, delete_data=True)
        else:
            novnc_client.close_profile(username, delete_data=True, timeout=1.5)
    except Exception:
        pass  # account deletion must not be blocked by a stopped browser service
    account_store.delete(username)
    activity_log.record(source="system", level="warning", account=username,
                        message="account deleted from dashboard and session store")


@router.post("/import-from-disk", response_model=List[AccountRead])
def import_from_disk(session: Session = Depends(get_session)):
    """Register saved sessions that are not in the DB yet. Users who log in
    with `autotok login -n foo` can click one button in the UI to see them."""
    imported: list[Account] = []
    existing = {a.username for a in session.exec(select(Account)).all()}
    for username in account_store.list_usernames_on_disk():
        if username in existing:
            continue
        acct = Account(
            username=username,
            cookie_path=account_store.file_path(username),
            has_valid_session=account_store.has_valid_session(username),
        )
        vpn_pool.auto_assign(acct, session)
        session.add(acct)
        imported.append(acct)
    session.commit()
    for a in imported:
        session.refresh(a)
    if imported:
        activity_log.record(source="system", level="info",
                            message=f"{len(imported)} account(s) imported from disk")
    return [to_read(a) for a in imported]
