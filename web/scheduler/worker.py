"""Atomic claim + heartbeat + upload.

Pulled out of main.py so it can be unit-tested directly (freeze time, patch
the adapter, patch the heartbeat). The real service composes these.

Duplicate posts are the failure mode that matters most, so the rules are:
  * a job is retried automatically only when the upload failed before anything
    reached TikTok's publish endpoint (``UploadOutcome.retryable``);
  * a job found stuck in 'running' (the worker died mid-upload) is marked
    failed, not retried: it may already be live. The user can retry it.
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Optional

from sqlalchemy import and_, update
from sqlmodel import Session, select

import api.db as _api_db
from api.db import now_utc
from api.models import Account, ScheduledUpload
from api.models_video_link_tasks import VideoLinkTask
from api.services import activity as activity_log
from api.services.fyp import browser as fyp_browser
from api.services import tiktok_adapter, youtube
from api.services import videos as library
from api.services.tiktok_adapter import UploadOutcome

log = logging.getLogger("scheduler.worker")

STALE_RUNNING_AFTER = timedelta(minutes=5)
STALE_VIDEO_LINK_AFTER = timedelta(minutes=10)  # includes profile startup + bounded browser command
MAX_ATTEMPTS = 3
RETRY_DELAY = timedelta(minutes=2)
HEARTBEAT_INTERVAL = 30.0  # seconds
_prefer_video_link_task = True  # fair alternation between the two scheduler queues


def reclaim_stale(session: Session) -> int:
    """Rows stuck in 'running' beyond STALE_RUNNING_AFTER (no heartbeat, so the
    worker died) are marked failed. Called at the top of every poll cycle."""
    cutoff = now_utc() - STALE_RUNNING_AFTER
    rows = session.exec(
        select(ScheduledUpload).where(
            and_(
                ScheduledUpload.status == "running",
                ScheduledUpload.heartbeat_at < cutoff,
            )
        )
    ).all()
    reclaimed = []
    for r in rows:
        r.status = "failed"
        r.publish_uncertain = True
        r.result_text = (
            "the scheduler stopped during this upload; it may or may not have been posted. "
            "Check TikTok before retrying."
        )
        r.updated_at = now_utc()
        session.add(r)
        acct = session.get(Account, r.account_id)
        reclaimed.append((r.id, acct.username if acct else None, r.title))
    if rows:
        session.commit()
    for schedule_id, username, title in reclaimed:
        activity_log.record(
            source="schedule", level="error", account=username,
            ref=f"schedule:{schedule_id}",
            message=f"upload #{schedule_id} marked failed: scheduler stopped mid-upload ({title})",
        )
    return len(rows)


def claim_next_due(session: Session) -> Optional[ScheduledUpload]:
    """Pick one pending row whose scheduled_for is past and atomically claim
    it. Returns None if nothing is due. The UPDATE...WHERE status='pending'
    clause is the race guard: only one worker wins if two race."""
    now = now_utc()
    row = session.exec(
        select(ScheduledUpload)
        .where(ScheduledUpload.status == "pending")
        .where(ScheduledUpload.scheduled_for <= now)
        .order_by(ScheduledUpload.scheduled_for)
        .limit(1)
    ).first()
    if not row:
        return None

    result = session.exec(
        update(ScheduledUpload)
        .where(ScheduledUpload.id == row.id)
        .where(ScheduledUpload.status == "pending")
        .values(
            status="running",
            attempts=ScheduledUpload.attempts + 1,
            heartbeat_at=now,
            updated_at=now,
        )
    )
    session.commit()
    if result.rowcount != 1:
        return None  # lost the race
    session.expire_all()
    return session.get(ScheduledUpload, row.id)


class Heartbeat:
    """Background thread that bumps heartbeat_at every HEARTBEAT_INTERVAL
    while an upload is in flight. Lets reclaim_stale distinguish a wedged
    worker from a healthy long-running upload."""

    def __init__(self, schedule_id: int):
        self.schedule_id = schedule_id
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=HEARTBEAT_INTERVAL + 5)

    def _run(self) -> None:
        while not self._stop.wait(HEARTBEAT_INTERVAL):
            try:
                with Session(_api_db.engine) as s:
                    row = s.get(ScheduledUpload, self.schedule_id)
                    if not row or row.status != "running":
                        return
                    row.heartbeat_at = now_utc()
                    s.add(row)
                    s.commit()
            except Exception:  # pragma: no cover - best-effort
                log.exception("heartbeat write failed")


def run_one(row: ScheduledUpload) -> UploadOutcome:
    """Execute a single claimed row. Never raises."""
    with Session(_api_db.engine) as s:
        acct = s.get(Account, row.account_id)
        if not acct:
            return UploadOutcome(ok=False, message="account row missing")
        username = acct.username

    activity_log.record(
        source="schedule", level="info", account=username,
        ref=f"schedule:{row.id}",
        message=f"scheduled upload started: {row.title} ({row.source_type})",
    )
    if row.source_type == "youtube":
        try:
            video_path = youtube.download(row.source_ref)
        except Exception as e:
            return UploadOutcome(ok=False, message=f"youtube download failed: {e}", retryable=True)
    else:
        try:
            video_path = str(library.resolve(row.source_ref))
        except ValueError as e:
            return UploadOutcome(ok=False, message=str(e))

    try:
        options = json.loads(row.options_json or "{}")
    except ValueError:
        return UploadOutcome(ok=False, message="invalid options_json")
    return tiktok_adapter.upload_from_options(username, video_path, row.title, options)


def finalize(schedule_id: int, outcome: UploadOutcome) -> None:
    with Session(_api_db.engine) as s:
        row = s.get(ScheduledUpload, schedule_id)
        if not row:
            return
        now = now_utc()
        acct = s.get(Account, row.account_id)
        username = acct.username if acct else None
        if outcome.ok:
            row.status = "succeeded"
            row.publish_uncertain = False
            row.result_text = f"published (video id {outcome.video_id})" if outcome.video_id else "published"
            if acct:
                acct.last_used_at = now
                s.add(acct)
        elif row.status != "running":
            # Changed by someone else while uploading (e.g. marked failed as stale): record what
            # actually happened, but never requeue.
            row.result_text = outcome.message
            row.publish_uncertain = outcome.uncertain
        elif outcome.retryable and row.attempts < MAX_ATTEMPTS:
            row.status = "pending"
            row.scheduled_for = now + RETRY_DELAY * row.attempts
            row.result_text = f"attempt {row.attempts} failed, will retry: {outcome.message}"
        else:
            row.status = "failed"
            row.publish_uncertain = outcome.uncertain
            row.result_text = outcome.message
        row.updated_at = now
        s.add(row)
        s.commit()
        title = row.title
        final_status = row.status
        attempts = row.attempts
    if outcome.ok:
        activity_log.record(
            source="schedule", level="success", account=username,
            ref=f"schedule:{schedule_id}",
            message=f"upload published: {title}" + (f" (video id {outcome.video_id})" if outcome.video_id else ""),
        )
    elif final_status == "pending":
        activity_log.record(
            source="schedule", level="warning", account=username,
            ref=f"schedule:{schedule_id}",
            message=f"upload attempt {attempts} failed, will retry: {outcome.message} ({title})",
        )
    else:
        activity_log.record(
            source="schedule", level="error", account=username,
            ref=f"schedule:{schedule_id}",
            message=f"upload failed: {outcome.message} ({title})",
        )


def reclaim_stale_video_link_tasks(session: Session) -> int:
    """Fail abandoned tasks visibly; retries are safe because Favorites is checked first."""
    cutoff = now_utc() - STALE_VIDEO_LINK_AFTER
    rows = session.exec(
        select(VideoLinkTask).where(
            VideoLinkTask.status == "running",
            VideoLinkTask.started_at < cutoff,
        )
    ).all()
    reclaimed = []
    for row in rows:
        row.status = "failed"
        row.result_text = (
            "The worker stopped during this task. The save or copy may have completed; "
            "retry is safe because AutoTok checks whether the video is already in Favorites."
        )
        row.completed_at = now_utc()
        row.updated_at = now_utc()
        session.add(row)
        acct = session.get(Account, row.account_id)
        reclaimed.append((row.id, acct.username if acct else None))
    if rows:
        session.commit()
    for task_id, username in reclaimed:
        activity_log.record(
            source="video_link", level="error", account=username,
            ref=f"video_link:{task_id}",
            message=f"video link task #{task_id} marked failed: worker stopped mid-task",
        )
    return len(rows)


def claim_next_video_link_task(session: Session) -> Optional[VideoLinkTask]:
    """Atomically claim the oldest due save-and-copy task."""
    now = now_utc()
    row = session.exec(
        select(VideoLinkTask)
        .where(VideoLinkTask.status == "scheduled")
        .where(VideoLinkTask.scheduled_for <= now)
        .order_by(VideoLinkTask.scheduled_for)
        .limit(1)
    ).first()
    if not row:
        return None
    result = session.exec(
        update(VideoLinkTask)
        .where(VideoLinkTask.id == row.id)
        .where(VideoLinkTask.status == "scheduled")
        .values(status="running", attempts=VideoLinkTask.attempts + 1,
                started_at=now, updated_at=now)
    )
    session.commit()
    if result.rowcount != 1:
        return None
    session.expire_all()
    return session.get(VideoLinkTask, row.id)


def run_video_link_task(row: VideoLinkTask) -> tuple[bool, str, Optional[str]]:
    """Open the assigned persistent account browser and run verified UI steps."""
    with Session(_api_db.engine) as session:
        account = session.get(Account, row.account_id)
        if not account:
            return False, "Assigned account no longer exists", None
        if not account.has_valid_session:
            return False, "Account has no verified TikTok login session; log in and retry", None
        if (getattr(account, "platform", "tiktok") or "tiktok") != "tiktok":
            return False, "Video actions only apply to TikTok profiles", None
        if not account.vpn_config_id:
            activity_log.record(
                source="video_link", level="error", account=account.username, ref=f"video_link:{row.id}",
                message="video task refused: account has no Proton VPN config, it would run on the machine's own IP (use New USA IP)",
            )
            return False, "Account has no Proton VPN config assigned; give it a USA IP first", None
        account_id = account.id
        username = account.username
        browser_account = SimpleNamespace(
            id=account.id, username=account.username,
            vpn_config_id=account.vpn_config_id,
        )
        account.last_used_at = now_utc()
        session.add(account)
        session.commit()

    activity_log.record(
        source="video_link", level="info", account=username,
        ref=f"video_link:{row.id}",
        message=f"video link task started: {row.action_type} {row.video_url[:120]}",
    )

    def _vlog(level: str, message: str) -> None:
        activity_log.record(source="video_link", level=level, account=username,
                            ref=f"video_link:{row.id}", message=message)

    try:
        # Reuse an already-open profile or start the persistent account browser.
        # Keep the API's signed callback marker aligned with the browser owner's
        # session id; otherwise cookie sync callbacks are rejected as stale.
        profile = fyp_browser.profile_status(browser_account)
        if profile and profile.get("status") in {"active", "starting"}:
            sid = profile.get("session_id")
            if sid:
                with Session(_api_db.engine) as session:
                    acct = session.get(Account, account_id)
                    if acct and acct.browser_session_id != sid:
                        acct.browser_session_id = sid
                        session.add(acct)
                        session.commit()
        else:
            if profile and profile.get("status") == "stopping":
                return False, "Account browser is still closing; retry in a moment", None
            sid = secrets.token_hex(16)
            with Session(_api_db.engine) as session:
                acct = session.get(Account, account_id)
                if not acct:
                    return False, "Assigned account no longer exists", None
                acct.browser_session_id = sid
                session.add(acct)
                session.commit()
            result = fyp_browser.ensure_profile_open(browser_account, session_id=sid)
            result_sid = result.get("session_id") if isinstance(result, dict) else None
            if result_sid and result_sid != sid:
                with Session(_api_db.engine) as session:
                    acct = session.get(Account, account_id)
                    if acct:
                        acct.browser_session_id = result_sid
                        session.add(acct)
                        session.commit()
        deadline = time.monotonic() + 50
        profile = None
        while time.monotonic() < deadline:
            profile = fyp_browser.profile_status(browser_account)
            if profile and profile.get("status") == "active":
                break
            if profile and profile.get("status") in {"failed", "closed"}:
                _vlog("error", f"browser failed to start: {profile.get('error') or profile.get('status')}")
                return False, profile.get("error") or "Account browser failed to start", None
            time.sleep(1)
        if not profile or profile.get("status") != "active":
            _vlog("error", f"browser not ready: {(profile or {}).get('error') or 'timed out after 50s'}")
            return False, "Timed out waiting for the account browser to become ready", None
        _vlog("info", f"browser active in its own VPN worker, exit IP {profile.get('vpn_ip') or 'not reported'}")
        legacy = {"save_and_copy": "save+copy", "like_and_copy": "like+copy", "save_like_copy": "like+save+copy"}
        browser_action = legacy.get(row.action_type or "", row.action_type or "save+copy")
        steps = {s for s in browser_action.split("+") if s}
        if not steps or not steps <= {"like", "save", "copy"}:
            return False, f"Unknown action {row.action_type!r}", None
        result = fyp_browser.command(
            browser_account, browser_action, {"video_url": row.video_url}, timeout=210
        )
        if not isinstance(result, dict) or not result.get("ok"):
            detail = result.get("error") if isinstance(result, dict) else None
            _vlog("error", f"browser action '{browser_action}' failed: {detail or 'TikTok did not confirm it'}")
            return False, str(detail or "TikTok did not confirm the requested action"), None
        parts = []
        save_result = str(result.get("save_result") or "")
        like_result = str(result.get("like_result") or "")
        failures = []
        if "like" in steps:
            ok_like = like_result in ("liked", "already_liked")
            _vlog("success" if ok_like else "error", f"like step: {like_result or 'no result'}")
            if ok_like:
                parts.append("Liked" if like_result == "liked" else "Already liked")
            else:
                failures.append(f"like was not confirmed ({like_result or 'no result'})")
        if "save" in steps:
            ok_save = save_result in ("saved", "already_saved")
            evidence = str(result.get("save_evidence") or "")
            _vlog("success" if ok_save else "error", f"save step: {save_result or 'no result'}" + (f" ({evidence})" if evidence else ""))
            if ok_save:
                parts.append("Saved to Favorites" if save_result == "saved" else "Favorites already saved")
            else:
                failures.append(f"save to Favorites was not confirmed ({save_result or 'no result'})")
        if failures:
            # A requested step that silently did nothing is a failure, not a success.
            return False, "; ".join(failures), None
        if "copy" not in steps:
            return True, "; ".join(parts) or "Done", None
        copied_url = result.get("copied_url")
        verified_id = str(result.get("verified_video_id") or "")
        if not isinstance(copied_url, str) or not verified_id.isdigit():
            _vlog("error", "copy step: browser returned no verified Share link")
            return False, "Browser returned an incomplete or unverified Share link result", None
        from urllib.parse import urlparse
        parsed_copy = urlparse(copied_url)
        allowed_hosts = {"www.tiktok.com", "tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}
        if (parsed_copy.scheme != "https" or (parsed_copy.hostname or "").lower() not in allowed_hosts
                or parsed_copy.username or parsed_copy.password or parsed_copy.port not in (None, 443)):
            _vlog("error", "copy step: copied link is not a secure TikTok URL")
            return False, "Browser returned a non-TikTok or insecure Share link", None
        import re
        input_match = re.search(r"/video/(\d+)(?:[/?#]|$)", row.video_url)
        copied_match = re.search(r"/video/(\d+)(?:[/?#]|$)", copied_url)
        if ((input_match and input_match.group(1) != verified_id)
                or (copied_match and copied_match.group(1) != verified_id)):
            _vlog("error", f"copy step: copied link video id {verified_id} does not match the scheduled video")
            return False, "Browser verification ID does not match the scheduled video", None
        _vlog("success", f"copy step: copied {copied_url} matches video id {verified_id}")
        parts.append(f"Share > Copy link verified ({verified_id})")
        return True, "; ".join(parts), copied_url
    except Exception as exc:
        log.exception("video link task %s failed", row.id)
        _vlog("error", f"task crashed: {type(exc).__name__}: {str(exc)[:200]}")
        return False, f"TikTok video-link task failed: {exc}", None


def finalize_video_link_task(task_id: int, outcome: tuple[bool, str, Optional[str]]) -> None:
    ok, message, copied_url = outcome
    with Session(_api_db.engine) as session:
        task = session.get(VideoLinkTask, task_id)
        if not task:
            return
        task.status = "succeeded" if ok else "failed"
        task.result_text = message[:1000]
        task.copied_url = copied_url
        task.completed_at = now_utc()
        task.updated_at = now_utc()
        session.add(task)
        session.commit()
        acct = session.get(Account, task.account_id)
        username = acct.username if acct else None
    activity_log.record(
        source="video_link",
        level="success" if ok else "error",
        account=username,
        ref=f"video_link:{task_id}",
        message=f"video link task {'succeeded' if ok else 'failed'}: {message}",
    )


def tick() -> bool:
    """Process one due task, alternating fairly between uploads and link jobs."""
    global _prefer_video_link_task
    with Session(_api_db.engine) as s:
        reclaim_stale(s)
        reclaim_stale_video_link_tasks(s)
        link_task = None
        claimed = None
        if _prefer_video_link_task:
            link_task = claim_next_video_link_task(s)
            if not link_task:
                claimed = claim_next_due(s)
        else:
            claimed = claim_next_due(s)
            if not claimed:
                link_task = claim_next_video_link_task(s)
    if link_task:
        _prefer_video_link_task = False
        outcome = run_video_link_task(link_task)
        finalize_video_link_task(link_task.id, outcome)
        log.info("video link task %s: %s", link_task.id, "succeeded" if outcome[0] else outcome[1])
        return True
    if not claimed:
        return False
    _prefer_video_link_task = True

    hb = Heartbeat(claimed.id)
    hb.start()
    try:
        outcome = run_one(claimed)
    except Exception as e:  # pragma: no cover - run_one is defensive already
        log.exception("job %s crashed", claimed.id)
        outcome = UploadOutcome(ok=False, message=f"scheduler error: {e}")
    finally:
        hb.stop()
    finalize(claimed.id, outcome)
    log.info("job %s: %s", claimed.id, "succeeded" if outcome.ok else outcome.message)
    return True


def loop(poll_interval: float = 30.0) -> None:  # pragma: no cover - driven by tick() in tests
    log.info("scheduler loop starting, poll_interval=%ss", poll_interval)
    while True:
        activity_log.heartbeat("scheduler", detail=f"poll={poll_interval}s")
        try:
            busy = tick()
        except Exception:
            log.exception("tick failed")
            busy = False
        if not busy:
            time.sleep(poll_interval)
