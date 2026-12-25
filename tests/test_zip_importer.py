import io
import json
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

import api.db as api_db
from api.services import zip_cookie_importer as zci
from autotok import Account, AccountStore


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
def client(engine):
    from api.main import create_app
    with TestClient(create_app(), base_url="http://localhost", headers={"X-Requested-With": "autotok"}) as c:
        yield c


def _zip(entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, value in entries.items():
            z.writestr(name, value)
    return out.getvalue()


def _cookies(session="sess-secret", *, expires=None):
    cookie = {"name": "sessionid", "value": session, "domain": ".tiktok.com", "path": "/", "httpOnly": True}
    if expires is not None:
        cookie["expires"] = expires
    return [
        cookie,
        {"name": "sid_tt", "value": "sid-secret", "domain": ".tiktok.com", "path": "/"},
        {"name": "other", "value": "x", "domain": "example.com", "path": "/"},
    ]


def test_scan_nested_json_and_security_limits():
    blob = _zip({"nested/dir/export.json": json.dumps(_cookies()), "readme.txt": "hi"})
    report = zci.scan_zip_bytes(blob)
    assert report.json_files_found == 1
    assert len(report.candidates) == 1
    assert report.tiktok_cookie_records == 2
    public = zci.public_report(report)
    assert "sess-secret" not in json.dumps(public)
    assert "sid-secret" not in json.dumps(public)
    with pytest.raises(zci.ImportArchiveError):
        zci.scan_zip_bytes(b"not a zip")
    with pytest.raises(zci.ImportArchiveError):
        zci.scan_zip_bytes(_zip({"../evil.json": "{}"}))


def test_expired_session_is_importable_but_flagged():
    past = int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp())
    expired = _zip({"a.json": json.dumps(_cookies("old", expires=past))})
    report = zci.scan_zip_bytes(expired)
    assert len(report.candidates) == 1
    assert report.candidates[0].session_expired is True
    assert report.candidates[0].warnings
    public = zci.public_report(report)
    assert public["candidates"][0]["session_expired"] is True
    assert public["candidates"][0]["status"] == "expired_session_candidate_requires_login"
    dup = _zip({"a.json": json.dumps(_cookies("same")), "b.json": json.dumps(_cookies("same"))})
    report = zci.scan_zip_bytes(dup)
    assert len(report.candidates) == 1 and report.duplicate_sessions == 1
    multi = _zip({"m.json": json.dumps([{"name": "multi_sids", "value": "x", "domain": ".tiktok.com"}])})
    assert not zci.scan_zip_bytes(multi).candidates


def test_single_json_with_multiple_nested_account_wrappers():
    payload = {
        "data": {
            "results": [
                {"name": "first", "user_agent": "UA-1", "cookies": _cookies("one")},
                {"name": "second", "cookie": _cookies("two")},
                {"username": "third", "cookies": _cookies("three")},
            ]
        }
    }
    report = zci.scan_zip_bytes(_zip({"all-accounts.json": json.dumps(payload)}))
    assert report.json_files_found == 1
    assert len(report.candidates) == 3
    assert [c.account_hint for c in report.candidates] == ["first", "second", "third"]
    assert report.candidates[0].user_agent == "UA-1"


def test_text_and_extensionless_json_exports_are_scanned():
    blob = _zip({
        "one.txt": json.dumps(_cookies("txt-secret")),
        "two": json.dumps(_cookies("bare-secret")),
        "ignore.png": "not json",
    })
    report = zci.scan_zip_bytes(blob)
    assert report.json_files_found == 2
    assert len(report.candidates) == 2


def test_numeric_names_skip_existing():
    assert zci.next_numeric_profile_names({"1", "2", "4"}, 3) == ["3", "5", "6"]


