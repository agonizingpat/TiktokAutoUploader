"""ZIP -> independent TikTok session import. All auth values are fake."""
import io
import json
import time
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel

import api.db as api_db
from api.models import Account as AccountRow
from api.services import login_verifier as lv
from api.services import zip_cookie_importer as zci
from autotok import Account, AccountStore

FUTURE = int(time.time()) + 86400 * 90


@pytest.fixture(autouse=True)
def isolated_autotok_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOTOK_HOME", str(tmp_path / "autotok"))
    monkeypatch.setenv("AUTOTOK_VIDEOS_DIR", str(tmp_path / "videos"))


@pytest.fixture
def engine(tmp_path):
    eng = api_db.make_engine(f"sqlite:///{tmp_path / 'zip.db'}")
    old = api_db.engine
    api_db.override_engine(eng)
    api_db.init_db()
    yield eng
    api_db.override_engine(old)
    SQLModel.metadata.drop_all(eng)


@pytest.fixture
def verify_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(lv, "schedule", lambda ids, runner=None: calls.append(list(ids)) or list(ids))
    return calls


@pytest.fixture
def client(engine, verify_calls):
    from api.main import create_app
    with TestClient(create_app(), base_url="http://localhost", headers={"X-Requested-With": "autotok"}) as c:
        yield c


