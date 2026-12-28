"""API for background TikTok Favorites + Share/Copy-link jobs."""
from datetime import datetime, timedelta, timezone
import re
from uuid import uuid4
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlmodel import Session, select

from api.db import get_session, now_utc
from api.models import Account
from api.models_video_link_tasks import VideoLinkTask
from api.models_account_groups import AccountGroupMember
from api.services import activity as activity_log

router = APIRouter(prefix="/api/video-link-tasks", tags=["video-link-tasks"])
ALLOWED_HOSTS = {"www.tiktok.com", "tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}
STEP_NAMES = ("like", "save", "copy")
LEGACY_ACTIONS = {"save_and_copy": "save+copy", "like_and_copy": "like+copy", "save_like_copy": "like+save+copy"}
MAX_CAMPAIGN_TASKS = 2000


def normalize_action(value: str) -> str:
    """Any non-empty combination of like / save / copy, stored as e.g. 'like+copy'."""
    value = LEGACY_ACTIONS.get(value.strip(), value.strip())
    steps = {s.strip().lower() for s in value.split("+") if s.strip()}
    if not steps or not steps <= set(STEP_NAMES):
        raise ValueError("action_type must combine like, save and copy (for example like+save+copy)")
    return "+".join(s for s in STEP_NAMES if s in steps)


def check_video_url(value: str) -> str:
    value = value.strip()
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or host not in ALLOWED_HOSTS
            or parsed.username or parsed.password or parsed.port not in (None, 443)):
        raise ValueError(f"Not a secure HTTPS TikTok URL: {value[:80]}")
    path = parsed.path or ""
    ok = (bool(re.search(r"/@[^/]+/video/\d+/?$", path))
          or (host in {"vm.tiktok.com", "vt.tiktok.com"} and path not in {"", "/"})
          or (host in {"www.tiktok.com", "tiktok.com", "m.tiktok.com"} and bool(re.match(r"^/t/[^/]+/?$", path))))
    if not ok:
        raise ValueError(f"Not a TikTok video link: {value[:80]}")
    return value


class TaskCreate(BaseModel):
    account_id: int
    video_url: str = Field(min_length=12, max_length=2048)
    scheduled_for: datetime
    action_type: str = Field(default="save_and_copy", max_length=24)

    @field_validator("action_type")
    @classmethod
    def valid_action(cls, value: str) -> str:
        return normalize_action(value)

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
        "created_at": task.created_at, "started_at": task.started_at,
        "campaign_id": task.campaign_id, "campaign_step": task.campaign_step,
        "campaign_total": task.campaign_total,
    }


