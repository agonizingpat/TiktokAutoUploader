"""SQLModel ORM tables. Also serve as the source of truth for the DB schema
that is exposed through OpenAPI (via response_model in the routers).
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlmodel import Field, SQLModel

from api.db import now_utc


# ---------- accounts ---------------------------------------------------------

class Account(SQLModel, table=True):
    __tablename__ = "accounts"

    id: Optional[int] = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True, max_length=128)
    display_name: Optional[str] = Field(default=None, max_length=128)
    # Account sessions live in the shared AutoTok JSON account store.
    cookie_path: str = Field(default="")
    has_valid_session: bool = Field(default=True)
    # Active noVNC persistent-browser session, used to reject stale cookie callbacks.
    browser_session_id: Optional[str] = Field(default=None, max_length=32)
    # Proton WireGuard config assigned to this browser profile; publishing never uses it.
    vpn_config_id: Optional[str] = Field(default=None, max_length=32)
    # Last state the VPN manager reported for this profile's worker (exit IP proves Proton egress).
    vpn_ip: str = Field(default="", max_length=64)
    vpn_status: str = Field(default="", max_length=20)
    vpn_error: str = Field(default="", max_length=500)
    vpn_checked_at: Optional[datetime] = Field(default=None)
    # Which site this profile logs into: "tiktok" or "instagram".
    platform: str = Field(default="tiktok", max_length=16)
    # Optional tag/surname given at import time, shown next to the username.
    surname: str = Field(default="", max_length=80)
    # Real-browser login verification (ZIP import / re-verify). Empty = never checked.
    login_status: str = Field(default="", max_length=40)
    login_detail: str = Field(default="", max_length=500)
    login_identity: str = Field(default="", max_length=128)
    login_checked_at: Optional[datetime] = Field(default=None)
    # TikTok user id the imported sessionid belongs to (from multi_sids), if provable.
    expected_uid: str = Field(default="", max_length=32)
    # sha256(sessionid) of the imported session; used to refuse duplicate imports.
    session_fingerprint: str = Field(default="", max_length=64, index=True)
    import_source: str = Field(default="", max_length=300)
    created_at: datetime = Field(default_factory=now_utc)
    updated_at: datetime = Field(default_factory=now_utc)
    last_used_at: Optional[datetime] = Field(default=None)


# ---------- scheduled uploads -----------------------------------------------

class ScheduledUpload(SQLModel, table=True):
    __tablename__ = "scheduled_uploads"

    id: Optional[int] = Field(default=None, primary_key=True)
    account_id: int = Field(foreign_key="accounts.id", index=True)

    # 'local' = source_ref is an absolute file path on the shared volume.
    # 'youtube' = source_ref is a YouTube URL that the worker will resolve
    # via yt-dlp at run time.
    source_type: str = Field(max_length=16)
    source_ref: str
    title: str = Field(max_length=2200)

    # Mirror of CLI upload flags so the worker can call upload_video with the
    # same signature. Stored as a JSON string for schema simplicity.
    options_json: str = Field(default="{}")

    scheduled_for: datetime = Field(index=True)

    # pending → running → succeeded|failed|cancelled
    status: str = Field(default="pending", index=True, max_length=16)

    result_text: Optional[str] = Field(default=None)
    # Set when a failed job may still have been posted (the publish request was cut off, or the
    # scheduler stopped mid-upload). Retrying it needs an explicit confirmation.
    publish_uncertain: bool = Field(default=False)
    attempts: int = Field(default=0)
    heartbeat_at: Optional[datetime] = Field(default=None)

    created_at: datetime = Field(default_factory=now_utc)
    updated_at: datetime = Field(default_factory=now_utc)


# ---------- noVNC login sessions --------------------------------------------

class LoginSession(SQLModel, table=True):
    __tablename__ = "login_sessions"

    id: str = Field(primary_key=True, max_length=64)  # uuid
    username: str = Field(index=True, max_length=128)
    # pending → active → completed|failed|expired
    status: str = Field(default="pending", max_length=16)
    vnc_url: Optional[str] = Field(default=None)
    error: Optional[str] = Field(default=None)

    started_at: datetime = Field(default_factory=now_utc)
    completed_at: Optional[datetime] = Field(default=None)


# ---------- FYP session management -----------------------------------------

class FYPConfig(SQLModel, table=True):
    __tablename__ = "fyp_configs"

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(max_length=80, index=True)
    duration_seconds: int = Field(default=900, ge=30, le=86400)
    max_videos: int = Field(default=100, ge=1, le=10000)
    load_timeout_seconds: int = Field(default=30, ge=5, le=180)
    recovery_attempts: int = Field(default=2, ge=0, le=10)
    scroll_interval_ms: int = Field(default=2500, ge=250, le=60000)
    target_url: str = Field(default="", max_length=500)
    created_at: datetime = Field(default_factory=now_utc)
    updated_at: datetime = Field(default_factory=now_utc)


class FYPSession(SQLModel, table=True):
    __tablename__ = "fyp_sessions"

    id: str = Field(primary_key=True, max_length=32)
    account_id: int = Field(foreign_key="accounts.id", index=True)
    config_id: Optional[int] = Field(default=None, foreign_key="fyp_configs.id")
    status: str = Field(default="queued", index=True, max_length=24)
    target_url: str = Field(default="", max_length=500)
    started_at: Optional[datetime] = Field(default=None)
    ended_at: Optional[datetime] = Field(default=None)
    videos_encountered: int = Field(default=0, ge=0)
    scrolls: int = Field(default=0, ge=0)
    last_activity_at: Optional[datetime] = Field(default=None)
    heartbeat_at: Optional[datetime] = Field(default=None)
    worker_id: Optional[str] = Field(default=None, max_length=128)
    last_error: Optional[str] = Field(default=None, max_length=1000)
    vpn_worker_id: Optional[str] = Field(default=None, max_length=128)
    idempotency_key: Optional[str] = Field(default=None, index=True, max_length=128)
    created_at: datetime = Field(default_factory=now_utc)
    updated_at: datetime = Field(default_factory=now_utc)


class FYPEvent(SQLModel, table=True):
    __tablename__ = "fyp_events"

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="fyp_sessions.id", index=True, max_length=32)
    event_type: str = Field(max_length=40, index=True)
    message: str = Field(default="", max_length=1000)
    created_at: datetime = Field(default_factory=now_utc, index=True)
