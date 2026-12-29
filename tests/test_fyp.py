from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

import api.db as api_db
from api.models import Account, FYPConfig, FYPSession
from api.services.fyp.state import transition
from api.services.fyp.vpn import VPNStatus, require_vpn_ready, VPNVerificationError
from api.services.fyp import worker as fyp_worker


@pytest.fixture
def engine(tmp_path):
    eng = api_db.make_engine(f"sqlite:///{tmp_path / 'test.db'}")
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


def _account(db, name="fypacct", valid=True):
    acct = Account(username=name, has_valid_session=valid)
    db.add(acct); db.commit(); db.refresh(acct)
    return acct


def test_profile_wait_uses_startup_grace_and_reports_real_reason(monkeypatch):
    from api.services.novnc_client import BrowserOwnerError
    assert fyp_worker.PROFILE_STARTUP_GRACE_SECONDS >= 120

    class FakeBrowser:
        @staticmethod
        def profile_status(account):
            return {"status": "starting", "dns_ready": False, "error": None}
    monkeypatch.setattr(fyp_worker, "fyp_browser", FakeBrowser)
    monkeypatch.setattr(fyp_worker, "PROFILE_STARTUP_GRACE_SECONDS", 0.2)
    with pytest.raises(BrowserOwnerError) as exc:
        fyp_worker._wait_profile_active(object(), 0.6)
    assert "dns_ready=false" in str(exc.value)


def test_profile_wait_fails_fast_on_a_real_worker_error(monkeypatch):
    from api.services.novnc_client import BrowserOwnerError

    class FakeBrowser:
        @staticmethod
        def profile_status(account):
            return {"status": "failed", "error": "VPN worker exited - reason: handshake timeout"}
    monkeypatch.setattr(fyp_worker, "fyp_browser", FakeBrowser)
    with pytest.raises(BrowserOwnerError) as exc:
        fyp_worker._wait_profile_active(object(), 5)
    assert "handshake timeout" in str(exc.value)


def test_bulk_start_skips_instagram_and_running_accounts(client, engine, monkeypatch):
    from sqlmodel import Session
    monkeypatch.setattr(fyp_worker, "reconcile_once", lambda: 0)
    with Session(api_db.engine) as db:
        a = _account(db, "bulk-a"); b = _account(db, "bulk-b")
        ig = Account(username="bulk-ig", has_valid_session=True, platform="instagram")
        db.add(ig); db.commit(); db.refresh(ig)
        db.add(FYPSession(id="c" * 32, account_id=b.id, status="scrolling")); db.commit()
        ids = [a.id, b.id, ig.id]
    r = client.post("/api/fyp/sessions/bulk", json={"account_ids": ids})
    assert r.status_code == 201, r.text
    body = r.json()
    assert [s["account_id"] for s in body["created"]] == [ids[0]]
    reasons = {f["account_id"]: f["reason"] for f in body["failed"]}
    assert "already scrolling" in reasons[ids[1]] and "Instagram" in reasons[ids[2]]
    accounts = {x["id"]: x for x in client.get("/api/fyp/overview").json()["accounts"]}
    assert accounts[ids[2]]["platform"] == "instagram"


def test_state_machine_rejects_invalid_transition():
    s = FYPSession(id="a" * 32, account_id=1, status="queued")
    transition(s, "validating")
    with pytest.raises(ValueError):
        transition(s, "scrolling")
    transition(s, "checking_vpn")
    transition(s, "starting_browser")
    transition(s, "opening_fyp")
    transition(s, "scrolling")
    transition(s, "paused")
    transition(s, "scrolling")
    transition(s, "stopping")
    transition(s, "stopped")


def test_vpn_gate_is_fail_closed_and_fresh():
    now = datetime.now(timezone.utc)
    stale = VPNStatus(now - timedelta(seconds=61), True, True, "1.2.3.4", "w", True, True, True, True)
    with pytest.raises(VPNVerificationError):
        require_vpn_ready(type("P", (), {"inspect": lambda self, account_id: stale})(), 1)
    ready = VPNStatus(now, True, True, "1.2.3.4", "w", True, True, True, True)
    assert require_vpn_ready(type("P", (), {"inspect": lambda self, account_id: ready})(), 1).ready


