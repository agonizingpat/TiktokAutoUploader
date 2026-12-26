"""Tests for the operational activity feed behind the Thought page."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel

import api.db as api_db
from api.models import Account, ScheduledUpload
from api.models_activity import ActivityEvent, ServiceHeartbeat
from api.services import activity as activity_log


@pytest.fixture
def engine(tmp_path):
    eng = api_db.make_engine(f"sqlite:///{tmp_path / 'activity.db'}")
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


def _account(engine, username="alice") -> int:
    with Session(engine) as s:
        acct = Account(username=username, cookie_path="x", has_valid_session=True)
        s.add(acct)
        s.commit()
        s.refresh(acct)
        return acct.id


def test_events_empty(client):
    r = client.get("/api/activity/events")
    assert r.status_code == 200
    assert r.json() == {"events": []}


def test_record_and_list_events(engine, client):
    activity_log.record(source="upload", level="success", account="alice",
                        message="upload published: hello")
    activity_log.record(source="fyp", level="error", account="bob", message="state: failed")
    r = client.get("/api/activity/events")
    events = r.json()["events"]
    assert len(events) == 2
    # Newest last in the response payload.
    assert events[-1]["level"] == "error" and events[-1]["account"] == "bob"
    assert events[0]["source"] == "upload" and events[0]["message"] == "upload published: hello"


def test_events_filters(engine, client):
    activity_log.record(source="upload", level="info", message="u1")
    activity_log.record(source="fyp", level="error", message="f1")
    activity_log.record(source="fyp", level="info", message="f2")
    r = client.get("/api/activity/events", params={"source": "fyp", "level": "error"})
    events = r.json()["events"]
    assert len(events) == 1 and events[0]["message"] == "f1"


def test_events_pagination(engine, client):
    for i in range(5):
        activity_log.record(source="system", level="info", message=f"e{i}")
    r = client.get("/api/activity/events", params={"limit": 2})
    events = r.json()["events"]
    assert [e["message"] for e in events] == ["e3", "e4"]
    r2 = client.get("/api/activity/events", params={"limit": 2, "before_id": events[0]["id"]})
    assert [e["message"] for e in r2.json()["events"]] == ["e1", "e2"]


def test_record_sanitizes_proxy_credentials(engine, client):
    activity_log.record(
        source="upload", level="error", account="alice",
        message="upload failed via http://user:s3cret@proxy.example:8000: timeout",
    )
    events = client.get("/api/activity/events").json()["events"]
    assert "s3cret" not in events[0]["message"]
    assert "***@proxy.example" in events[0]["message"]


def test_status_shape_and_services(engine, client):
    r = client.get("/api/activity/status")
    assert r.status_code == 200
    data = r.json()
    names = {s["name"]: s["status"] for s in data["services"]}
    assert names["api"] == "running"
    # No heartbeats written yet: workers are unknown, not running.
    assert names["scheduler"] == "unknown"
    assert names["fyp-worker"] == "unknown"
    assert "queue" in data and "current" in data and "last_success" in data


def test_status_heartbeat_staleness(engine, client):
    with Session(engine) as s:
        s.add(ServiceHeartbeat(name="scheduler", last_seen=datetime.now(timezone.utc)))
        s.commit()
    data = client.get("/api/activity/status").json()
    sched = next(s for s in data["services"] if s["name"] == "scheduler")
    assert sched["status"] == "running"

    old = datetime.now(timezone.utc) - timedelta(seconds=600)
    with Session(engine) as s:
        row = s.get(ServiceHeartbeat, "scheduler")
        row.last_seen = old
        s.add(row)
        s.commit()
    data = client.get("/api/activity/status").json()
    sched = next(s for s in data["services"] if s["name"] == "scheduler")
    assert sched["status"] == "stale"


def test_status_current_work(engine, client):
    acct_id = _account(engine)
    with Session(engine) as s:
        s.add(ScheduledUpload(
            account_id=acct_id, source_type="local", source_ref="clip.mp4",
            title="running job", scheduled_for=datetime.now(timezone.utc),
            status="running", attempts=1,
            heartbeat_at=datetime.now(timezone.utc),
        ))
        s.add(ScheduledUpload(
            account_id=acct_id, source_type="local", source_ref="clip2.mp4",
            title="pending job", scheduled_for=datetime.now(timezone.utc) + timedelta(hours=1),
            status="pending",
        ))
        s.commit()
    data = client.get("/api/activity/status").json()
    assert len(data["current"]["uploads"]) == 1
    up = data["current"]["uploads"][0]
    assert up["username"] == "alice" and up["title"] == "running job" and up["stale"] is False
    assert data["queue"]["uploads_pending"] == 1
    assert data["queue"]["uploads_running"] == 1


def test_status_last_success_and_errors(engine, client):
    activity_log.record(source="schedule", level="success", account="alice", message="published")
    activity_log.record(source="upload", level="error", account="bob", message="boom")
    data = client.get("/api/activity/status").json()
    assert data["last_success"]["message"] == "published"
    assert data["recent_errors"][0]["message"] == "boom"


def test_schedule_create_records_event(client, engine):
    _account(engine)
    r = client.post("/api/schedules", json={
        "username": "alice",
        "source_type": "youtube",
        "source_ref": "https://youtu.be/abc123",
        "title": "sched test",
        "scheduled_for": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
        "options": {},
    })
    assert r.status_code == 201, r.text
    events = client.get("/api/activity/events", params={"source": "schedule"}).json()["events"]
    assert any("sched test" in e["message"] for e in events)


def test_video_link_bulk_records_per_account(engine, client):
    for name in ("alice", "bob"):
        _account(engine, name)
    when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    r = client.post("/api/video-link-tasks/bulk", json={"tasks": [
        {"account_id": 1, "video_url": "https://www.tiktok.com/@creator/video/123456789", "scheduled_for": when},
        {"account_id": 2, "video_url": "https://www.tiktok.com/@creator/video/987654321", "scheduled_for": when},
    ]})
    assert r.status_code == 201, r.text
    events = client.get("/api/activity/events", params={"source": "video_link"}).json()["events"]
    accounts = {e["account"] for e in events}
    assert {"alice", "bob"} <= accounts
    assert all(e["ref"].startswith("video_link:") for e in events)
