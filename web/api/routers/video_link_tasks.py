"""API for background TikTok Favorites + Share/Copy-link jobs."""
from datetime import datetime, timezone
import re
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlmodel import Session, select

from api.db import get_session, now_utc
from api.models import Account
from api.models_video_link_tasks import VideoLinkTask
from api.services import activity as activity_log

router = APIRouter(prefix="/api/video-link-tasks", tags=["video-link-tasks"])
ALLOWED_HOSTS = {"www.tiktok.com", "tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}
ALLOWED_ACTIONS = {"save_and_copy", "like_and_copy", "save_like_copy"}


class TaskCreate(BaseModel):
    account_id: int
    video_url: str = Field(min_length=12, max_length=2048)
    scheduled_for: datetime
    action_type: str = Field(default="save_and_copy", max_length=24)

    @field_validator("action_type")
    @classmethod
    def valid_action(cls, value: str) -> str:
        value = value.strip()
        if value not in ALLOWED_ACTIONS:
            raise ValueError("action_type must be save_and_copy, like_and_copy, or save_like_copy")
        return value

    @field_validator("video_url")
    @classmethod
    def valid_tiktok_url(cls, value: str) -> str:
        value = value.strip()
        parsed = urlparse(value)
        if (parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_HOSTS
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            raise ValueError("Enter a secure HTTPS TikTok video URL")
        path = parsed.path or ""
        is_canonical_video = bool(re.search(r"/@[^/]+/video/\d+/?$", path))
        is_short_video = (parsed.hostname or "").lower() in {"vm.tiktok.com", "vt.tiktok.com"} and path not in {"", "/"}
        is_tiktok_short_path = (
            (parsed.hostname or "").lower() in {"www.tiktok.com", "tiktok.com", "m.tiktok.com"}
            and bool(re.match(r"^/t/[^/]+/?$", path))
        )
        if not (is_canonical_video or is_short_video or is_tiktok_short_path):
            raise ValueError("Enter a TikTok video link (a /@creator/video/ID URL or TikTok short share link)")
        return value

    @field_validator("scheduled_for")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("scheduled_for must include a timezone")
        return value.astimezone(timezone.utc)


class TaskBulkCreate(BaseModel):
    tasks: list[TaskCreate] = Field(min_length=1, max_length=200)

    @field_validator("tasks")
    @classmethod
    def no_duplicate_rows(cls, tasks: list[TaskCreate]) -> list[TaskCreate]:
        keys = [(item.account_id, item.video_url, item.scheduled_for, item.action_type) for item in tasks]
        if len(keys) != len(set(keys)):
            raise ValueError("The batch contains duplicate account/video/time rows")
        return tasks


class TaskRead(BaseModel):
    id: int
    account_id: int
    username: str
    video_url: str
    action_type: str
    scheduled_for: datetime
    status: str
    copied_url: str | None
    result_text: str | None
    attempts: int
    completed_at: datetime | None
    created_at: datetime


def serialize(task: VideoLinkTask, account: Account) -> dict:
    return {
        "id": task.id, "account_id": task.account_id, "username": account.username,
        "video_url": task.video_url, "action_type": task.action_type,
        "scheduled_for": task.scheduled_for, "status": task.status,
        "copied_url": task.copied_url, "result_text": task.result_text,
        "attempts": task.attempts, "completed_at": task.completed_at,
        "created_at": task.created_at,
    }


@router.get("")
def list_tasks(session: Session = Depends(get_session)):
    # Never hide active jobs behind a large completed-history backlog.
    active = session.exec(
        select(VideoLinkTask, Account)
        .join(Account, Account.id == VideoLinkTask.account_id)
        .where(VideoLinkTask.status.in_(["scheduled", "running"]))
        .order_by(VideoLinkTask.scheduled_for)
    ).all()
    recent = session.exec(
        select(VideoLinkTask, Account)
        .join(Account, Account.id == VideoLinkTask.account_id)
        .where(VideoLinkTask.status.in_(["succeeded", "failed", "cancelled"]))
        .order_by(VideoLinkTask.created_at.desc())
        .limit(250)
    ).all()
    return [serialize(task, account) for task, account in [*active, *recent]]


@router.post("/bulk", status_code=status.HTTP_201_CREATED)
def create_tasks_bulk(payload: TaskBulkCreate, session: Session = Depends(get_session)):
    """Create a complete batch atomically so a network error cannot leave a partial batch."""
    account_ids = {item.account_id for item in payload.tasks}
    accounts = {
        account.id: account
        for account in session.exec(select(Account).where(Account.id.in_(account_ids))).all()
    }
    missing = account_ids - set(accounts)
    if missing:
        raise HTTPException(status_code=404, detail=f"Account(s) not found: {', '.join(map(str, sorted(missing)))}")
    unready = sorted(account_id for account_id, account in accounts.items() if not account.has_valid_session)
    if unready:
        raise HTTPException(status_code=409, detail=f"Account(s) need a verified TikTok login: {', '.join(map(str, unready))}")

    rows = [VideoLinkTask(account_id=item.account_id, video_url=item.video_url,
                          scheduled_for=item.scheduled_for, status="scheduled",
                          action_type=item.action_type)
            for item in payload.tasks]
    session.add_all(rows)
    session.commit()
    for row in rows:
        session.refresh(row)
        acct = accounts[row.account_id]
        activity_log.record(
            source="video_link", level="info", account=acct.username,
            ref=f"video_link:{row.id}",
            message=f"video link task scheduled: {row.action_type} {row.video_url[:120]}",
        )
    return [serialize(row, accounts[row.account_id]) for row in rows]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_task(payload: TaskCreate, session: Session = Depends(get_session)):
    account = session.get(Account, payload.account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    if not account.has_valid_session:
        raise HTTPException(status_code=409, detail="This account has no verified TikTok login session. Log it in first.")
    task = VideoLinkTask(
        account_id=payload.account_id, video_url=payload.video_url,
        scheduled_for=payload.scheduled_for,
        status="scheduled", action_type=payload.action_type,
    )
    session.add(task)
    session.commit()
    session.refresh(task)
    activity_log.record(
        source="video_link", level="info", account=account.username,
        ref=f"video_link:{task.id}",
        message=f"video link task scheduled: {payload.action_type} {payload.video_url[:120]}",
    )
    return serialize(task, account)


@router.post("/{task_id}/retry")
def retry_task(task_id: int, session: Session = Depends(get_session)):
    task = session.get(VideoLinkTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status != "failed":
        raise HTTPException(status_code=409, detail="Only failed tasks can be retried")
    account = session.get(Account, task.account_id)
    if not account or not account.has_valid_session:
        raise HTTPException(status_code=409, detail="The assigned account needs a valid TikTok login before retrying")
    task.status = "scheduled"
    task.scheduled_for = now_utc()
    task.result_text = None
    task.updated_at = now_utc()
    session.add(task)
    session.commit()
    session.refresh(task)
    activity_log.record(
        source="video_link", level="info", account=account.username,
        ref=f"video_link:{task.id}",
        message=f"video link task re-queued: {task.video_url[:120]}",
    )
    return serialize(task, account)


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_task(task_id: int, session: Session = Depends(get_session)):
    task = session.get(VideoLinkTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status == "running":
        raise HTTPException(status_code=409, detail="A running task cannot be deleted")
    session.delete(task)
    session.commit()
