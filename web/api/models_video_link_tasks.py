"""Scheduled per-account TikTok save-and-share-link tasks."""
from datetime import datetime
from typing import Optional
from sqlmodel import Field, SQLModel
from api.db import now_utc


class VideoLinkTask(SQLModel, table=True):
    __tablename__ = "video_link_tasks"
    id: Optional[int] = Field(default=None, primary_key=True)
    account_id: int = Field(foreign_key="accounts.id", index=True)
    video_url: str = Field(max_length=2048)
    action_type: str = Field(default="save_and_copy", max_length=24)
    # Tasks created together by one campaign (repeat N times every X minutes).
    campaign_id: Optional[str] = Field(default=None, max_length=32)
    campaign_step: Optional[int] = Field(default=None)
    campaign_total: Optional[int] = Field(default=None)
    scheduled_for: datetime = Field(index=True)
    # scheduled -> running -> succeeded | failed | cancelled
    status: str = Field(default="scheduled", index=True, max_length=16)
    copied_url: Optional[str] = Field(default=None, max_length=2048)
    result_text: Optional[str] = Field(default=None, max_length=1000)
    attempts: int = Field(default=0)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=now_utc)
    updated_at: datetime = Field(default_factory=now_utc)