def test_preview_and_commit_create_numbered_accounts_without_cookie_leak(client):
    store = AccountStore()
    for name in ("1", "2", "3"):
        store.save(Account.from_session_id(name, f"existing-{name}"))
    blob = _zip({
        "one.json": json.dumps({"cookies": _cookies("first"), "user_agent": "UA1"}),
        "nested/two.json": json.dumps(_cookies("second")),
        "bad.json": "{not json",
    })
    preview = client.post("/api/accounts/import-zip/preview", files={"file": ("cookies.zip", blob, "application/zip")})
    assert preview.status_code == 200
    body = preview.json()
    assert body["report"]["independent_session_candidates"] == 2
    assert body["proposed_names"] == ["4", "5"]
    assert "first" not in json.dumps(body) and "second" not in json.dumps(body)

    commit = client.post("/api/accounts/import-zip/commit", files={"file": ("cookies.zip", blob, "application/zip")})
    assert commit.status_code == 201
    result = commit.json()
    assert result["imported_count"] == 2 and result["failed_count"] == 0
    assert [r["username"] for r in result["results"]] == ["4", "5"]
    assert "first" not in commit.text and "second" not in commit.text
    assert store.load("4").cookie("sessionid") == "first"
    assert store.load("4").cookie("sid_tt") is None  # same minimal session format as autotok login --sessionid
    assert store.load("5").cookie("sessionid") == "second"
    assert client.post("/api/accounts/import-from-disk").status_code == 200
    accounts = client.get("/api/accounts").json()
    assert {a["username"] for a in accounts} >= {"1", "2", "3", "4", "5"}


def test_commit_imports_expired_session_as_unverified(client):
    past = int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp())
    blob = _zip({"expired.json": json.dumps(_cookies("expired-secret", expires=past))})
    commit = client.post("/api/accounts/import-zip/commit", files={"file": ("expired.zip", blob, "application/zip")})
    assert commit.status_code == 201
    result = commit.json()
    assert result["imported_count"] == 1 and result["failed_count"] == 0
    assert result["verification"] == "not_verified"
    assert result["report"]["candidates"][0]["session_expired"] is True
    assert AccountStore().load(result["results"][0]["username"]).cookie("sessionid") == "expired-secret"


def test_one_json_with_multiple_sessionids_becomes_multiple_accounts(client):
    cookies = [
        {"name": "sessionid", "value": "multi-a", "domain": ".tiktok.com", "path": "/"},
        {"name": "sid_tt", "value": "shared-or-extra", "domain": ".tiktok.com", "path": "/"},
        {"name": "tt-target-idc", "value": "sgp", "domain": ".tiktok.com", "path": "/"},
        {"name": "sessionid", "value": "multi-b", "domain": ".tiktok.com", "path": "/"},
    ]
    blob = _zip({"many-accounts.json": json.dumps(cookies)})
    preview = client.post("/api/accounts/import-zip/preview", files={"file": ("many.zip", blob, "application/zip")})
    assert preview.status_code == 200
    assert preview.json()["report"]["independent_session_candidates"] == 2
    assert "multi-a" not in preview.text and "multi-b" not in preview.text
    commit = client.post("/api/accounts/import-zip/commit", files={"file": ("many.zip", blob, "application/zip")})
    assert commit.status_code == 201
    result = commit.json()
    assert result["imported_count"] == 2 and result["failed_count"] == 0
    saved = [AccountStore().load(r["username"]) for r in result["results"]]
    assert {a.cookie("sessionid") for a in saved} == {"multi-a", "multi-b"}
    assert all(a.cookie("tt-target-idc") == "sgp" for a in saved)
    assert all(a.cookie("sid_tt") is None for a in saved)


def test_flat_session_map_uses_existing_sessionid_import_path(client):
    blob = _zip({"flat.json": json.dumps({
        "name": "flat-account", "user_agent": "UA-FLAT", "sessionid": "flat-secret",
        "tt-target-idc": "sgp", "sid_tt": "ignored-extra",
    })})
    preview = client.post("/api/accounts/import-zip/preview", files={"file": ("flat.zip", blob, "application/zip")})
    assert preview.status_code == 200
    assert preview.json()["report"]["independent_session_candidates"] == 1
    assert "flat-secret" not in preview.text
    commit = client.post("/api/accounts/import-zip/commit", files={"file": ("flat.zip", blob, "application/zip")})
    assert commit.status_code == 201
    username = commit.json()["results"][0]["username"]
    saved = AccountStore().load(username)
    assert saved.cookie("sessionid") == "flat-secret"
    assert saved.cookie("tt-target-idc") == "sgp"
    assert saved.cookie("sid_tt") is None
    assert saved.user_agent == "UA-FLAT"


def test_commit_rejects_invalid_zip_and_no_candidates(client):
    bad = client.post("/api/accounts/import-zip/commit", files={"file": ("bad.zip", b"nope", "application/zip")})
    assert bad.status_code == 400
    empty = _zip({"readme.txt": "hello"})
    none = client.post("/api/accounts/import-zip/commit", files={"file": ("empty.zip", empty, "application/zip")})
    assert none.status_code == 400
