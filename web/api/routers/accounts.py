"""CRUD for TikTok accounts and persistent browser profiles. A profile can
exist with an empty cookie jar before TikTok login; browser profile storage is
kept independently from login state. The browser-login flow remains available
for users who want to create an account by logging in immediately.
"""
from __future__ import annotations

import hmac
import os
import re
import threading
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
from api.services import account_store, activity as activity_log, novnc_client, vpn_manager_client, zip_cookie_importer
from api.routers.login import profile_callback_token
from autotok import Client
from autotok.accounts import Account as SavedAccount
from autotok.errors import AutotokError, NotLoggedInError

router = APIRouter(prefix="/api/accounts", tags=["accounts"])
_vpn_assignment_lock = threading.RLock()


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


_zip_import_lock = threading.RLock()


def _read_zip_upload(file: UploadFile) -> bytes:
    blob = file.file.read(zip_cookie_importer.MAX_ARCHIVE_BYTES + 1)
    if len(blob) > zip_cookie_importer.MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail="ZIP exceeds the 25 MB upload limit.")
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


@router.post("/import-zip/preview")
def preview_zip_import(file: UploadFile = File(...), session: Session = Depends(get_session)):
    """Scan an uploaded ZIP and return a secret-free import preview."""
    report = _scan_zip_upload(file)
    existing = _existing_profile_names(session)
    proposed = zip_cookie_importer.next_numeric_profile_names(existing, len(report.candidates))
    return {
        "report": zip_cookie_importer.public_report(report),
        "proposed_names": proposed,
        "existing_account_count": len(existing),
        "max_archive_bytes": zip_cookie_importer.MAX_ARCHIVE_BYTES,
    }


@router.post("/import-zip/commit", status_code=status.HTTP_201_CREATED)
def commit_zip_import(file: UploadFile = File(...), session: Session = Depends(get_session)):
    """Re-scan the uploaded ZIP and create numeric-named accounts without overwriting."""
    report = _scan_zip_upload(file)
    if not report.candidates:
        raise HTTPException(status_code=400, detail="No usable TikTok session candidates were found in this ZIP.")
    results: list[dict[str, Any]] = []
    with _zip_import_lock:
        existing = _existing_profile_names(session)
        names = zip_cookie_importer.next_numeric_profile_names(existing, len(report.candidates))
        for candidate, name in zip(report.candidates, names):
            result: dict[str, Any] = {
                "source_file": candidate.source_file,
                "source_index": candidate.source_index,
                "username": name,
                "status": "failed",
                "account_id": None,
                "error": None,
                "verification": "not_verified",
            }
            results.append(result)
            if session.exec(select(Account).where(Account.username == name)).first() or account_store.exists(name):
                result["error"] = "assigned name is already in use"
                continue
            try:
                session_cookie = next(
                    (c for c in candidate.cookies if c.get("name") == "sessionid" and c.get("value")), None
                )
                datacenter_cookie = next(
                    (c for c in candidate.cookies if c.get("name") == "tt-target-idc" and c.get("value")), None
                )
                if not session_cookie:
                    raise ValueError("missing sessionid")
                # Reuse the same session-import path as `autotok login --sessionid`:
                # the durable account stores the auth cookie AutoTok already knows
                # how to use for uploads and browser login.
                saved = SavedAccount.from_session_id(
                    name,
                    str(session_cookie.get("value")),
                    datacenter=str(datacenter_cookie.get("value")) if datacenter_cookie else None,
                    user_agent=candidate.user_agent,
                    proxy=candidate.proxy,
                )
            except Exception:
                result["error"] = "invalid account data for this candidate"
                continue
            if not saved.has_session:
                result["error"] = "candidate did not contain a usable sessionid"
                continue
            try:
                path = account_store.store().save_new(saved)
            except FileExistsError:
                result["error"] = "account file already exists"
                continue
            except Exception:
                result["error"] = "could not create the session file"
                continue
            acct = Account(username=name, cookie_path=str(path), has_valid_session=saved.has_session)
            try:
                session.add(acct)
                session.commit()
                session.refresh(acct)
            except Exception:
                session.rollback()
                result["error"] = "session file saved but database registration failed; the file was preserved"
                result["file_preserved"] = True
                continue
            result.update({"status": "imported", "account_id": acct.id})
    imported = [r for r in results if r["status"] == "imported"]
    failed = [r for r in results if r["status"] != "imported"]
    return {
        "results": results,
        "imported_count": len(imported),
        "failed_count": len(failed),
        "verification": "not_verified",
        "report": zip_cookie_importer.public_report(report),
    }


@router.post("/import-json", response_model=AccountRead, status_code=status.HTTP_201_CREATED)
def import_json_account(
    payload: Any = Body(...),
    account_name: str | None = Query(default=None),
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
        )
        session.add(acct)
        session.commit()
        session.refresh(acct)
    except Exception:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail="The session file was saved, but database registration failed. The file was preserved."
        ) from None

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
    current = next((
        p for p in current_profiles
        if p.get("username") == acct.username and p.get("status") in ("starting", "active")
    ), None)
    closing = next((
        p for p in current_profiles
        if p.get("username") == acct.username and p.get("status") == "stopping"
    ), None)
    if closing:
        raise HTTPException(status_code=409, detail="This account browser is still closing. Try again in a moment.")
    if current and acct.browser_session_id != current.get("session_id"):
        raise HTTPException(status_code=409, detail="An older browser session is still active. Close it before reopening this profile.")
    if current:
        sid = current["session_id"]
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
        raise HTTPException(status_code=502, detail=f"Could not open account browser: {exc}") from None
    if result.get("session_id") != sid:
        # Do not silently attach an unrelated/stale browser thread to this
        # account. The user can close it and retry once noVNC status is fresh.
        acct.browser_session_id = None
        session.add(acct)
        session.commit()
        raise HTTPException(status_code=409, detail="A previous browser session is still active. Close it and try again.")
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
             or str(c.get("domain", "")).lower().lstrip(".").endswith(".tiktok.com"))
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
        acct.display_name = payload.display_name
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
        session.add(acct)
        imported.append(acct)
    session.commit()
    for a in imported:
        session.refresh(a)
    if imported:
        activity_log.record(source="system", level="info",
                            message=f"{len(imported)} account(s) imported from disk")
    return [to_read(a) for a in imported]
