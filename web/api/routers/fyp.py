"""FYP session/config API backed by the existing account and noVNC profile owner."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select

from api.db import now_utc, get_session
from api.models import Account, FYPConfig, FYPEvent, FYPSession
from api.services import activity as activity_log
from api.services.fyp import browser as fyp_browser
from api.services.fyp import worker as fyp_worker
from api.services.fyp.state import ACTIVE_STATUSES, TERMINAL_STATUSES

router = APIRouter(prefix="/api/fyp", tags=["fyp"])

DEFAULT_TARGET = "http://127.0.0.1:7900/staging/fyp"


class ConfigIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    duration_seconds: int = Field(default=900, ge=30, le=86400)
    max_videos: int = Field(default=100, ge=1, le=10000)
    load_timeout_seconds: int = Field(default=30, ge=5, le=180)
    recovery_attempts: int = Field(default=2, ge=0, le=10)
    scroll_interval_ms: int = Field(default=2500, ge=250, le=60000)
    target_url: str = Field(default=DEFAULT_TARGET, max_length=500)


class SessionIn(BaseModel):
    account_id: int
    config_id: Optional[int] = None
    target_url: Optional[str] = Field(default=None, max_length=500)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)


def _config_read(c: FYPConfig) -> dict:
    return {
        "id": c.id, "name": c.name, "duration_seconds": c.duration_seconds,
        "max_videos": c.max_videos, "load_timeout_seconds": c.load_timeout_seconds,
        "recovery_attempts": c.recovery_attempts, "scroll_interval_ms": c.scroll_interval_ms,
        "target_url": getattr(c, "target_url", DEFAULT_TARGET),
        "created_at": c.created_at, "updated_at": c.updated_at,
    }


def _session_read(s: FYPSession, account: Optional[Account] = None) -> dict:
    return {
        "id": s.id, "account_id": s.account_id,
        "username": account.username if account else None,
        "account_display_name": account.display_name if account else None,
        "config_id": s.config_id, "status": s.status, "target_url": s.target_url,
        "started_at": s.started_at, "ended_at": s.ended_at,
        "videos_encountered": s.videos_encountered, "scrolls": s.scrolls,
        "last_activity_at": s.last_activity_at, "last_error": s.last_error,
        "vpn_worker_id": s.vpn_worker_id, "idempotency_key": s.idempotency_key,
        "created_at": s.created_at, "updated_at": s.updated_at,
    }


def _resolve_target(config: Optional[FYPConfig], override: Optional[str]) -> str:
    target = override or (getattr(config, "target_url", None) if config else None) or DEFAULT_TARGET
    return fyp_browser.validate_target(target)


def _get_config(db: Session, config_id: Optional[int]) -> Optional[FYPConfig]:
    return db.get(FYPConfig, config_id) if config_id else None


def _active_session(db: Session, account_id: int) -> Optional[FYPSession]:
    return db.exec(
        select(FYPSession).where(FYPSession.account_id == account_id, FYPSession.status.in_(ACTIVE_STATUSES))
    ).first()


@router.get("/config")
def list_configs(db: Session = Depends(get_session)):
    return {"configs": [_config_read(c) for c in db.exec(select(FYPConfig).order_by(FYPConfig.created_at.desc())).all()]}


@router.post("/config", status_code=201)
def create_config(body: ConfigIn, db: Session = Depends(get_session)):
    config = FYPConfig(**body.model_dump())
    config.updated_at = now_utc()
    db.add(config); db.commit(); db.refresh(config)
    return _config_read(config)


@router.patch("/config/{config_id}")
def update_config(config_id: int, body: ConfigIn, db: Session = Depends(get_session)):
    config = db.get(FYPConfig, config_id)
    if not config: raise HTTPException(404, "config not found")
    for k, v in body.model_dump().items(): setattr(config, k, v)
    config.updated_at = now_utc(); db.add(config); db.commit(); db.refresh(config)
    return _config_read(config)


@router.delete("/config/{config_id}", status_code=204)
def delete_config(config_id: int, db: Session = Depends(get_session)):
    config = db.get(FYPConfig, config_id)
    if not config: raise HTTPException(404, "config not found")
    if db.exec(select(FYPSession).where(FYPSession.config_id == config_id)).first():
        raise HTTPException(409, "config is referenced by sessions")
    db.delete(config); db.commit()


@router.get("/overview")
def overview(db: Session = Depends(get_session)):
    configs = db.exec(select(FYPConfig).order_by(FYPConfig.created_at.desc())).all()
    sessions = db.exec(select(FYPSession).order_by(FYPSession.created_at.desc()).limit(50)).all()
    accounts = {a.id: a for a in db.exec(select(Account)).all()}
    counts = {status: db.exec(select(func.count()).select_from(FYPSession).where(FYPSession.status == status)).one() for status in sorted(TERMINAL_STATUSES | ACTIVE_STATUSES)}
    return {
        "configs": [_config_read(c) for c in configs],
        "sessions": [_session_read(s, accounts.get(s.account_id)) for s in sessions],
        "accounts": [{"id": a.id, "username": a.username, "display_name": a.display_name, "has_valid_session": a.has_valid_session,
                      "platform": getattr(a, "platform", "tiktok") or "tiktok", "surname": getattr(a, "surname", "") or ""}
                     for a in accounts.values()],
        "summary": counts,
        "execution": {"backend": "api", "browser_owner": "novnc", "worker": "background"},
    }


@router.get("/sessions")
def list_sessions(account_id: Optional[int] = None, status: Optional[str] = None, limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_session)):
    stmt = select(FYPSession).order_by(FYPSession.created_at.desc()).limit(limit)
    if account_id is not None: stmt = stmt.where(FYPSession.account_id == account_id)
    if status: stmt = stmt.where(FYPSession.status == status)
    rows = db.exec(stmt).all(); accounts = {a.id: a for a in db.exec(select(Account)).all()}
    return {"sessions": [_session_read(s, accounts.get(s.account_id)) for s in rows]}


@router.get("/sessions/{session_id}")
def get_session_detail(session_id: str, db: Session = Depends(get_session)):
    session = db.get(FYPSession, session_id)
    if not session: raise HTTPException(404, "session not found")
    account = db.get(Account, session.account_id)
    events = db.exec(select(FYPEvent).where(FYPEvent.session_id == session_id).order_by(FYPEvent.created_at.desc()).limit(100)).all()
    return {"session": _session_read(session, account), "events": [{"id": e.id, "event_type": e.event_type, "message": e.message, "created_at": e.created_at} for e in reversed(events)]}


@router.post("/sessions", status_code=201)
def create_session(body: SessionIn, db: Session = Depends(get_session)):
    account = db.get(Account, body.account_id)
    if not account: raise HTTPException(404, "account not found")
    if body.idempotency_key:
        existing = db.exec(select(FYPSession).where(FYPSession.idempotency_key == body.idempotency_key)).first()
        if existing: return {"session": _session_read(existing, account), "idempotent_replay": True}
    active = _active_session(db, account.id)
    if active: raise HTTPException(409, f"account already has active FYP session {active.id}")
    config = _get_config(db, body.config_id)
    target = _resolve_target(config, body.target_url)
    session = FYPSession(
        id=__import__("secrets").token_hex(16), account_id=account.id, config_id=config.id if config else None,
        status="queued", target_url=target, idempotency_key=body.idempotency_key,
        last_activity_at=now_utc(),
    )
    db.add(session); db.commit(); db.refresh(session)
    activity_log.record(source="fyp", level="info", account=account.username,
                        ref=f"fyp:{session.id}", message=f"FYP session queued (target {target})")
    fyp_worker.reconcile_once()
    return {"session": _session_read(session, account), "execution_started": True, "idempotent_replay": False}


@router.post("/sessions/bulk", status_code=201)
def create_sessions_bulk(body: dict, db: Session = Depends(get_session)):
    account_ids = body.get("account_ids") or []
    config_id = body.get("config_id")
    target_url = body.get("target_url")
    idempotency_key = body.get("idempotency_key")
    if not isinstance(account_ids, list) or not account_ids:
        raise HTTPException(422, "account_ids must be a non-empty list")
    config = _get_config(db, config_id)
    target = _resolve_target(config, target_url)
    created, existing, failed = [], [], []
    if len(account_ids) > 50:
        raise HTTPException(422, "at most 50 accounts per bulk start")
    for account_id in account_ids:
        account = db.get(Account, int(account_id))
        if not account:
            failed.append({"account_id": account_id, "reason": "account not found"}); continue
        name = account.display_name or account.username
        if (getattr(account, "platform", "tiktok") or "tiktok") == "instagram":
            failed.append({"account_id": account.id, "username": name, "reason": "Instagram profile; FYP is TikTok only"}); continue
        key = f"{idempotency_key}:{account_id}" if idempotency_key else None
        if key:
            old = db.exec(select(FYPSession).where(FYPSession.idempotency_key == key)).first()
            if old:
                existing.append(_session_read(old, account)); continue
        if _active_session(db, account.id):
            failed.append({"account_id": account.id, "username": name, "reason": "already scrolling (active session exists)"}); continue
        session = FYPSession(id=__import__("secrets").token_hex(16), account_id=account.id, config_id=config.id if config else None, status="queued", target_url=target, idempotency_key=key, last_activity_at=now_utc())
        db.add(session); db.commit(); db.refresh(session)
        created.append(_session_read(session, account))
    if created:
        activity_log.record(source="fyp", level="info",
                            message=f"{len(created)} FYP session(s) queued in bulk")
        fyp_worker.reconcile_once()
    return {"created": created, "existing": existing, "failed": failed}


@router.post("/sessions/{session_id}/{action}")
def session_action(session_id: str, action: Literal["pause", "resume", "stop"], db: Session = Depends(get_session)):
    session = db.get(FYPSession, session_id)
    if not session: raise HTTPException(404, "session not found")
    if session.status in TERMINAL_STATUSES: raise HTTPException(409, f"session is {session.status}")
    ok = fyp_worker.request_action(session_id, action)
    if not ok: raise HTTPException(409, "session is not controlled by the worker")
    acct = db.get(Account, session.account_id)
    activity_log.record(source="fyp", level="info", account=acct.username if acct else None,
                        ref=f"fyp:{session_id}", message=f"FYP session {action} requested")
    return {"session": _session_read(session, acct), "action": action, "accepted": True}
