"""VPN pool logging, live-login adoption, import groups, VPN state and video step checks."""
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, select

import api.db as api_db


@pytest.fixture
def engine(tmp_path):
    eng = api_db.make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    old = api_db.engine
    api_db.override_engine(eng)
    api_db.init_db()
    yield eng
    api_db.override_engine(old)
    SQLModel.metadata.drop_all(eng)


def _events(eng):
    from api.models_activity import ActivityEvent
    with Session(eng) as s:
        return [e.message for e in s.exec(select(ActivityEvent)).all()]


def _account(eng, **kw):
    from api.models import Account
    with Session(eng) as s:
        a = Account(username=kw.pop("username", "p1"), cookie_path="", **kw)
        s.add(a)
        s.commit()
        s.refresh(a)
        s.expunge(a)
        return a


def test_classify_confgen_error():
    from api.services.vpn_pool import classify_confgen_error as c
    assert c("Error: maximum number of devices reached (device limit)") == "Proton device limit reached"
    assert c("HTTP 401 Unauthorized") == "Proton rejected the credentials"
    assert c("dial tcp: i/o timeout") == "could not reach the Proton API"
    assert c("something odd") == "Proton API error"


def test_provision_logs_missing_confgen(engine, monkeypatch):
    from api.services import vpn_pool
    monkeypatch.setattr(vpn_pool, "CONFGEN_BIN", "/nonexistent/confgen")
    assert "protonvpn-wg-confgen" in vpn_pool.provision_problem()
    assert vpn_pool.provision_config("p1") is None
    assert any("cannot create a new Proton config" in m for m in _events(engine))


def test_auto_assign_logs_every_failure(engine, monkeypatch):
    from api.models import Account
    from api.services import vpn_pool
    monkeypatch.setattr(vpn_pool, "_pool_config_ids", lambda: [])
    monkeypatch.setattr(vpn_pool, "CREDS_FILE", vpn_pool.Path("/nonexistent/proton.env"))
    monkeypatch.setattr(vpn_pool, "CONFGEN_BIN", __file__)  # pretend confgen is installed
    with Session(engine) as s:
        acct = Account(username="p2", cookie_path="")
        assert vpn_pool.auto_assign(acct, s) is False
    msgs = _events(engine)
    assert any("pool is empty" in m for m in msgs)
    assert any("credentials file" in m for m in msgs)
    assert any("machine's own IP" in m for m in msgs)


def test_auto_assign_uses_free_pool_config(engine, monkeypatch):
    from api.models import Account
    from api.services import vpn_pool
    monkeypatch.setattr(vpn_pool, "_pool_config_ids", lambda: ["a" * 32, "b" * 32])
    _account(engine, username="taken", vpn_config_id="a" * 32)
    with Session(engine) as s:
        acct = Account(username="p3", cookie_path="")
        assert vpn_pool.auto_assign(acct, s) is True
        assert acct.vpn_config_id == "b" * 32
    assert any("assigned free pool config bbbbbbbb" in m for m in _events(engine))


def test_backfill_assigns_existing_accounts(engine, monkeypatch):
    from api.models import Account
    from api.services import vpn_pool
    monkeypatch.setattr(vpn_pool, "_pool_config_ids", lambda: ["c" * 32])
    _account(engine, username="old")
    with Session(engine) as s:
        out = vpn_pool.backfill_missing(s)
    assert out["assigned"] == ["old"]
    with Session(engine) as s:
        assert s.exec(select(Account)).first().vpn_config_id == "c" * 32


def test_adopt_live_session_after_manual_login(engine):
    from api.models import Account
    from api.services import login_verifier as lv
    acct = _account(engine, session_fingerprint="0" * 64, expected_uid="111")
    check = {"cookie_present": True, "session_matches_import": False, "live_session_hash": "f" * 64,
             "account_info": {"user_id": "999888", "username": "me"}}
    patched = lv.adopt_live_session(acct, check)
    assert patched["session_matches_import"] is True
    status, _, identity = lv.classify(patched, acct.expected_uid)
    assert status == lv.LOGIN_VERIFIED and identity == "me"
    with Session(engine) as s:
        row = s.get(Account, acct.id)
        assert row.session_fingerprint == "f" * 64 and row.expected_uid == "999888"
    assert any("adopted" in m for m in _events(engine))