def _zip(entries, compression=zipfile.ZIP_DEFLATED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as z:
        for name, value in entries.items():
            z.writestr(name, value)
    return out.getvalue()


def session_jar(sid, uid="7000000000000000001", *, extra_uids=(), expires=FUTURE, others=True):
    """A realistic single-login TikTok export (Chrome extension format)."""
    pairs = [f"{uid}:{sid}"] + [f"{u}:other{u[-3:]}" for u in extra_uids]
    jar = [
        {"name": "sessionid", "value": sid, "domain": ".tiktok.com", "path": "/", "expirationDate": expires + 0.5,
         "hostOnly": False, "httpOnly": True, "secure": True, "sameSite": "no_restriction", "session": False},
        {"name": "sessionid_ss", "value": sid, "domain": ".tiktok.com", "path": "/", "expirationDate": expires, "secure": True},
        {"name": "sid_tt", "value": sid, "domain": ".tiktok.com", "path": "/", "expirationDate": expires},
        {"name": "sid_guard", "value": f"{sid}%7C1700000000%7C15552000%7CMon", "domain": ".tiktok.com", "path": "/", "expirationDate": expires},
        {"name": "uid_tt", "value": f"uidtt-{sid}", "domain": ".tiktok.com", "path": "/", "expirationDate": expires},
        {"name": "multi_sids", "value": "%7C".join(p.replace(":", "%3A") for p in pairs), "domain": ".tiktok.com", "path": "/", "expirationDate": expires},
        {"name": "tt-target-idc", "value": "useast5", "domain": ".tiktok.com", "path": "/", "expirationDate": expires},
        {"name": "ttwid", "value": "tw", "domain": "www.tiktok.com", "path": "/", "hostOnly": True, "session": True},
        {"name": "msToken", "value": "ms", "domain": ".tiktok.com", "path": "/", "expirationDate": expires},
    ]
    if others:
        jar += [{"name": "sessionid", "value": "google-not-tiktok", "domain": ".google.com", "path": "/"},
                {"name": "NID", "value": "n", "domain": ".google.com", "path": "/"}]
    return jar


def post(client, path, blob, **params):
    return client.post(path, params=params, files={"file": ("cookies.zip", blob, "application/zip")})


# ------------------------------------------------------------------ scanner

def test_one_session_one_candidate_and_counts():
    r = zci.scan_zip_bytes(_zip({"cookies.json": json.dumps(session_jar("s1"))}))
    assert r.json_files_found == 1 and len(r.candidates) == 1
    assert r.cookie_records_found == 11 and r.tiktok_cookie_records == 9 and len(r.domains) == 3
    c = r.candidates[0]
    assert c.expected_uid == "7000000000000000001"
    assert all(zci.is_tiktok_domain(x["domain"]) for x in c.cookies)  # google cookies never imported
    assert {x["name"] for x in c.cookies} >= {"sessionid", "sid_guard", "multi_sids", "ttwid"}


def test_six_separate_json_files_are_six_sessions():
    files = {f"acc{i}/cookies.json": json.dumps(session_jar(f"sid{i}", f"70000000000000000{i:02d}")) for i in range(1, 7)}
    r = zci.scan_zip_bytes(_zip(files))
    assert len(r.candidates) == 6
    assert len({c.session_fingerprint for c in r.candidates}) == 6
    for c in r.candidates:  # each candidate holds only its own login
        assert len({x["value"] for x in c.cookies if x["name"] in ("sessionid", "sid_tt", "sessionid_ss")}) == 1


def test_six_session_objects_in_one_json_are_six_sessions():
    data = {"accounts": [{"username": f"user{i}", "cookies": session_jar(f"obj{i}", f"71{i:017d}")} for i in range(6)]}
    r = zci.scan_zip_bytes(_zip({"all.json": json.dumps(data)}))
    assert len(r.candidates) == 6
    assert [c.account_hint for c in r.candidates] == [f"user{i}" for i in range(6)]


def test_flat_array_with_many_multi_sids_is_split_per_account():
    extra = [f"72{i:017d}" for i in range(5)]
    r = zci.scan_zip_bytes(_zip({"flat.json": json.dumps(session_jar("only", extra_uids=extra))}))
    assert len(r.candidates) == 6
    assert r.multi_sids_user_ids == 6
    assert len({c.session_fingerprint for c in r.candidates}) == 6
    assert {c.expected_uid for c in r.candidates} == {"7000000000000000001", *extra}
    assert [c.sub_index for c in r.candidates] == list(range(6))
    for c in r.candidates:  # each split account carries only its own session token
        assert len({x["value"] for x in c.cookies if x["name"] in ("sessionid", "sid_tt", "sessionid_ss")}) == 1


def test_flat_array_with_two_different_sessionids_is_split():
    jar = session_jar("a1", others=False) + [{"name": "sessionid", "value": "b2", "domain": "www.tiktok.com", "path": "/", "hostOnly": True}]
    r = zci.scan_zip_bytes(_zip({"mixed.json": json.dumps(jar)}))
    assert len(r.candidates) == 2 and r.rejected == []
    a, b = r.candidates
    assert a.expected_uid == "7000000000000000001" and b.expected_uid is None


def test_one_json_with_tiktok_and_instagram_logins_splits_by_platform():
    jar = session_jar("tk1", others=False) + [
        {"name": "sessionid", "value": "ig1", "domain": ".instagram.com", "path": "/", "expirationDate": FUTURE},
        {"name": "ds_user_id", "value": "4242", "domain": ".instagram.com", "path": "/", "expirationDate": FUTURE}]
    r = zci.scan_zip_bytes(_zip({"both.json": json.dumps(jar)}))
    assert sorted(c.platform for c in r.candidates) == ["instagram", "tiktok"]
    ig = next(c for c in r.candidates if c.platform == "instagram")
    assert ig.expected_uid == "4242" and all(zci.is_instagram_domain(x["domain"]) for x in ig.cookies)
    assert [p["platform"] for p in zci.public_report(r)["candidates"]] == [c.platform for c in r.candidates]


def test_duplicate_session_counted_once():
    r = zci.scan_zip_bytes(_zip({"a.json": json.dumps(session_jar("same")), "b/copy.json": json.dumps(session_jar("same"))}))
    assert len(r.candidates) == 1 and r.duplicate_sessions == 1
    assert r.rejected[0].reason == "duplicate"


def test_minified_and_formatted_json_both_work():
    jar = session_jar("fmt")
    for text in (json.dumps(jar, separators=(",", ":")), json.dumps(jar, indent=4)):
        assert len(zci.scan_zip_bytes(_zip({"x.json": text})).candidates) == 1


def test_domains_paths_and_host_only_kept_distinct():
    jar = session_jar("dom", others=False) + [
        {"name": "ttwid", "value": "parent", "domain": ".tiktok.com", "path": "/", "hostOnly": False},
        {"name": "ttwid", "value": "api-path", "domain": "www.tiktok.com", "path": "/api", "hostOnly": True},
    ]
    c = zci.scan_zip_bytes(_zip({"d.json": json.dumps(jar)})).candidates[0]
    ttwid = sorted((x["domain"], x["path"], x["value"]) for x in c.cookies if x["name"] == "ttwid")
    assert ttwid == [(".tiktok.com", "/", "parent"), ("www.tiktok.com", "/", "tw"), ("www.tiktok.com", "/api", "api-path")]
    sess = next(x for x in c.cookies if x["name"] == "sessionid")
    assert sess["expires"] == FUTURE and sess["sameSite"] == "None" and sess["secure"] and sess["httpOnly"]
    assert next(x for x in c.cookies if x["name"] == "ttwid" and x["value"] == "tw")["session"] is True


def test_expired_malformed_and_incomplete_reported():
    past = int(time.time()) - 3600
    files = {
        "expired.json": json.dumps(session_jar("old", expires=past)),
        "broken.json": '[{"name": "sessionid", ',
        "partial.json": json.dumps([{"name": "sid_guard", "value": "x%7C1", "domain": ".tiktok.com", "path": "/"}]),
    }
    r = zci.scan_zip_bytes(_zip(files))
    assert r.candidates == []
    assert {x.reason for x in r.rejected} == {"expired", "incomplete"}
    assert any(e.startswith("broken.json: malformed JSON") for e in r.errors)


@pytest.mark.parametrize("name", ["../evil.json", "/abs.json", "C:/x.json"])
def test_unsafe_paths_rejected(name):
    with pytest.raises(zci.ImportArchiveError):
        zci.scan_zip_bytes(_zip({name: "[]"}))


def test_zip_protections():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("a.json", "[]")
        with pytest.warns(UserWarning):
            z.writestr("a.json", "[]")
    with pytest.raises(zci.ImportArchiveError, match="twice"):
        zci.scan_zip_bytes(out.getvalue())
    with pytest.raises(zci.ImportArchiveError, match="ratio"):
        zci.scan_zip_bytes(_zip({"bomb.json": " " * 5_000_000}))
    link = io.BytesIO()
    with zipfile.ZipFile(link, "w") as z:
        info = zipfile.ZipInfo("link.json"); info.external_attr = (0o120777 << 16)
        z.writestr(info, "target")
    with pytest.raises(zci.ImportArchiveError, match="symbolic"):
        zci.scan_zip_bytes(link.getvalue())
    enc = bytearray(_zip({"e.json": "[]"}, zipfile.ZIP_STORED))
    # set the encryption flag bit in both the local and central headers
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):
        i = enc.find(sig); off = i + (6 if sig == b"PK\x03\x04" else 8)
        enc[off] |= 1
    r = zci.scan_zip_bytes(bytes(enc))
    assert any("encrypted" in e for e in r.errors)


