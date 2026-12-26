"""Best-effort operational activity logging shared by the API and scheduler.

Every helper opens its own short-lived session on the shared engine, so callers
never have to thread a Session through and a logging failure can never break
the operation being logged. Messages must never contain credentials, cookies,
session tokens or proxy URLs (which can embed passwords).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Optional

from sqlmodel import Session

import api.db as _api_db
from api.db import now_utc
from api.models_activity import ActivityEvent, ServiceHeartbeat

log = logging.getLogger("activity")

SOURCES = ("upload", "schedule", "video_link", "fyp", "login", "browser", "worker", "system")
LEVELS = ("info", "success", "warning", "error")

# The FYP worker polls every second and the scheduler every ~30s; a floor keeps
# the heartbeat table small without hiding a real outage (status goes stale
# after ~90s without a beat).
_HEARTBEAT_MIN_INTERVAL = 15.0
_last_heartbeat: dict[str, float] = {}
_heartbeat_lock = threading.Lock()

# Activity history is a live feed, not an archive: prune once an hour per
# process so the table cannot grow without bound.
_RETENTION_DAYS = 30
_pruned_at = 0.0
_prune_lock = threading.Lock()


# Defense in depth: upstream error strings (httpx, autotok, the browser
# owner) can embed proxy URLs of the form scheme://user:pass@host. Strip the
# userinfo before anything reaches the feed.
_URL_USERINFO = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")


def _sanitize(text: str) -> str:
    return _URL_USERINFO.sub(r"\1***@", text or "")


def record(
    *,
    source: str,
    level: str = "info",
    message: str,
    account: Optional[str] = None,
    ref: Optional[str] = None,
) -> None:
    """Append one activity event. Never raises."""
    if source not in SOURCES:
        source = "system"
    if level not in LEVELS:
        level = "info"
    try:
        with Session(_api_db.engine) as s:
            s.add(ActivityEvent(
                source=source,
                level=level,
                account=(account or "")[:128] or None,
                ref=(ref or "")[:64] or None,
                message=_sanitize(message)[:500],
            ))
            s.commit()
    except Exception:
        log.debug("activity record failed", exc_info=True)


def heartbeat(name: str, detail: str = "", min_interval: float = _HEARTBEAT_MIN_INTERVAL) -> None:
    """Upsert a worker heartbeat, throttled per service name. Never raises."""
    now = time.monotonic()
    with _heartbeat_lock:
        if now - _last_heartbeat.get(name, 0.0) < min_interval:
            return
        _last_heartbeat[name] = now
    try:
        with Session(_api_db.engine) as s:
            row = s.get(ServiceHeartbeat, name)
            if row is None:
                s.add(ServiceHeartbeat(name=name, last_seen=now_utc(), detail=detail[:200]))
            else:
                row.last_seen = now_utc()
                row.detail = detail[:200]
                s.add(row)
            s.commit()
            _maybe_prune(s)
    except Exception:
        log.debug("heartbeat write failed", exc_info=True)


def _maybe_prune(s: Session) -> None:
    global _pruned_at
    now = time.monotonic()
    with _prune_lock:
        if now - _pruned_at < 3600:
            return
        _pruned_at = now
    from datetime import timedelta

    from sqlalchemy import delete

    cutoff = now_utc() - timedelta(days=_RETENTION_DAYS)
    s.exec(delete(ActivityEvent).where(ActivityEvent.created_at < cutoff))
    s.commit()