def test_adopt_ignores_logged_out_browser(engine):
    from api.services import login_verifier as lv
    acct = _account(engine, session_fingerprint="0" * 64)
    check = {"cookie_present": True, "session_matches_import": False, "live_session_hash": "f" * 64,
             "account_info": {"message": "error", "error_code": 8}}
    assert lv.adopt_live_session(acct, check) is check


def test_summarize_has_no_secrets():
    from api.services.login_verifier import summarize
    text = summarize({"cookie_present": True, "session_matches_import": True, "tiktok_cookie_count": 12,
                      "live_session_hash": "f" * 64, "login_button_visible": False,
                      "account_info": {"http_status": 200, "message": "success", "user_id": "42", "username": "me"}})
    assert "f" * 64 not in text and "username=me" in text and "user id=yes" in text


def test_reset_stale_clears_pending(engine):
    from api.models import Account
    from api.services import login_verifier as lv
    acct = _account(engine, login_status=lv.PENDING)
    assert lv.reset_stale() == 1
    with Session(engine) as s:
        assert s.get(Account, acct.id).login_status == lv.VERIFICATION_UNAVAILABLE


def test_import_group_named_after_file(engine):
    from api.models_account_groups import AccountGroup, AccountGroupMember
    from api.routers.accounts import _import_group
    a = _account(engine, username="1")
    b = _account(engine, username="2")
    with Session(engine) as s:
        g = _import_group(s, "uploads/cookies2.zip", "zip", [a.id, b.id])
        again = _import_group(s, "cookies2.zip", "zip", [a.id])
        blank = _import_group(s, "", "json", [b.id])
    assert g["name"] == "cookies2" and again["id"] == g["id"]
    assert blank["name"] == "json-1"
    with Session(engine) as s:
        members = {m.account_id for m in s.exec(
            select(AccountGroupMember).where(AccountGroupMember.group_id == g["id"])).all()}
        assert members == {a.id, b.id}
        assert {x.name for x in s.exec(select(AccountGroup)).all()} == {"cookies2", "json-1"}


def test_vpn_state_records_exit_ip_and_error(engine):
    from api.models import Account
    from api.services import vpn_state
    acct = _account(engine, vpn_config_id="d" * 32)
    vpn_state.record([{"account_id": acct.id, "vpn_status": "connected", "vpn_ip": "203.0.113.7"}])
    vpn_state.record([{"account_id": acct.id, "status": "failed", "vpn_status": "stopped",
                       "error": "VPN worker exited - reason: VPN worker startup failed: handshake timeout"}])
    with Session(engine) as s:
        row = s.get(Account, acct.id)
        assert row.vpn_ip == "203.0.113.7" and "handshake timeout" in row.vpn_error
    msgs = _events(engine)
    assert any("exit IP 203.0.113.7" in m for m in msgs)
    assert any("handshake timeout" in m for m in msgs)


def _video_row(acct, action):
    return SimpleNamespace(id=1, account_id=acct.id, action_type=action,
                           video_url="https://www.tiktok.com/@a/video/123")


def test_video_task_requires_own_vpn(engine):
    from scheduler import worker
    acct = _account(engine, has_valid_session=True)
    ok, msg, _ = worker.run_video_link_task(_video_row(acct, "like"))
    assert not ok and "Proton VPN" in msg


def test_video_task_skipped_like_is_a_failure(engine, monkeypatch):
    from scheduler import worker
    acct = _account(engine, has_valid_session=True, vpn_config_id="e" * 32)
    monkeypatch.setattr(worker.fyp_browser, "profile_status",
                        lambda a: {"status": "active", "session_id": "s" * 32, "vpn_ip": "198.51.100.4"})
    monkeypatch.setattr(worker.fyp_browser, "command", lambda *a, **k: {"ok": True, "like_result": "skipped"})
    ok, msg, _ = worker.run_video_link_task(_video_row(acct, "like"))
    assert not ok and "like was not confirmed" in msg
    msgs = _events(engine)
    assert any("exit IP 198.51.100.4" in m for m in msgs)
    assert any("like step: skipped" in m for m in msgs)


def test_wait_for_dns_retries_until_resolver_ready():
    from vpn_worker.bootstrap import wait_for_dns
    calls = {"n": 0}

    def resolve(host, port):
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("Name or service not known")

    ok, err = wait_for_dns(resolve=resolve, fetch=lambda u: 200, sleep=lambda s: None, budget=15)
    assert ok and err == "" and calls["n"] == 3


