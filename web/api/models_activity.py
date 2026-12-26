"""Persistent operational activity log + worker heartbeats.

Backs the "Thought" dashboard page: a read-only view of what AutoTok is doing
right now. Rows are written best-effort by the API routers and the scheduler /
FYP workers; they must never contain credentials, cookies, session tokens or
proxy URLs (which can embed passwords).
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlmodel import Field, SQLModel

from api.db import now_utc


class ActivityEvent(SQLModel, table=True):
    __tablename__ = "activity_events"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=now_utc, index=True)
    # upload | schedule | video_link | fyp | login | browser | worker | system
    source: str = Field(max_length=24, index=True)
    # info | success | warning | error
    level: str = Field(default="info", max_length=12, index=True)
    # TikTok username when the event belongs to an account. Never secrets.
    account: Optional[str] = Field(default=None, max_length=128, index=True)
    # Optional pointer back to the owning row, e.g. "schedule:12", "fyp:ab12".
    ref: Optional[str] = Field(default=None, max_length=64)
    message: str = Field(default="", max_length=500)


class ServiceHeartbeat(SQLModel, table=True):
    __tablename__ = "service_heartbeats"

    name: str = Field(primary_key=True, max_length=32)
    last_seen: datetime = Field(default_factory=now_utc, index=True)
    detail: str = Field(default="", max_length=200)
