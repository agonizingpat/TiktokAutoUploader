from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel

import api.db as api_db
from api.models import Account
from api.models_video_link_tasks import VideoLinkTask


@pytest.fixture
def engine(tmp_path):
    eng = api_db.make_engine(f"sqlite:///{tmp_path / 'video-links.db'}")
    old = api_db.engine
    api_db.override_engine(eng)
    api_db.init_db()
    yield eng
    api_db.override_engine(old)
    SQLModel.metadata.drop_all(eng)


@pytest.fixture
def client(engine):
    from api.main import create_app
    with TestClient(create_app(), base_url="http://localhost", headers={"X-Requested-With": "autotok"}) as c:
        yield c


def test_create_and_list_save_copy_task(client, engine):
    with Session(engine) as session:
        account = Account(username="alice", cookie_path="x", has_valid_session=True, vpn_config_id="a" * 32)
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = account.id
    scheduled = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    response = client.post("/api/video-link-tasks", json={
        "account_id": account_id,
        "video_url": "https://www.tiktok.com/@creator/video/1234567890123456789",
        "scheduled_for": scheduled,
    })
    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "scheduled"
    assert data["action_type"] == "save_and_copy"
    assert data["username"] == "alice"
    assert client.get("/api/video-link-tasks").json()[0]["id"] == data["id"]


def test_rejects_non_tiktok_and_unlogged_account(client, engine):
    with Session(engine) as session:
        account = Account(username="bob", cookie_path="x", has_valid_session=False)
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = account.id
    when = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    bad = client.post("/api/video-link-tasks", json={"account_id": account_id,
        "video_url": "https://example.com/video/123", "scheduled_for": when})
    assert bad.status_code == 422
    profile_page = client.post("/api/video-link-tasks", json={"account_id": account_id,
        "video_url": "https://www.tiktok.com/@creator", "scheduled_for": when})
    assert profile_page.status_code == 422
    insecure = client.post("/api/video-link-tasks", json={"account_id": account_id,
        "video_url": "http://www.tiktok.com/@creator/video/1234567890123456789", "scheduled_for": when})
    assert insecure.status_code == 422
    good_url = "https://www.tiktok.com/@creator/video/1234567890123456789"
    unlogged = client.post("/api/video-link-tasks", json={"account_id": account_id,
        "video_url": good_url, "scheduled_for": when})
    assert unlogged.status_code == 409



def test_bulk_create_is_atomic_and_rejects_duplicate_rows(client, engine):
    with Session(engine) as session:
        ready = Account(username="ready", cookie_path="x", has_valid_session=True)
        not_ready = Account(username="not_ready", cookie_path="x", has_valid_session=False)
        session.add_all([ready, not_ready])
        session.commit()
        session.refresh(ready)
        session.refresh(not_ready)
        ready_id, not_ready_id = ready.id, not_ready.id
    url_a = "https://www.tiktok.com/@creator/video/1234567890123456789"
    url_b = "https://www.tiktok.com/@creator/video/1234567890123456790"
    when = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

    partial = client.post("/api/video-link-tasks/bulk", json={"tasks": [
        {"account_id": ready_id, "video_url": url_a, "scheduled_for": when},
        {"account_id": not_ready_id, "video_url": url_b, "scheduled_for": when},
    ]})
    assert partial.status_code == 409
    assert client.get("/api/video-link-tasks").json() == []

    duplicate = client.post("/api/video-link-tasks/bulk", json={"tasks": [
        {"account_id": ready_id, "video_url": url_a, "scheduled_for": when},
        {"account_id": ready_id, "video_url": url_a, "scheduled_for": when},
    ]})
    assert duplicate.status_code == 422

    created = client.post("/api/video-link-tasks/bulk", json={"tasks": [
        {"account_id": ready_id, "video_url": url_a, "scheduled_for": when},
        {"account_id": ready_id, "video_url": url_b, "scheduled_for": when},
    ]})
    assert created.status_code == 201
    assert len(created.json()) == 2
    assert len(client.get("/api/video-link-tasks").json()) == 2

