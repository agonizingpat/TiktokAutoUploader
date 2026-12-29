"""Real-browser TikTok login verification for persistent profiles.

For each account: open its own persistent Chromium profile (noVNC owner),
check inside that browser context that the imported session cookie is present,
ask TikTok who is logged in, close the browser, reopen it and check again so
persistence across restarts is proven. Nothing here reads or logs cookie values.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from typing import Callable

from sqlmodel import Session, select

from api import db
from api.db import now_utc
from api.models import Account
from api.services import activity as activity_log, novnc_client, vpn_manager_client

log = logging.getLogger("api.login_verifier")

LOGIN_VERIFIED = "login_verified"
LOGGED_IN_UNCONFIRMED = "logged_in_identity_unconfirmed"
LOGIN_FAILED = "login_failed"
MANUAL_LOGIN_REQUIRED = "manual_login_required"
IDENTITY_MISMATCH = "identity_mismatch"
VERIFICATION_UNAVAILABLE = "verification_unavailable"
PENDING = "pending_verification"
VERIFYING = "verifying"
LOGGED_IN = {LOGIN_VERIFIED, LOGGED_IN_UNCONFIRMED}

_queue_lock = threading.Lock()
_running: set[int] = set()


def classify(check: dict, expected_uid: str | None) -> tuple[str, str, str]:
    """Map one in-browser check to (status, detail, identity). Pure; unit tested."""
    if not check.get("cookie_present"):
        return LOGIN_FAILED, "the imported session cookie is not present in this profile's browser", ""
    if check.get("session_matches_import") is False:
        return IDENTITY_MISMATCH, "this profile's browser holds a different session than the one imported", ""
    if check.get("navigation_error"):
        return VERIFICATION_UNAVAILABLE, "TikTok could not be opened (network or proxy problem)", ""
    if check.get("challenge_detected"):
        return MANUAL_LOGIN_REQUIRED, "TikTok is showing a security check; complete it yourself in the browser", ""
    info = check.get("account_info") or {}
    uid = str(info.get("user_id") or "")
    identity = str(info.get("username") or "")[:128]
    if uid:
        if expected_uid and uid != expected_uid:
            return IDENTITY_MISMATCH, f"TikTok reports a different account (user id …{uid[-4:]}) than the imported session (…{expected_uid[-4:]})", identity
        if expected_uid:
            return LOGIN_VERIFIED, "TikTok confirmed the login and the account matches the imported session", identity
        return LOGGED_IN_UNCONFIRMED, "TikTok reports a logged-in account; the cookies did not say which account to expect", identity
    if info.get("fetch_error") or info.get("parse_error"):
        if check.get("login_button_visible") is True:
            return LOGIN_FAILED, "TikTok shows the Log in button: the session was not accepted", ""
        return VERIFICATION_UNAVAILABLE, "TikTok's account check did not answer", ""
    if info.get("message") == "error" or info.get("error_code") or check.get("login_button_visible") is True:
        return LOGIN_FAILED, "TikTok did not accept this session (logged out or expired)", ""
    return VERIFICATION_UNAVAILABLE, "TikTok's answer did not show whether the account is logged in", ""


def _uses_vpn(acct: Account) -> bool:
    return bool(getattr(acct, "vpn_config_id", None))


def _status(acct: Account) -> dict | None:
    if _uses_vpn(acct):
        return vpn_manager_client.profile_status(acct.id, acct.username)
    return novnc_client.profile_status(acct.username)


def _wait_status(acct: Account, wanted: set[str], timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        state = _status(acct)
        last = (state or {}).get("status", "closed")
        if last in wanted:
            return last
        if last == "failed":
            return last
        time.sleep(1.5)
    return last


def _open(acct: Account) -> bool:
    from api.routers.login import profile_callback_token
    sid = uuid.uuid4().hex
    with Session(db.engine) as s:
        row = s.get(Account, acct.id)
        row.browser_session_id = sid
        s.add(row); s.commit()
    token = profile_callback_token(acct.username, sid)
    if _uses_vpn(acct):
        vpn_manager_client.open_profile(
            acct.id, acct.username, session_id=sid,
            callback_token=token, vpn_config_id=acct.vpn_config_id,
        )
    else:
        api_base = os.getenv("API_PUBLIC_URL", "http://api:8000").rstrip("/")
        novnc_client.open_profile(
            acct.username, session_id=sid,
            callback_url=f"{api_base}/api/accounts/{acct.id}/browser-profile/sync?session_id={sid}",
            callback_token=token,
        )
    return _wait_status(acct, {"active"}, 90) == "active"


def _alog(username: str, level: str, message: str) -> None:
    activity_log.record(source="login", level=level, account=username, message=f"login check: {message}")


def _last_error(acct: Account) -> str:
    try:
        return str((_status(acct) or {}).get("error") or "")
    except Exception:
        return ""


def _close(acct: Account) -> None:
    try:
        if _uses_vpn(acct):
            vpn_manager_client.close_profile(acct.id, acct.username)
        else:
            novnc_client.close_profile(acct.username)
    except Exception as exc:
        _alog(acct.username, "warning", f"browser close failed: {type(exc).__name__}: {str(exc)[:150]}")
        return
    final = _wait_status(acct, {"closed"}, 45)
    _alog(acct.username, "info", f"browser closed (state: {final or 'unknown'})")


def _check(acct: Account, fingerprint: str) -> dict:
    payload = {"expected_session_hash": fingerprint, "platform": getattr(acct, "platform", "tiktok") or "tiktok"}
    if _uses_vpn(acct):
        return vpn_manager_client.profile_command(acct.id, acct.username, "verify_login", payload, timeout=90.0)
    return novnc_client.profile_command(acct.username, "verify_login", payload, timeout=90.0)


def _save(account_id: int, status: str, detail: str, identity: str = "") -> None:
    with Session(db.engine) as s:
        row = s.get(Account, account_id)
        if not row:
            return
        row.login_status = status
        row.login_detail = detail[:500]
        if identity:
            row.login_identity = identity
            if not row.display_name:
                from api.services.profile_names import unique_display_name
                row.display_name = unique_display_name(s, getattr(row, "platform", "tiktok") or "tiktok", identity, row.id)
        if status not in (VERIFYING, PENDING):
            row.login_checked_at = now_utc()
            if status in LOGGED_IN:
                row.has_valid_session = True
            elif status != VERIFICATION_UNAVAILABLE:
                row.has_valid_session = False
        row.updated_at = now_utc()
        s.add(row); s.commit()


def summarize(check: dict) -> str:
    """Secret-free description of one raw in-browser check. Pure; unit tested."""
    info = check.get("account_info") or {}
    parts = [
        f"session cookie present={check.get('cookie_present')}",
        f"matches saved session={check.get('session_matches_import')}",
        f"tiktok cookies={check.get('tiktok_cookie_count')}",
    ]
    if check.get("navigation_error"):
        parts.append(f"navigation error={str(check['navigation_error'])[:120]}")
    if "page_url" in check:
        parts.append(f"page={str(check.get('page_url'))[:100]}")
    if "challenge_detected" in check:
        parts.append(f"security check shown={check.get('challenge_detected')}")
    if "login_button_visible" in check:
        parts.append(f"Log in button visible={check.get('login_button_visible')}")
    if info:
        err = info.get("error_code") or info.get("fetch_error") or ("unparseable reply" if info.get("parse_error") else "-")
        parts.append(
            f"account info: http={info.get('http_status')}, message={info.get('message')}, "
            f"user id={'yes' if info.get('user_id') else 'no'}, username={info.get('username') or '-'}, error={err}"
        )
    elif check.get("cookie_present") is False:
        parts.append("account info not requested (no session cookie in the browser)")
    return "; ".join(parts)


def adopt_live_session(acct: Account, check: dict) -> dict:
    """Adopt a login the user made inside this profile's own browser.

    When TikTok confirms a logged-in account but the browser holds a different
    session than the stored fingerprint (or no account was expected yet), the
    live session becomes this profile's session: session_fingerprint and
    expected_uid are updated so the check verifies instead of reporting a
    mismatch. Returns the check to classify (patched when adopted).
    """
    info = check.get("account_info") or {}
    uid = str(info.get("user_id") or "")[:32]
    live_hash = str(check.get("live_session_hash") or "")
    if not (check.get("cookie_present") and uid and live_hash):
        return check
    session_changed = live_hash != (acct.session_fingerprint or "")
    uid_changed = bool(acct.expected_uid) and uid != acct.expected_uid
    if not (session_changed or uid_changed or not acct.expected_uid):
        return check
    with Session(db.engine) as s:
        row = s.get(Account, acct.id)
        if row:
            row.session_fingerprint = live_hash
            row.expected_uid = uid
            row.has_valid_session = True
            row.updated_at = now_utc()
            s.add(row)
            s.commit()
    acct.session_fingerprint = live_hash
    acct.expected_uid = uid
    what = "a new login made in this profile's browser" if session_changed else "the logged-in TikTok account"
    _alog(acct.username, "info",
          f"adopted {what} (user id …{uid[-4:]}" + (", account changed" if uid_changed else "") + ")")
    patched = dict(check)
    patched["session_matches_import"] = True
    return patched


def _level(status: str) -> str:
    if status in LOGGED_IN:
        return "success"
    if status in (VERIFICATION_UNAVAILABLE, MANUAL_LOGIN_REQUIRED):
        return "warning"
    return "error"


def verify_account(account_id: int) -> str:
    """Run the full open → check → restart → check cycle for one account, logging each step."""
    with Session(db.engine) as s:
        acct = s.get(Account, account_id)
        if not acct:
            return VERIFICATION_UNAVAILABLE
        s.expunge(acct)
    name = acct.username
    _save(account_id, VERIFYING, "opening this profile's browser")
    _alog(name, "info", "started (" + ("own Proton VPN worker" if _uses_vpn(acct) else "shared browser, no VPN") + ")")
    already_open = (_status(acct) or {}).get("status") in ("starting", "active")
    if already_open:
        _alog(name, "info", "browser already open; checking the live session inside it")
    try:
        if not already_open:
            if not _open(acct):
                why = _last_error(acct) or "the browser did not become active within 90s"
                _alog(name, "error", f"browser open failed: {why}")
                _save(account_id, VERIFICATION_UNAVAILABLE, f"the profile's browser did not start: {why}")
                return VERIFICATION_UNAVAILABLE
            _alog(name, "info", "browser opened")
        check = _check(acct, acct.session_fingerprint)
        _alog(name, "info", f"check 1 raw: {summarize(check)}")
        check = adopt_live_session(acct, check)
        status, detail, identity = classify(check, acct.expected_uid or None)
        _alog(name, "info", f"check 1 result: {status} - {detail}")
        if status in LOGGED_IN and not already_open:
            _close(acct)
            if not _open(acct):
                why = _last_error(acct) or "timed out"
                _alog(name, "warning", f"browser reopen failed: {why}")
                status, detail = VERIFICATION_UNAVAILABLE, f"logged in, but the browser did not restart to confirm persistence: {why}"
            else:
                _alog(name, "info", "browser reopened to test persistence")
                check2 = adopt_live_session(acct, _check(acct, acct.session_fingerprint))
                _alog(name, "info", f"check 2 raw: {summarize(check2)}")
                again, detail2, identity2 = classify(check2, acct.expected_uid or None)
                if again in LOGGED_IN:
                    detail += "; still logged in after closing and reopening the browser"
                    identity = identity2 or identity
                else:
                    status, detail = again, f"after restarting the browser: {detail2}"
        _save(account_id, status, detail, identity)
        _alog(name, _level(status), f"finished: {status} - {detail}")
        return status
    except Exception as exc:  # browser owner down, timeouts
        msg = str(exc)[:200] or type(exc).__name__
        log.warning("login verification unavailable for account %s: %s", account_id, type(exc).__name__)
        _alog(name, "error", f"failed: {type(exc).__name__}: {msg}")
        _save(account_id, VERIFICATION_UNAVAILABLE, f"the browser service could not be reached: {msg}")
        return VERIFICATION_UNAVAILABLE
    finally:
        if not already_open:
            _close(acct)


def _run_all(ids: list[int]) -> None:
    total = len(ids)
    for n, account_id in enumerate(ids, 1):
        activity_log.record(source="login", level="info", message=f"login check: profile {n} of {total} (account id {account_id})")
        try:
            verify_account(account_id)
        except Exception as exc:  # never let one profile stop the rest of the batch
            log.warning("login verification crashed for account %s: %s", account_id, type(exc).__name__)
            activity_log.record(source="login", level="error",
                                message=f"login check: account id {account_id} crashed ({type(exc).__name__}); continuing with the rest")
            try:
                _save(account_id, VERIFICATION_UNAVAILABLE, f"the check crashed: {type(exc).__name__}")
            except Exception:
                pass
        finally:
            with _queue_lock:
                _running.discard(account_id)


def schedule(ids: list[int], runner: Callable[[list[int]], None] | None = None) -> list[int]:
    """Verify accounts one at a time in the background. Returns ids queued."""
    with _queue_lock:
        todo = [i for i in ids if i not in _running]
        _running.update(todo)
    for i in todo:
        _save(i, PENDING, "waiting for its turn to be checked in a real browser")
    if todo:
        threading.Thread(target=runner or _run_all, args=(todo,), daemon=True).start()
    return todo


def reset_stale() -> int:
    """Checks interrupted by an api restart must not stay pending/verifying forever."""
    try:
        with Session(db.engine) as s:
            rows = s.exec(select(Account).where(Account.login_status.in_([PENDING, VERIFYING]))).all()
            for row in rows:
                row.login_status = VERIFICATION_UNAVAILABLE
                row.login_detail = "the previous check was interrupted (service restarted); run Check login again"
                row.login_checked_at = now_utc()
                s.add(row)
            s.commit()
            count = len(rows)
        if count:
            activity_log.record(source="login", level="warning",
                                message=f"login check: reset {count} check(s) interrupted by a restart")
        return count
    except Exception:
        log.debug("reset_stale failed", exc_info=True)
        return 0