def test_public_report_has_no_secret_values():
    r = zci.scan_zip_bytes(_zip({"c.json": json.dumps(session_jar("TOPSECRETSID"))}))
    text = json.dumps(zci.public_report(r))
    assert "TOPSECRETSID" not in text and "google-not-tiktok" not in text


def test_numeric_names_skip_existing():
    assert zci.next_numeric_profile_names({"1", "2", "4"}, 3) == ["3", "5", "6"]


# ------------------------------------------------------------------ API

def test_single_json_with_six_accounts_commits_six_profiles(client):
    extra = [f"73{i:017d}" for i in range(5)]
    blob = json.dumps(session_jar("main", extra_uids=extra)).encode()
    upload = lambda: {"file": ("export.json", blob, "application/json")}
    preview = client.post("/api/accounts/import-zip/preview", files=upload()).json()
    names = [c["proposed_name"] for c in preview["report"]["candidates"]]
    assert len(names) == 6 and None not in names and len(set(names)) == 6
    body = client.post("/api/accounts/import-zip/commit?verify=false", files=upload()).json()
    assert body["imported_count"] == 6
    again = client.post("/api/accounts/import-zip/commit?verify=false", files=upload()).json()
    assert again["imported_count"] == 0 and again["already_imported_count"] == 6


def test_six_sessions_create_six_isolated_profiles(client, verify_calls):
    store = AccountStore()
    store.save(Account.from_session_id("2", "existing-two"))
    files = {f"s{i}.json": json.dumps(session_jar(f"six{i}", f"73{i:017d}")) for i in range(6)}
    blob = _zip(files)
    preview = post(client, "/api/accounts/import-zip/preview", blob).json()
    assert preview["report"]["independent_session_candidates"] == 6
    assert preview["proposed_names"] == ["1", "3", "4", "5", "6", "7"]
    res = post(client, "/api/accounts/import-zip/commit", blob)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["imported_count"] == 6 and "six" not in res.text
    names = [r["username"] for r in body["results"]]
    assert names == ["1", "3", "4", "5", "6", "7"]
    assert store.load("2").session_id == "existing-two"  # never overwritten
    for i, name in enumerate(names):
        acct = store.load(name)
        own = {c["value"] for c in acct.cookies if c["name"] in ("sessionid", "sid_tt", "sessionid_ss")}
        assert own == {f"six{i}"}                       # only its own session
        assert all(zci.is_tiktok_domain(c["domain"]) for c in acct.cookies)
    assert len({store.path_for(n) for n in names}) == 6
    assert len(verify_calls) == 1 and len(verify_calls[0]) == 6
    with Session(api_db.engine) as s:
        rows = [s.get(AccountRow, r["account_id"]) for r in body["results"]]
        assert all(r.login_status == lv.PENDING and r.has_valid_session is False for r in rows)
        assert len({r.session_fingerprint for r in rows}) == 6