class _FakeBrowser:
    def __init__(self):
        self.scrolls = 0
    def validate_target(self, url): return url
    def is_staging_target(self, url): return "staging" in url
    def ensure_profile_open(self, account, session_id=None): return {"status": "active", "session_id": session_id}
    def profile_status(self, account): return {"status": "active"}
    def command(self, username, action, payload=None, timeout=15.0):
        if action == "scroll":
            self.scrolls += 1
            return {"ok": True, "scroll_count": self.scrolls, "videos_encountered": 1, "scroll_y": self.scrolls * 900}
        return {"ok": True}


def test_worker_completes_staging_session_on_video_limit(engine):
    from sqlmodel import Session
    with Session(api_db.engine) as db:
        acct = _account(db)
        config = FYPConfig(name="fast", duration_seconds=30, max_videos=1, scroll_interval_ms=250)
        db.add(config); db.commit(); db.refresh(config)
        session = FYPSession(id="b" * 32, account_id=acct.id, config_id=config.id, status="scrolling",
                             target_url="http://127.0.0.1:7900/staging/fyp", started_at=api_db.now_utc())
        db.add(session); db.commit()
    fake = _FakeBrowser()
    fyp_worker.run_session("b" * 32, provider=None, browser=fake)
    with Session(api_db.engine) as db:
        row = db.get(FYPSession, "b" * 32)
        assert row.status == "completed"
        assert row.videos_encountered == 1
        assert row.scrolls == 1


def test_api_session_idempotency_and_active_conflict(client, engine, monkeypatch):
    monkeypatch.setattr("api.routers.fyp.fyp_worker.reconcile_once", lambda: 0)
    from sqlmodel import Session
    with Session(api_db.engine) as db:
        acct = _account(db, "apiacct")
        acct_id = acct.id
    r = client.post("/api/fyp/sessions", json={"account_id": acct_id, "target_url": "http://127.0.0.1:7900/staging/fyp", "idempotency_key": "k1"})
    assert r.status_code == 201, r.text
    sid = r.json()["session"]["id"]
    assert r.json()["session"]["status"] == "queued"
    r2 = client.post("/api/fyp/sessions", json={"account_id": acct_id, "target_url": "http://127.0.0.1:7900/staging/fyp", "idempotency_key": "k1"})
    assert r2.status_code == 201 and r2.json()["session"]["id"] == sid and r2.json()["idempotent_replay"]
    r3 = client.post("/api/fyp/sessions", json={"account_id": acct_id, "target_url": "http://127.0.0.1:7900/staging/fyp"})
    assert r3.status_code == 409


def test_worker_pause_resume_stop(engine):
    import threading
    import time
    from sqlmodel import Session

    sid = "c" * 32
    with Session(api_db.engine) as db:
        acct = _account(db, "pauseacct")
        config = FYPConfig(name="pause", duration_seconds=30, max_videos=1000, scroll_interval_ms=250)
        db.add(config); db.commit(); db.refresh(config)
        session = FYPSession(id=sid, account_id=acct.id, config_id=config.id, status="queued",
                             target_url="http://127.0.0.1:7900/staging/fyp")
        db.add(session); db.commit()

    fake = _FakeBrowser()
    thread = threading.Thread(target=fyp_worker.run_session, args=(sid,), kwargs={"browser": fake}, daemon=True)
    thread.start()

    def state():
        with Session(api_db.engine) as db:
            row = db.get(FYPSession, sid)
            return row.status, row.scrolls

    deadline = time.time() + 10
    while time.time() < deadline:
        st, sc = state()
        if st == "scrolling" and sc >= 1:
            break
        time.sleep(0.1)
    assert state()[0] == "scrolling"

    fyp_worker.request_action(sid, "pause")
    time.sleep(0.8)
    _, sc1 = state(); time.sleep(0.8); st2, sc2 = state()
    assert st2 == "paused" and sc2 == sc1

    fyp_worker.request_action(sid, "resume")
    time.sleep(1.0)
    st3, sc3 = state()
    assert st3 == "scrolling" and sc3 > sc2

    fyp_worker.request_action(sid, "stop")
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert state()[0] == "stopped"