def test_wait_for_dns_gives_up_with_reason():
    import time as _time
    from vpn_worker.bootstrap import wait_for_dns

    def resolve(host, port):
        raise OSError("ERR_NAME_NOT_RESOLVED")

    start = _time.monotonic()
    ok, err = wait_for_dns(resolve=resolve, fetch=lambda u: 200, sleep=_time.sleep, budget=1.0)
    assert not ok and "ERR_NAME_NOT_RESOLVED" in err and _time.monotonic() - start < 3


def test_manager_startup_grace_age():
    pytest.importorskip("docker")
    pytest.importorskip("websockets")
    from datetime import datetime, timezone
    from vpn_manager.app import STARTUP_GRACE_SECONDS, _container_age
    c = SimpleNamespace(attrs={"State": {"StartedAt": "2026-12-28T12:00:00.123456789Z"}})
    now = datetime(2026, 12, 28, 12, 1, 0, tzinfo=timezone.utc).timestamp()
    assert _container_age(c, now) == 60 and 60 < STARTUP_GRACE_SECONDS
    assert _container_age(SimpleNamespace(attrs={}), now) is None


def test_run_all_continues_after_a_crash(engine, monkeypatch):
    from api.services import login_verifier as lv
    seen = []

    def fake(account_id):
        seen.append(account_id)
        if account_id == 1:
            raise RuntimeError("boom")
        return lv.LOGIN_VERIFIED

    monkeypatch.setattr(lv, "verify_account", fake)
    lv._run_all([1, 2, 3])
    assert seen == [1, 2, 3]
    msgs = _events(engine)
    assert any("profile 3 of 3" in m for m in msgs) and any("continuing with the rest" in m for m in msgs)


def test_vpn_state_refreshes_checked_time(engine):
    from datetime import timedelta
    from api.db import now_utc
    from api.models import Account
    from api.services import vpn_state
    acct = _account(engine, vpn_config_id="d" * 32, vpn_status="connected", vpn_ip="203.0.113.7",
                    vpn_checked_at=now_utc() - timedelta(minutes=10))
    vpn_state.record([{"account_id": acct.id, "vpn_status": "connected", "vpn_ip": "203.0.113.7"}])
    with Session(engine) as s:
        row = s.get(Account, acct.id)
        age = (now_utc().replace(tzinfo=None) - row.vpn_checked_at.replace(tzinfo=None)).total_seconds()
        assert age < 30



# ---------------------------------------------------------------- import batch

def _cookie_json(sid, site="tiktok", uid=None):
    import json
    domain = ".tiktok.com" if site == "tiktok" else ".instagram.com"
    cookies = [{"name": "sessionid", "value": sid, "domain": domain, "path": "/"}]
    if uid:
        cookies.append({"name": "ds_user_id", "value": uid, "domain": domain, "path": "/"})
    return json.dumps(cookies).encode()


def _zip(files):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


@pytest.fixture
def client(engine):
    from fastapi.testclient import TestClient
    from api.main import create_app
    with TestClient(create_app(), base_url="http://localhost", headers={"X-Requested-With": "autotok"}) as c:
        yield c


def test_import_dedupes_by_identity_not_count(client, engine):
    """7 existing + a file with 3 of them and 5 genuinely new: exactly 5 are created."""
    first = _zip({f"a{i}.json": _cookie_json(f"sess-old-{i}") for i in range(1, 8)})
    r = client.post("/api/accounts/import-zip/commit?verify=false", files={"file": ("first.zip", first, "application/zip")})
    assert r.status_code == 201 and r.json()["imported_count"] == 7
    mixed = {f"old{i}.json": _cookie_json(f"sess-old-{i}") for i in (2, 4, 6)}
    mixed.update({f"new{i}.json": _cookie_json(f"sess-new-{i}") for i in range(1, 6)})
    r = client.post("/api/accounts/import-zip/commit?verify=false&group_name=Batch%20B&surname=Smith",
                    files={"file": ("second.zip", _zip(mixed), "application/zip")})
    body = r.json()
    assert body["imported_count"] == 5 and body["already_imported_count"] == 3
    skipped = [x for x in body["results"] if x["status"] == "already_imported"]
    assert all("identical sessionid" in x["reason"] for x in skipped)
    assert body["group"]["name"] == "Batch B"
    from api.models import Account
    with Session(engine) as s:
        new = [a for a in s.exec(select(Account)).all() if a.surname == "Smith"]
        assert len(new) == 5