def test_accepts_tiktok_short_share_urls(client, engine):
    with Session(engine) as session:
        account = Account(username="shortlink", cookie_path="x", has_valid_session=True)
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = account.id
    when = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    response = client.post("/api/video-link-tasks", json={
        "account_id": account_id,
        "video_url": "https://vm.tiktok.com/ZMexample123/",
        "scheduled_for": when,
    })
    assert response.status_code == 201


def test_action_types_are_accepted_and_validated(client, engine):
    with Session(engine) as session:
        account = Account(username="actions", cookie_path="x", has_valid_session=True)
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = account.id
    when = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    url = "https://www.tiktok.com/@creator/video/1234567890123456789"
    for action, canonical in (("save_and_copy", "save+copy"), ("like_and_copy", "like+copy"),
                              ("save_like_copy", "like+save+copy"), ("copy+like+save", "like+save+copy")):
        response = client.post("/api/video-link-tasks", json={
            "account_id": account_id,
            "video_url": url,
            "scheduled_for": when,
            "action_type": action,
        })
        assert response.status_code == 201
        assert response.json()["action_type"] == canonical
    invalid = client.post("/api/video-link-tasks", json={
        "account_id": account_id,
        "video_url": url,
        "scheduled_for": when,
        "action_type": "delete_and_copy",
    })
    assert invalid.status_code == 422


def test_scheduler_executes_and_stores_verified_share_link(engine, monkeypatch):
    from scheduler import worker
    with Session(engine) as session:
        account = Account(username="alice", cookie_path="x", has_valid_session=True, vpn_config_id="a" * 32)
        session.add(account)
        session.commit()
        session.refresh(account)
        task = VideoLinkTask(account_id=account.id,
            video_url="https://www.tiktok.com/@creator/video/1234567890123456789",
            scheduled_for=datetime.now(timezone.utc) - timedelta(seconds=2))
        session.add(task)
        session.commit()
        session.refresh(task)
        task_id = task.id
    monkeypatch.setattr(worker.fyp_browser, "ensure_profile_open", lambda account: {"status": "active"})
    monkeypatch.setattr(worker.fyp_browser, "profile_status", lambda account: {"status": "active"})
    monkeypatch.setattr(worker.fyp_browser, "command", lambda *a, **k: {
        "ok": True, "save_result": "saved",
        "copied_url": "https://www.tiktok.com/@creator/video/1234567890123456789",
        "verified_video_id": "1234567890123456789",
    })
    assert worker.tick() is True
    with Session(engine) as session:
        saved = session.get(VideoLinkTask, task_id)
        assert saved.status == "succeeded"
        assert saved.copied_url.endswith("1234567890123456789")
        assert "Favorites" in saved.result_text
    assert worker.tick() is False


def test_stale_running_video_link_task_is_failed(engine):
    from scheduler import worker
    with Session(engine) as session:
        account = Account(username="alice", cookie_path="x")
        session.add(account)
        session.commit()
        session.refresh(account)
        task = VideoLinkTask(account_id=account.id,
            video_url="https://www.tiktok.com/@creator/video/1234567890123456789",
            scheduled_for=datetime.now(timezone.utc), status="running",
            started_at=datetime.now(timezone.utc) - timedelta(hours=1))
        session.add(task)
        session.commit()
        session.refresh(task)
        task_id = task.id
        assert worker.reclaim_stale_video_link_tasks(session) == 1
    with Session(engine) as session:
        saved = session.get(VideoLinkTask, task_id)
        assert saved.status == "failed"
        assert "retry is safe" in saved.result_text


def test_video_link_stale_timeout_has_room_for_bounded_browser_work(engine):
    from scheduler import worker
    assert worker.STALE_VIDEO_LINK_AFTER.total_seconds() >= 600
    assert worker.STALE_VIDEO_LINK_AFTER > worker.STALE_RUNNING_AFTER


