"""Operational activity feed + live status for the "Thought" dashboard page.

Read-only aggregation over the shared SQLite database: the persistent
``activity_events`` log, worker ``service_heartbeats``, and the live state of
scheduled uploads, video-link tasks, FYP sessions and login sessions. Nothing
here mutates state; secrets (cookies, tokens, proxy credentials) are never
stored in or returned by these endpoints.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Query
from sqlmodel import Session, func, select

from api.db import get_session, now_utc
from api.models import Account, FYPConfig, FYPSession, LoginSession, ScheduledUpload
from api.models_activity import ActivityEvent, ServiceHeartbeat
from api.models_video_link_tasks import VideoLinkTask
from api.services.fyp.state import ACTIVE_STATUSES as FYP_ACTIVE_STATUSES
from api.services.fyp.state import TERMINAL_STATUSES as FYP_TERMINAL_STATUSES

router = APIRouter(prefix="/api/activity", tags=["activity"])

# The scheduler polls every ~30s and the FYP worker every ~1s (heartbeats are
# throttled to one write per 15s). 90s without a beat means the writer is down
# or the database is unreachable.
HEARTBEAT_STALE_SECONDS = 90.0
# A 'running' upload whose heartbeat is older than the scheduler's own stale
# threshold (5 min) is about to be reclaimed as failed.
UPLOAD_STALE_SECONDS = 330.0
SERVICE_TIMEOUT = 2.0


def _age_seconds(ts: Optional[datetime]) -> Optional[float]:
    """Seconds since ``ts``. SQLite returns naive datetimes; treat them as UTC."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - ts).total_seconds())


def _service_state(name: str, row: Optional[ServiceHeartbeat]) -> dict:
    age = _age_seconds(row.last_seen) if row else None
    if row is None:
        status = "unknown"
    elif age is not None and age <= HEARTBEAT_STALE_SECONDS:
        status = "running"
    else:
        status = "stale"
    return {
        "name": name,
        "status": status,
        "last_seen": row.last_seen if row else None,
        "age_seconds": round(age, 1) if age is not None else None,
        "detail": row.detail if row else "",
    }


def _event_read(e: ActivityEvent) -> dict:
    return {
        "id": e.id,
        "created_at": e.created_at,
        "source": e.source,
        "level": e.level,
        "account": e.account,
        "ref": e.ref,
        "message": e.message,
    }


def _http_service(name: str, url: str) -> dict:
    """Best-effort liveness probe for a container-internal health endpoint."""
    try:
        r = httpx.get(url, timeout=SERVICE_TIMEOUT)
        ok = r.status_code < 500
    except Exception:
        ok = False
    return {"name": name, "status": "running" if ok else "down", "last_seen": None,
            "age_seconds": None, "detail": "" if ok else "health check failed"}


@router.get("/events")
def list_events(
    limit: int = Query(100, ge=1, le=200),
    before_id: Optional[int] = Query(default=None, ge=1),
    source: Optional[str] = Query(default=None, max_length=24),
    level: Optional[str] = Query(default=None, max_length=12),
    session: Session = Depends(get_session),
):
    stmt = select(ActivityEvent).order_by(ActivityEvent.id.desc()).limit(limit)
    if before_id is not None:
        stmt = stmt.where(ActivityEvent.id < before_id)
    if source:
        stmt = stmt.where(ActivityEvent.source == source)
    if level:
        stmt = stmt.where(ActivityEvent.level == level)
    rows = session.exec(stmt).all()
    return {"events": [_event_read(e) for e in reversed(rows)]}