class CampaignCreate(BaseModel):
    video_urls: list[str] = Field(min_length=1, max_length=100)
    actions: list[str] = Field(min_length=1, max_length=3)
    account_ids: list[int] = Field(default_factory=list)
    group_ids: list[int] = Field(default_factory=list)
    repeat_count: int = Field(default=1, ge=1, le=1000)
    interval_minutes: int = Field(default=30, ge=0, le=10080)
    start_at: datetime | None = None

    @field_validator("video_urls")
    @classmethod
    def valid_urls(cls, urls: list[str]) -> list[str]:
        cleaned = [check_video_url(u) for u in urls if u.strip()]
        if not cleaned:
            raise ValueError("Add at least one TikTok video link")
        return list(dict.fromkeys(cleaned))

    @field_validator("start_at")
    @classmethod
    def tz_start(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("start_at must include a timezone")
        return value.astimezone(timezone.utc)


@router.post("/campaign", status_code=status.HTTP_201_CREATED)
def create_campaign(payload: CampaignCreate, session: Session = Depends(get_session)):
    """Expand 'do X, N times every M minutes' into one task per run.

    Run i of each link happens at start + i * interval and is performed by the
    i-th selected account (wrapping around), so accounts are used one by one."""
    try:
        action = normalize_action("+".join(payload.actions))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    ordered: list[int] = list(dict.fromkeys(payload.account_ids))
    if payload.group_ids:
        members = session.exec(
            select(AccountGroupMember).where(AccountGroupMember.group_id.in_(payload.group_ids))
        ).all()
        for account_id in sorted({m.account_id for m in members}):
            if account_id not in ordered:
                ordered.append(account_id)
    if not ordered:
        raise HTTPException(status_code=422, detail="Select at least one account or group")
    found = {a.id: a for a in session.exec(select(Account).where(Account.id.in_(ordered))).all()}
    accounts = [found[i] for i in ordered if i in found]
    ready = [a for a in accounts if a.has_valid_session]
    skipped = [a.username for a in accounts if not a.has_valid_session]
    if not ready:
        raise HTTPException(status_code=409, detail="None of the selected accounts has a verified TikTok login")
    total = len(payload.video_urls) * payload.repeat_count
    if total > MAX_CAMPAIGN_TASKS:
        raise HTTPException(status_code=422, detail=f"That would create {total} tasks; the limit is {MAX_CAMPAIGN_TASKS}")

    start = payload.start_at or now_utc()
    campaign_id = uuid4().hex[:16]
    rows: list[VideoLinkTask] = []
    for url in payload.video_urls:
        for step in range(payload.repeat_count):
            account = ready[step % len(ready)]
            rows.append(VideoLinkTask(
                account_id=account.id, video_url=url, action_type=action,
                scheduled_for=start + timedelta(minutes=payload.interval_minutes * step),
                status="scheduled", campaign_id=campaign_id,
                campaign_step=step + 1, campaign_total=payload.repeat_count,
            ))
    session.add_all(rows)
    session.commit()
    for row in rows:
        session.refresh(row)
    activity_log.record(
        source="video_link", level="info", account=None, ref=f"campaign:{campaign_id}",
        message=(f"campaign scheduled: {action} on {len(payload.video_urls)} link(s), "
                 f"{payload.repeat_count}x every {payload.interval_minutes} min across {len(ready)} account(s)"),
    )
    by_id = {a.id: a for a in ready}
    return {"campaign_id": campaign_id, "created": len(rows), "skipped_accounts": skipped,
            "accounts_used": len(ready), "tasks": [serialize(row, by_id[row.account_id]) for row in rows]}


@router.post("/campaign/{campaign_id}/cancel")
def cancel_campaign(campaign_id: str, session: Session = Depends(get_session)):
    rows = session.exec(select(VideoLinkTask).where(
        VideoLinkTask.campaign_id == campaign_id, VideoLinkTask.status == "scheduled")).all()
    for row in rows:
        row.status = "cancelled"
        row.updated_at = now_utc()
        session.add(row)
    session.commit()
    return {"cancelled": len(rows)}


@router.delete("/campaign/{campaign_id}")
def delete_campaign(campaign_id: str, session: Session = Depends(get_session)):
    rows = session.exec(select(VideoLinkTask).where(VideoLinkTask.campaign_id == campaign_id)).all()
    deleted = 0
    for row in rows:
        if row.status != "running":
            session.delete(row)
            deleted += 1
    session.commit()
    return {"deleted": deleted, "kept_running": len(rows) - deleted}


@router.post("/{task_id}/cancel")
def cancel_task(task_id: int, session: Session = Depends(get_session)):
    task = session.get(VideoLinkTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status != "scheduled":
        raise HTTPException(status_code=409, detail="Only scheduled tasks can be cancelled")
    task.status = "cancelled"
    task.updated_at = now_utc()
    session.add(task)
    session.commit()
    session.refresh(task)
    account = session.get(Account, task.account_id)
    return serialize(task, account)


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
        .limit(1000)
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
    if task.status not in ("failed", "cancelled"):
        raise HTTPException(status_code=409, detail="Only failed or cancelled tasks can be retried")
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