def test_reupload_retries_only_missing_and_never_duplicates(client):
    blob = _zip({"a.json": json.dumps(session_jar("r1")), "b.json": json.dumps(session_jar("r2", "7400000000000000002"))})
    first = post(client, "/api/accounts/import-zip/commit", blob, verify="false").json()
    assert first["imported_count"] == 2
    AccountStore().delete("2")  # simulate a failed/lost second profile
    with Session(api_db.engine) as s:
        row = s.get(AccountRow, first["results"][1]["account_id"]); s.delete(row); s.commit()
    second = post(client, "/api/accounts/import-zip/commit", blob, verify="false").json()
    assert second["already_imported_count"] == 1 and second["imported_count"] == 1
    third = post(client, "/api/accounts/import-zip/commit", blob, verify="false").json()
    assert third["imported_count"] == 0 and third["already_imported_count"] == 2


def test_one_failing_session_does_not_affect_others(client, monkeypatch):
    from api.routers import accounts as router
    real = router._create_profile_for_candidate
    def flaky(session, candidate, used, surname=""):
        if candidate.source_file == "bad.json":
            raise RuntimeError("boom")
        return real(session, candidate, used, surname)
    monkeypatch.setattr(router, "_create_profile_for_candidate", flaky)
    blob = _zip({"good.json": json.dumps(session_jar("g1")), "bad.json": json.dumps(session_jar("b1", "7500000000000000001"))})
    body = post(client, "/api/accounts/import-zip/commit", blob, verify="false").json()
    assert body["imported_count"] == 1 and body["failed_count"] == 1
    good = next(r for r in body["results"] if r["status"] == "imported")
    assert AccountStore().load(good["username"]).session_id == "g1"


def test_commit_rejects_invalid_zip_and_no_candidates(client):
    assert post(client, "/api/accounts/import-zip/commit", b"nope").status_code == 400
    assert post(client, "/api/accounts/import-zip/commit", _zip({"readme.txt": "hello"})).status_code == 400


