"""Account groups (Multilogin-style folders) used to pick many accounts at once."""
from datetime import datetime
from typing import Optional

from sqlmodel import Field, SQLModel

from api.db import now_utc


class AccountGroup(SQLModel, table=True):
    __tablename__ = "account_groups"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(max_length=80, index=True, unique=True)
    color: str = Field(default="#8b5cf6", max_length=16)
    notes: str = Field(default="", max_length=500)
    created_at: datetime = Field(default_factory=now_utc)
    updated_at: datetime = Field(default_factory=now_utc)


class AccountGroupMember(SQLModel, table=True):
    # Plain integer columns (no FK) so deleting an account never fails on a
    # leftover membership row; stale ids are filtered out when read.
    __tablename__ = "account_group_members"
    group_id: int = Field(primary_key=True)
    account_id: int = Field(primary_key=True, index=True)
