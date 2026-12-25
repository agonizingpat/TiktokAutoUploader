import threading
import time

import pytest
from fastapi.testclient import TestClient

from autotok.errors import LoginError
from novnc import control_server as cs


@pytest.fixture
def client(monkeypatch):
    cs._state = cs._BrowserState()
    with cs._profiles_lock:
        cs._profiles = {}
    posted = []

    class FakeHttp:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def post(self, url, json, headers=None):
            assert headers == {"X-Requested-With": "autotok"}
            posted.append((url, json))

            class R:
                def raise_for_status(self):
                    pass

            return R()

    monkeypatch.setattr(cs.httpx, "Client", FakeHttp)
    c = TestClient(cs.app)
    c.posted = posted
    return c


def _wait_for(client, sid, status, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/browser/status/{sid}")
        if r.status_code == 200 and r.json()["status"] == status:
            return r.json()
        time.sleep(0.02)
    raise AssertionError(f"never reached {status}: {r.json()}")


def test_login_posts_cookies_ua_and_proxy(client, monkeypatch):
    seen = {}

    def fake_open(*, proxy, timeout, should_stop):
        seen["proxy"] = proxy
        return [{"name": "sessionid", "value": "s"}], "UA/2"

    monkeypatch.setattr(cs, "open_login_session", fake_open)
    r = client.post("/browser/start", json={"session_id": "post-a", "username": "u",
                                            "callback_url": "http://api/cb?token=t",
                                            "proxy": "http://p.example:1"})
    assert r.status_code == 202
    _wait_for(client, "post-a", "completed")
    assert seen["proxy"] == "http://p.example:1"
    assert client.posted == [("http://api/cb?token=t", {"cookies": [{"name": "sessionid", "value": "s"}],
                                                        "user_agent": "UA/2", "proxy": "http://p.example:1"})]


def test_one_login_at_a_time_and_cancel(client, monkeypatch):
    started, finished = threading.Event(), threading.Event()

    def blocking_open(*, proxy, timeout, should_stop):
        started.set()
        try:
            while not should_stop():
                time.sleep(0.01)
            raise LoginError("login cancelled")
        finally:
            finished.set()

    monkeypatch.setattr(cs, "open_login_session", blocking_open)
    client.post("/browser/start", json={"session_id": "slot-a", "username": "u", "callback_url": "x"})
    assert started.wait(5)
    busy = client.post("/browser/start", json={"session_id": "slot-b", "username": "u", "callback_url": "x"})
    assert busy.status_code == 409
    assert client.delete("/browser/slot-a").status_code == 204
    assert client.get("/browser/status/slot-a").status_code == 404
    # a new login can start right away
    monkeypatch.setattr(cs, "open_login_session", lambda **k: ([{"name": "sessionid", "value": "s"}], "UA"))
    assert client.post("/browser/start", json={"session_id": "slot-c", "username": "u",
                                               "callback_url": "x"}).status_code == 202
    _wait_for(client, "slot-c", "completed")
    # the cancelled worker stops by itself and doesn't touch the newer session
    assert finished.wait(5)
    time.sleep(0.05)
    assert client.get("/browser/status/slot-c").json()["status"] == "completed"


def test_failure_is_reported(client, monkeypatch):
    def failing_open(**k):
        raise LoginError("timed out after 600s waiting for TikTok login")

    monkeypatch.setattr(cs, "open_login_session", failing_open)
    client.post("/browser/start", json={"session_id": "fail-a", "username": "u", "callback_url": "x"})
    body = _wait_for(client, "fail-a", "failed")
    assert "timed out" in body["error"] and not client.posted


def test_persistent_profile_open_reuses_and_closes(client, monkeypatch):
    started = threading.Event()

    class FakeAccount:
        has_session = True
        cookies = [{"name": "sessionid", "value": "saved"}]

    class FakeStore:
        def load(self, username):
            assert username == "creator_one"
            return FakeAccount()

    monkeypatch.setattr(cs, "AccountStore", FakeStore)

    def fake_worker(username, sid, callback_url, callback_token, stop):
        assert callback_url.startswith("http://api:8000/")
        assert len(callback_token) >= 32
        cs._set_profile_state(username, sid, "active")
        started.set()
        stop.wait(3)
        cs._set_profile_state(username, sid, "closed")

    monkeypatch.setattr(cs, "_profile_worker", fake_worker)
    first = client.post("/browser/profile/open", json={
        "username": "creator_one", "session_id": "a" * 32,
        "callback_url": "http://api:8000/api/accounts/1/browser-profile/sync?session_id=" + "a" * 32,
        "callback_token": "t" * 64,
    })
    assert first.status_code == 202
    assert started.wait(2)
    second = client.post("/browser/profile/open", json={
        "username": "creator_one", "session_id": "b" * 32,
        "callback_url": "http://api:8000/api/accounts/1/browser-profile/sync?session_id=" + "b" * 32,
        "callback_token": "u" * 64,
    })
    assert second.status_code == 202
    assert second.json()["reused"] is True
    assert second.json()["session_id"] == first.json()["session_id"]

    closed = client.delete("/browser/profile/creator_one")
    assert closed.status_code == 202
    deadline = time.time() + 2
    while time.time() < deadline:
        rows = client.get("/browser/profiles").json()["profiles"]
        if rows and rows[0]["status"] == "closed":
            break
        time.sleep(0.02)
    assert rows[0]["status"] == "closed"


def test_persistent_profile_can_open_without_tiktok_session(client, monkeypatch):
    class FakeAccount:
        has_session = False
        cookies = []

    class FakeStore:
        def load(self, username):
            return FakeAccount()

    monkeypatch.setattr(cs, "AccountStore", FakeStore)
    started = threading.Event()
    def fake_worker(username, sid, callback_url, callback_token, stop):
        started.set()
        cs._set_profile_state(username, sid, "active")
        stop.wait(1)
    monkeypatch.setattr(cs, "_profile_worker", fake_worker)
    response = client.post("/browser/profile/open", json={
        "username": "creator_two", "session_id": "c" * 32,
        "callback_url": "http://api:8000/api/accounts/2/browser-profile/sync?session_id=" + "c" * 32,
        "callback_token": "v" * 64,
    })
    assert response.status_code == 202
    assert started.wait(1)


def test_account_cookie_conversion_for_playwright():
    class FakeAccount:
        cookies = [
            {"name": "sessionid", "value": "secret", "domain": "www.tiktok.com", "path": "/", "secure": True},
            {"name": "other", "value": "x", "domain": ".example.com", "path": "/"},
        ]

    cookies = cs._account_cookies(FakeAccount())
    assert len(cookies) == 1
    assert cookies[0]["name"] == "sessionid"
    assert cookies[0]["value"] == "secret"
    assert cookies[0]["domain"] == ".tiktok.com"
    assert cookies[0]["secure"] is True


def test_cookie_fingerprint_tracks_non_session_cookie_changes():
    from novnc.control_server import _cookie_fingerprint

    base = [
        {"name": "sessionid", "value": "session-a", "domain": ".tiktok.com", "path": "/"},
        {"name": "ttwid", "value": "device-a", "domain": ".tiktok.com", "path": "/"},
    ]
    changed = [dict(base[0]), dict(base[1], value="device-b")]
    assert _cookie_fingerprint(base) == _cookie_fingerprint(list(reversed(base)))
    assert _cookie_fingerprint(base) != _cookie_fingerprint(changed)