def test_concurrent_commits_do_not_duplicate(client):
    import threading
    blob = _zip({f"c{i}.json": json.dumps(session_jar(f"cc{i}", f"76{i:017d}")) for i in range(3)})
    out = []
    ts = [threading.Thread(target=lambda: out.append(post(client, "/api/accounts/import-zip/commit", blob, verify="false").json())) for _ in range(3)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sum(o["imported_count"] for o in out) == 3
    assert sorted(AccountStore().list()) == ["1", "2", "3"]


# ------------------------------------------------------------ verification

def test_classify_statuses():
    ok = {"cookie_present": True, "session_matches_import": True, "account_info": {"user_id": "7001", "username": "alice"}}
    assert lv.classify(ok, "7001")[0] == lv.LOGIN_VERIFIED
    assert lv.classify(ok, None)[0] == lv.LOGGED_IN_UNCONFIRMED
    assert lv.classify(ok, "7999")[0] == lv.IDENTITY_MISMATCH
    assert lv.classify({**ok, "session_matches_import": False}, "7001")[0] == lv.IDENTITY_MISMATCH
    assert lv.classify({"cookie_present": False}, "7001")[0] == lv.LOGIN_FAILED
    assert lv.classify({"cookie_present": True, "challenge_detected": True}, None)[0] == lv.MANUAL_LOGIN_REQUIRED
    assert lv.classify({"cookie_present": True, "account_info": {"message": "error", "error_code": 1}}, None)[0] == lv.LOGIN_FAILED
    assert lv.classify({"cookie_present": True, "navigation_error": "net"}, None)[0] == lv.VERIFICATION_UNAVAILABLE


def test_verify_account_full_cycle_with_restart(engine, monkeypatch):
    """Drives verify_account against a fake browser owner that keeps per-profile jars."""
    from api.services import novnc_client
    store = AccountStore(); store.save(Account(name="9", cookies=session_jar("v9", "7009", others=False)))
    with Session(api_db.engine) as s:
        row = AccountRow(username="9", cookie_path="x", session_fingerprint=zci.fingerprint("v9"), expected_uid="7009")
        s.add(row); s.commit(); s.refresh(row); aid = row.id
    state, opens = {}, []
    monkeypatch.setattr(novnc_client, "open_profile", lambda u, **k: opens.append(u) or state.__setitem__(u, "active") or {"session_id": k["session_id"]})
    monkeypatch.setattr(novnc_client, "close_profile", lambda u, **k: state.__setitem__(u, "closed") or {"status": "closed"})
    monkeypatch.setattr(novnc_client, "profile_status", lambda u, timeout=0: {"status": state.get(u, "closed")})
    monkeypatch.setattr(novnc_client, "profile_command", lambda u, a, p, timeout=0: {
        "cookie_present": True, "session_matches_import": p["expected_session_hash"] == zci.fingerprint("v9"),
        "account_info": {"user_id": "7009", "username": "nine"}})
    assert lv.verify_account(aid) == lv.LOGIN_VERIFIED
    assert opens == ["9", "9"]  # opened, closed, reopened: persistence checked
    with Session(api_db.engine) as s:
        row = s.get(AccountRow, aid)
        assert row.has_valid_session and row.login_identity == "nine" and "reopening" in row.login_detail


def test_verify_unavailable_when_browser_service_down(engine, monkeypatch):
    from api.services import novnc_client
    with Session(api_db.engine) as s:
        row = AccountRow(username="8", cookie_path="x", session_fingerprint="f"); s.add(row); s.commit(); s.refresh(row); aid = row.id
    monkeypatch.setattr(novnc_client, "profile_status", lambda u, timeout=0: None)
    def down(*a, **k): raise ConnectionError("down")
    monkeypatch.setattr(novnc_client, "open_profile", down)
    monkeypatch.setattr(novnc_client, "close_profile", down)
    assert lv.verify_account(aid) == lv.VERIFICATION_UNAVAILABLE