def test_instagram_cookies_detected_as_instagram():
    from api.services import zip_cookie_importer as z
    report = z.scan_zip_bytes(_zip({"ig.json": _cookie_json("ig-sess", site="instagram", uid="4242")}))
    assert len(report.candidates) == 1
    cand = report.candidates[0]
    assert cand.platform == "instagram" and cand.expected_uid == "4242"


def test_unique_display_name_suffixes_per_platform(engine):
    from api.services.profile_names import unique_display_name
    _account(engine, username="1", display_name="sam")
    _account(engine, username="2", display_name="sam-2")
    _account(engine, username="3", display_name="sam", platform="instagram")
    with Session(engine) as s:
        assert unique_display_name(s, "tiktok", "sam") == "sam-3"
        assert unique_display_name(s, "instagram", "other") == "other"
    assert any("shown as 'sam-3'" in m for m in _events(engine))


def test_open_on_vps_requires_config(client, engine, monkeypatch):
    monkeypatch.delenv("AUTOTOK_VPS_API_URL", raising=False)
    acct = _account(engine, username="9")
    r = client.post(f"/api/accounts/{acct.id}/browser-profile/open-vps")
    assert r.status_code == 400 and "AUTOTOK_VPS_API_URL" in r.json()["detail"]


def test_open_on_vps_unreachable_is_an_error(client, engine, monkeypatch):
    monkeypatch.setenv("AUTOTOK_VPS_API_URL", "http://127.0.0.1:9")
    acct = _account(engine, username="10")
    r = client.post(f"/api/accounts/{acct.id}/browser-profile/open-vps")
    assert r.status_code == 502 and "unreachable" in r.json()["detail"]


def _fake_browser_service(monkeypatch, profiles, open_result=None):
    from api.services import novnc_client, vpn_manager_client
    opened = {}
    monkeypatch.setattr(novnc_client, "profile_browsers", profiles)
    monkeypatch.setattr(vpn_manager_client, "profile_browsers", lambda: {"profiles": []})

    def fake_open(username, *, session_id, **_kw):
        opened["sid"] = session_id
        return open_result or {"username": username, "session_id": session_id, "status": "starting"}
    monkeypatch.setattr(novnc_client, "open_profile", fake_open)
    return opened


def test_open_clears_stale_session_marker_and_proceeds(client, engine, monkeypatch):
    acct = _account(engine, username="20", browser_session_id="stale" * 4)
    opened = _fake_browser_service(monkeypatch, lambda: {"profiles": []})
    r = client.post(f"/api/accounts/{acct.id}/browser-profile/open")
    assert r.status_code == 202, r.text
    assert opened["sid"] != "stale" * 4
    assert any("stale browser session marker" in m for m in _events(engine))


def test_open_adopts_own_live_browser_after_drift(client, engine, monkeypatch):
    acct = _account(engine, username="21")
    live = "l" * 32
    opened = _fake_browser_service(monkeypatch, lambda: {"profiles": [{"username": "21", "session_id": live, "status": "active"}]})
    r = client.post(f"/api/accounts/{acct.id}/browser-profile/open")
    assert r.status_code == 202, r.text
    assert opened["sid"] == live and r.json()["vnc_url"].endswith(f"session={live}")


def test_open_waits_for_a_closing_browser(client, engine, monkeypatch):
    from api.routers import accounts as accounts_router
    monkeypatch.setattr(accounts_router, "_CLOSING_POLL_SECONDS", 0.01)
    acct = _account(engine, username="22")
    calls = {"n": 0}

    def profiles():
        calls["n"] += 1
        return {"profiles": [{"username": "22", "session_id": "x" * 32,
                              "status": "stopping" if calls["n"] < 3 else "closed"}]}
    _fake_browser_service(monkeypatch, profiles)
    r = client.post(f"/api/accounts/{acct.id}/browser-profile/open")
    assert r.status_code == 202, r.text
    assert calls["n"] >= 3


def test_open_conflicts_only_on_a_different_unusable_session(client, engine, monkeypatch):
    acct = _account(engine, username="23")
    _fake_browser_service(monkeypatch, lambda: {"profiles": []},
                          open_result={"username": "23", "session_id": "o" * 32, "status": "stopping"})
    r = client.post(f"/api/accounts/{acct.id}/browser-profile/open")
    assert r.status_code == 409


def test_video_task_refuses_instagram(engine):
    from scheduler import worker
    acct = _account(engine, has_valid_session=True, vpn_config_id="f" * 32, platform="instagram")
    ok, msg, _ = worker.run_video_link_task(_video_row(acct, "save"))
    assert not ok and "TikTok" in msg