@router.get("/status")
def status(session: Session = Depends(get_session)):
    now = now_utc()

    # ---- worker heartbeats -------------------------------------------------
    beats = {b.name: b for b in session.exec(select(ServiceHeartbeat)).all()}
    services = [
        # The API is answering this very request.
        {"name": "api", "status": "running", "last_seen": now,
         "age_seconds": 0.0, "detail": ""},
        _service_state("scheduler", beats.get("scheduler")),
        _service_state("fyp-worker", beats.get("fyp-worker")),
        _http_service("novnc", f"{os.getenv('NOVNC_CONTROL_URL', 'http://novnc:7900')}/health"),
        _http_service("vpn-manager", f"{os.getenv('VPN_MANAGER_URL', 'http://vpn-manager:7901')}/health"),
    ]

    # ---- live work ---------------------------------------------------------
    accounts = {a.id: a for a in session.exec(select(Account)).all()}

    running_uploads = session.exec(
        select(ScheduledUpload)
        .where(ScheduledUpload.status == "running")
        .order_by(ScheduledUpload.updated_at)
    ).all()
    uploads = []
    for u in running_uploads:
        acct = accounts.get(u.account_id)
        hb_age = _age_seconds(u.heartbeat_at)
        uploads.append({
            "id": u.id,
            "account_id": u.account_id,
            "username": acct.username if acct else None,
            "title": u.title,
            "source_type": u.source_type,
            "attempts": u.attempts,
            "scheduled_for": u.scheduled_for,
            "heartbeat_age_seconds": round(hb_age, 1) if hb_age is not None else None,
            "stale": hb_age is None or hb_age > UPLOAD_STALE_SECONDS,
            "updated_at": u.updated_at,
        })

    pending_uploads = session.exec(
        select(func.count()).select_from(ScheduledUpload).where(ScheduledUpload.status == "pending")
    ).one()
    next_upload = session.exec(
        select(ScheduledUpload)
        .where(ScheduledUpload.status == "pending")
        .order_by(ScheduledUpload.scheduled_for)
        .limit(1)
    ).first()

    link_rows = session.exec(
        select(VideoLinkTask, Account.username)
        .join(Account, Account.id == VideoLinkTask.account_id)
        .where(VideoLinkTask.status.in_(["scheduled", "running"]))
        .order_by(VideoLinkTask.scheduled_for)
    ).all()
    link_tasks = [
        {
            "id": t.id, "account_id": t.account_id, "username": username,
            "status": t.status, "action_type": t.action_type,
            "scheduled_for": t.scheduled_for, "attempts": t.attempts,
            "updated_at": t.updated_at,
        }
        for t, username in link_rows
    ]

    fyp_rows = session.exec(
        select(FYPSession, Account.username, FYPConfig)
        .join(Account, Account.id == FYPSession.account_id)
        .outerjoin(FYPConfig, FYPConfig.id == FYPSession.config_id)
        .where(FYPSession.status.in_(FYP_ACTIVE_STATUSES))
        .order_by(FYPSession.created_at)
    ).all()
    fyp_sessions = []
    for s, username, config in fyp_rows:
        fyp_sessions.append({
            "id": s.id, "account_id": s.account_id, "username": username,
            "status": s.status,
            "started_at": s.started_at, "last_activity_at": s.last_activity_at,
            "scrolls": s.scrolls, "videos_encountered": s.videos_encountered,
            "duration_seconds": config.duration_seconds if config else None,
            "max_videos": config.max_videos if config else None,
            "last_error": s.last_error,
            "heartbeat_age_seconds": _age_seconds(s.heartbeat_at),
        })

    logins = session.exec(
        select(LoginSession)
        .where(LoginSession.status.in_(["pending", "active"]))
        .order_by(LoginSession.started_at)
    ).all()

    # ---- outcomes ----------------------------------------------------------
    last_success = session.exec(
        select(ActivityEvent)
        .where(ActivityEvent.level == "success")
        .order_by(ActivityEvent.id.desc())
        .limit(1)
    ).first()
    recent_errors = session.exec(
        select(ActivityEvent)
        .where(ActivityEvent.level == "error")
        .order_by(ActivityEvent.id.desc())
        .limit(10)
    ).all()

    failed_uploads = session.exec(
        select(func.count()).select_from(ScheduledUpload).where(ScheduledUpload.status == "failed")
    ).one()
    failed_links = session.exec(
        select(func.count()).select_from(VideoLinkTask).where(VideoLinkTask.status == "failed")
    ).one()
    failed_fyp = session.exec(
        select(func.count()).select_from(FYPSession).where(FYPSession.status.in_(FYP_TERMINAL_STATUSES - {"completed", "stopped"}))
    ).one()

    return {
        "now": now,
        "services": services,
        "current": {
            "uploads": uploads,
            "video_link_tasks": link_tasks,
            "fyp_sessions": fyp_sessions,
            "logins": [
                {"id": l.id, "username": l.username, "status": l.status,
                 "started_at": l.started_at}
                for l in logins
            ],
        },
        "queue": {
            "uploads_pending": pending_uploads,
            "uploads_running": len(uploads),
            "next_upload_at": next_upload.scheduled_for if next_upload else None,
            "video_link_active": len(link_tasks),
            "fyp_active": len(fyp_sessions),
            "failed_total": failed_uploads + failed_links + failed_fyp,
        },
        "last_success": _event_read(last_success) if last_success else None,
        "recent_errors": [_event_read(e) for e in reversed(recent_errors)],
    }
