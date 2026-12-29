"""FYP session worker.

Runs inside the API service as a bounded set of daemon threads. Browser work is
always delegated to the existing noVNC profile owner; this module only owns the
session state machine, VPN gate, heartbeats, and scroll scheduling.
"""
from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, select

import api.db as _api_db
from api.db import now_utc
from api.models import Account, FYPConfig, FYPSession
from api.services import activity as activity_log
from api.services.fyp import browser as fyp_browser
from api.services.fyp.providers import get_vpn_provider
from api.services.fyp.state import ACTIVE_STATUSES, TERMINAL_STATUSES, transition
from api.services.fyp.vpn import require_vpn_ready, VPNVerificationError
from api.services.novnc_client import BrowserOwnerError

log = logging.getLogger("fyp.worker")

POLL_SECONDS = float(os.getenv("FYP_WORKER_POLL_SECONDS", "1.0"))
HEARTBEAT_SECONDS = 5.0
STALE_HEARTBEAT_SECONDS = 45.0
# Same startup grace the VPN manager gives a worker (WireGuard + exit-IP/DNS probe + Chromium).
PROFILE_STARTUP_GRACE_SECONDS = float(os.getenv("FYP_PROFILE_STARTUP_SECONDS", "120"))

_runners_lock = threading.Lock()
_runners: dict[str, threading.Thread] = {}
_controls: dict[str, "_SessionControl"] = {}
_stop_event = threading.Event()


class _SessionControl:
    def __init__(self) -> None:
        self.pause = threading.Event()
        self.resume = threading.Event()
        self.stop = threading.Event()
        self.lock = threading.Lock()


def _control(session_id: str) -> _SessionControl:
    with _runners_lock:
        control = _controls.get(session_id)
        if control is None:
            control = _SessionControl()
            _controls[session_id] = control
        return control


def _event(db: Session, session_id: str, event_type: str, message: str = "", level: str = "info") -> None:
    from api.models import FYPEvent

    db.add(FYPEvent(session_id=session_id, event_type=event_type, message=message[:1000]))
    db.commit()
    # Mirror into the operational activity feed (best-effort, never raises).
    try:
        fyp_session = db.get(FYPSession, session_id)
        username = None
        if fyp_session is not None:
            acct = db.get(Account, fyp_session.account_id)
            username = acct.username if acct else None
        activity_log.record(
            source="fyp", level=level, account=username, ref=f"fyp:{session_id}",
            message=f"{event_type}: {message}".rstrip(": ")[:500] or event_type,
        )
    except Exception:
        log.debug("could not mirror FYP event to activity feed", exc_info=True)


def _transition(db: Session, session: FYPSession, target: str, message: str = "") -> None:
    old = session.status
    transition(session, target)
    session.updated_at = now_utc()
    if target in {"paused", "recovering", "failed", "blocked", "stopped", "completed"} or old != target:
        level = "error" if target in {"failed", "blocked"} else "success" if target == "completed" else "info"
        _event(db, session.id, "state", f"{old} -> {target}" + (f": {message}" if message else ""), level=level)
    db.add(session)
    db.commit()


def _set_error(db: Session, session: FYPSession, error: str) -> None:
    session.last_error = error[:1000]
    session.updated_at = now_utc()
    db.add(session)
    db.commit()


def _heartbeat(db: Session, session: FYPSession) -> None:
    session.heartbeat_at = now_utc()
    session.last_activity_at = session.heartbeat_at
    session.updated_at = session.heartbeat_at
    db.add(session)
    db.commit()


def _load_config(db: Session, session: FYPSession) -> FYPConfig:
    if session.config_id:
        config = db.get(FYPConfig, session.config_id)
        if config:
            return config
    return FYPConfig(name="default")


def _profile_wait_reason(profile: dict) -> str:
    """The worker's own reason for not being active yet, never a generic timeout."""
    if profile.get("error"):
        return str(profile["error"])
    if profile.get("dns_ready") is False:
        return "VPN tunnel is up but DNS is not ready (dns_ready=false)"
    if profile.get("vpn_status") and profile.get("vpn_status") != "connected":
        return f"VPN is still {profile['vpn_status']}"
    return f"last status: {profile.get('status') or 'not reported by the browser service'}"


def _wait_profile_active(account, timeout: float) -> dict:
    timeout = max(timeout, PROFILE_STARTUP_GRACE_SECONDS)
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = fyp_browser.profile_status(account) or {}
        if last.get("status") == "active":
            return last
        # Fail fast only on a real worker error; a status with no error is still bootstrapping.
        if last.get("status") == "closed" or (last.get("status") == "failed" and last.get("error")):
            raise BrowserOwnerError(f"browser profile unavailable: {last.get('error') or last.get('status')}")
        time.sleep(0.5)
    raise BrowserOwnerError(f"browser profile did not become active within {timeout:.0f}s: {_profile_wait_reason(last)}")


