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