def test_worker_rejects_mismatched_copied_video_id(engine, monkeypatch):
    from scheduler import worker
    with Session(engine) as session:
        account = Account(username="alice", cookie_path="x", has_valid_session=True, vpn_config_id="a" * 32)
        session.add(account)
        session.commit()
        session.refresh(account)
        task = VideoLinkTask(
            account_id=account.id,
            video_url="https://www.tiktok.com/@creator/video/1234567890123456789",
            scheduled_for=datetime.now(timezone.utc),
        )
        session.add(task)
        session.commit()
        session.refresh(task)
    browser_account = {"status": "active"}
    monkeypatch.setattr(worker.fyp_browser, "ensure_profile_open", lambda account: browser_account)
    monkeypatch.setattr(worker.fyp_browser, "profile_status", lambda account: browser_account)
    monkeypatch.setattr(worker.fyp_browser, "command", lambda *a, **k: {
        "ok": True,
        "save_result": "saved",
        "copied_url": "https://www.tiktok.com/@creator/video/9999999999999999999",
        "verified_video_id": "9999999999999999999",
    })
    ok, message, copied = worker.run_video_link_task(task)
    assert not ok
    assert "does not match" in message
    assert copied is None


def test_scheduler_runs_like_and_copy_action(engine, monkeypatch):
    from scheduler import worker
    url = "https://www.tiktok.com/@creator/video/1234567890123456789"
    with Session(engine) as session:
        account = Account(username="liker", cookie_path="x", has_valid_session=True, vpn_config_id="b" * 32)
        session.add(account)
        session.commit()
        session.refresh(account)
        task = VideoLinkTask(account_id=account.id, video_url=url, action_type="like_and_copy",
                             scheduled_for=datetime.now(timezone.utc))
        session.add(task)
        session.commit()
        session.refresh(task)
    monkeypatch.setattr(worker.fyp_browser, "profile_status", lambda account: {"status": "active"})
    monkeypatch.setattr(worker.fyp_browser, "ensure_profile_open", lambda *a, **k: {"status": "active"})
    calls = []

    def command(account, action, payload=None, timeout=15.0):
        calls.append((action, payload))
        return {"ok": True, "like_result": "liked", "copied_url": url,
                "verified_video_id": "1234567890123456789"}

    monkeypatch.setattr(worker.fyp_browser, "command", command)
    ok, message, copied = worker.run_video_link_task(task)
    assert ok and copied == url
    assert calls == [("like+copy", {"video_url": url})]
    assert "Liked" in message and "Favorites" not in message


def test_scheduler_runs_save_like_copy_action(engine, monkeypatch):
    from scheduler import worker
    url = "https://www.tiktok.com/@creator/video/1234567890123456789"
    with Session(engine) as session:
        account = Account(username="saverliker", cookie_path="x", has_valid_session=True, vpn_config_id="c" * 32)
        session.add(account)
        session.commit()
        session.refresh(account)
        task = VideoLinkTask(account_id=account.id, video_url=url, action_type="save_like_copy",
                             scheduled_for=datetime.now(timezone.utc))
        session.add(task)
        session.commit()
        session.refresh(task)
    monkeypatch.setattr(worker.fyp_browser, "profile_status", lambda account: {"status": "active"})
    monkeypatch.setattr(worker.fyp_browser, "ensure_profile_open", lambda *a, **k: {"status": "active"})
    calls = []

    def command(account, action, payload=None, timeout=15.0):
        calls.append((action, payload))
        return {"ok": True, "save_result": "saved", "like_result": "already_liked",
                "copied_url": url, "verified_video_id": "1234567890123456789"}

    monkeypatch.setattr(worker.fyp_browser, "command", command)
    ok, message, copied = worker.run_video_link_task(task)
    assert ok and copied == url
    assert calls == [("like+save+copy", {"video_url": url})]
    assert "Saved to Favorites" in message and "Already liked" in message