def _scroll_once(account, config: FYPConfig) -> dict:
    return fyp_browser.command(
        account,
        "scroll",
        payload={"amount": 400, "behavior": "instant"},
        timeout=max(10.0, config.load_timeout_seconds),
    )


def _ensure_browser(db: Session, account: Account, config: FYPConfig) -> dict:
    """Reuse an active/starting profile or open one with a signed session id."""
    profile = fyp_browser.profile_status(account)
    if profile and profile.get("status") in {"active", "starting"}:
        sid = profile.get("session_id")
        if sid and account.browser_session_id != sid:
            account.browser_session_id = sid
            db.add(account)
            db.commit()
        return profile
    if profile and profile.get("status") == "stopping":
        raise BrowserOwnerError("browser profile is still closing")
    sid = secrets.token_hex(16)
    account.browser_session_id = sid
    db.add(account)
    db.commit()
    result = fyp_browser.ensure_profile_open(account, session_id=sid)
    result_sid = result.get("session_id") if isinstance(result, dict) else None
    if result_sid and result_sid != sid:
        account.browser_session_id = result_sid
        db.add(account)
        db.commit()
    return result


def _recover_browser(db: Session, session: FYPSession, account: Account, target: str, config: FYPConfig) -> None:
    _transition(db, session, "recovering", "browser connection lost; reopening profile")
    _ensure_browser(db, account, config)
    _wait_profile_active(account, config.load_timeout_seconds)
    fyp_browser.command(account, "navigate", payload={"url": target}, timeout=config.load_timeout_seconds)
    if session.status == "recovering":
        _transition(db, session, "scrolling", "browser recovered")


def run_session(session_id: str, provider=None, browser=None) -> None:
    """Execute one FYP session state machine. Safe to call from a worker thread."""
    global fyp_browser
    if browser is not None:
        fyp_browser = browser
    provider = provider or get_vpn_provider()
    control = _control(session_id)
    control.pause.clear(); control.resume.clear(); control.stop.clear()
    started = time.monotonic()
    last_heartbeat = 0.0
    try:
        with Session(_api_db.engine) as db:
            session = db.get(FYPSession, session_id)
            if not session or session.status in TERMINAL_STATUSES:
                return
            account = db.get(Account, session.account_id)
            if not account:
                _set_error(db, session, "account no longer exists")
                _transition(db, session, "failed")
                return
            config = _load_config(db, session)
            target = fyp_browser.validate_target(session.target_url)
            staging = fyp_browser.is_staging_target(target)

            if session.status == "queued":
                _transition(db, session, "validating")
            if session.status == "validating":
                if not staging and not account.has_valid_session:
                    _set_error(db, session, "account has no valid TikTok session")
                    _transition(db, session, "blocked", "valid TikTok session required")
                    return
                if staging or getattr(account, "vpn_config_id", None):
                    _transition(db, session, "starting_browser")
                else:
                    _transition(db, session, "checking_vpn")
            if session.status == "checking_vpn":
                try:
                    vpn = require_vpn_ready(provider, account.id)
                except VPNVerificationError as exc:
                    _set_error(db, session, str(exc))
                    _transition(db, session, "blocked", "VPN verification failed")
                    return
                session.vpn_worker_id = vpn.worker_id
                _event(db, session.id, "vpn", f"verified worker={vpn.worker_id} exit={vpn.exit_ip}")
                db.add(session); db.commit()
                _transition(db, session, "starting_browser")
            if session.status == "starting_browser":
                _transition(db, session, "opening_fyp", "ensuring persistent profile")
            if session.status in {"opening_fyp", "recovering"}:
                _ensure_browser(db, account, config)
                profile = _wait_profile_active(account, config.load_timeout_seconds)
                if profile.get("status") != "active":
                    raise BrowserOwnerError("persistent profile is not active")
                if not staging:
                    try:
                        vpn = require_vpn_ready(provider, account.id)
                    except VPNVerificationError as exc:
                        _set_error(db, session, str(exc))
                        _transition(db, session, "blocked", "VPN verification failed")
                        return
                    session.vpn_worker_id = vpn.worker_id
                    _event(db, session.id, "vpn", f"verified worker={vpn.worker_id} exit={vpn.exit_ip}")
                    db.add(session); db.commit()
                fyp_browser.command(account, "navigate", payload={"url": target}, timeout=config.load_timeout_seconds)
                _transition(db, session, "scrolling", f"opened {target}")
                session.started_at = session.started_at or now_utc()
                db.add(session); db.commit()

            # Scrolling loop.
            recovery_attempts = 0
            while session.status in {"scrolling", "paused"} and not control.stop.is_set():
                now = time.monotonic()
                if now - started >= config.duration_seconds:
                    _transition(db, session, "completed", "duration reached")
                    break
                if session.videos_encountered >= config.max_videos:
                    _transition(db, session, "completed", "video limit reached")
                    break
                if now - last_heartbeat >= HEARTBEAT_SECONDS:
                    _heartbeat(db, session)
                    last_heartbeat = now
                if control.pause.is_set() and session.status == "scrolling":
                    control.pause.clear()
                    _transition(db, session, "paused")
                    _event(db, session.id, "control", "paused")
                if session.status == "paused":
                    # Wait for resume/stop without scrolling.
                    control.resume.wait(timeout=0.5)
                    if control.stop.is_set():
                        break
                    if control.resume.is_set():
                        control.resume.clear()
                        _transition(db, session, "scrolling")
                        _event(db, session.id, "control", "resumed")
                    continue
                try:
                    result = _scroll_once(account, config)
                    session.scrolls = int(result.get("scroll_count") or session.scrolls)
                    session.videos_encountered = int(result.get("videos_encountered") or session.videos_encountered)
                    session.last_activity_at = now_utc()
                    session.heartbeat_at = session.last_activity_at
                    db.add(session); db.commit()
                except BrowserOwnerError as exc:
                    if recovery_attempts < config.recovery_attempts and session.status in {"scrolling", "paused"}:
                        recovery_attempts += 1
                        _recover_browser(db, session, account, target, config)
                        continue
                    _set_error(db, session, str(exc))
                    _transition(db, session, "failed", "browser command failed")
                    break
                # Sleep in small slices so pause/stop are responsive.
                deadline = time.monotonic() + config.scroll_interval_ms / 1000.0
                while time.monotonic() < deadline and not control.stop.is_set():
                    if control.pause.is_set():
                        break
                    time.sleep(0.2)

            if control.stop.is_set() and session.status not in TERMINAL_STATUSES:
                _transition(db, session, "stopping", "stop requested")
                _transition(db, session, "stopped", "stopped by user")
            elif session.status in {"scrolling", "paused"}:
                _transition(db, session, "completed", "session ended")
            session.ended_at = session.ended_at or now_utc()
            session.updated_at = now_utc()
            db.add(session); db.commit()
    except Exception as exc:  # pragma: no cover - defensive
        log.exception("FYP session %s crashed", session_id)
        try:
            with Session(_api_db.engine) as db:
                session = db.get(FYPSession, session_id)
                if session and session.status not in TERMINAL_STATUSES:
                    _set_error(db, session, f"worker error: {exc}")
                    _transition(db, session, "failed")
        except Exception:
            log.exception("could not mark FYP session %s failed", session_id)
    finally:
        with _runners_lock:
            _controls.pop(session_id, None)


def _spawn_runner(session_id: str) -> None:
    thread = threading.Thread(target=run_session, args=(session_id,), daemon=True, name=f"fyp-{session_id}")
    with _runners_lock:
        _runners[session_id] = thread
    thread.start()


def reconcile_once() -> int:
    """Start runners for queued/active sessions that do not have one. Returns count started."""
    started = 0
    with Session(_api_db.engine) as db:
        rows = db.exec(select(FYPSession).where(FYPSession.status.in_(ACTIVE_STATUSES))).all()
        ids = [row.id for row in rows]
    with _runners_lock:
        missing = [sid for sid in ids if sid not in _runners or not _runners[sid].is_alive()]
    for sid in missing:
        _spawn_runner(sid)
        started += 1
    return started


def request_action(session_id: str, action: str) -> bool:
    control = _control(session_id)
    if action == "pause":
        control.pause.set(); return True
    if action == "resume":
        control.resume.set(); return True
    if action == "stop":
        control.stop.set(); return True
    return False


def loop() -> None:  # pragma: no cover - service entrypoint
    log.info("FYP worker starting")
    while not _stop_event.is_set():
        activity_log.heartbeat("fyp-worker")
        try:
            reconcile_once()
        except Exception:
            log.exception("FYP reconcile failed")
        _stop_event.wait(POLL_SECONDS)


def start_worker() -> threading.Thread:
    thread = threading.Thread(target=loop, daemon=True, name="fyp-worker")
    thread.start()
    return thread


def shutdown() -> None:
    _stop_event.set()
    with _runners_lock:
        for control in _controls.values():
            control.stop.set()
