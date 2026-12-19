from __future__ import annotations

import hashlib
import json
import threading

import httpx
import pytest

from photomover import auth as authm
from photomover import config
from photomover.fakeapi import FAKE_CLIENT, sign_in_with_fake
from photomover.photos_api import (
    ApiError,
    Cancelled,
    PhotosClient,
    Throttle,
    Transfer,
    classify_response,
    mime_for,
    safe_filename,
)
from photomover.quota import QuotaCounter, QuotaExhausted, next_reset, quota_day

# ---------------------------------------------------------------- client file


def test_parse_client_config_variants():
    assert authm.parse_client_config(json.dumps(FAKE_CLIENT))["installed"]["client_id"]
    with pytest.raises(authm.AuthError, match="Web application"):
        authm.parse_client_config(json.dumps({"web": FAKE_CLIENT["installed"]}))
    with pytest.raises(authm.AuthError, match="not valid JSON"):
        authm.parse_client_config("{nope")
    with pytest.raises(authm.AuthError, match="no secret"):
        authm.parse_client_config(json.dumps({"installed": {"client_id": "x.apps.googleusercontent.com"}}))
    with pytest.raises(authm.AuthError, match="doesn't look like"):
        authm.parse_client_config(json.dumps({"installed": {"client_id": "abc", "client_secret": "s"}}))


def test_save_client_config_is_private(pm_home):
    authm.save_client_config(json.dumps(FAKE_CLIENT))
    p = config.client_secret_path()
    assert p.exists() and (p.stat().st_mode & 0o777) == 0o600


def test_no_client_status(db):
    a = authm.AuthManager(db)
    s = a.status()
    assert not s["client"] and "Desktop app" in s["client_error"]
    ok, why = a.ready_to_upload()
    assert not ok


# ---------------------------------------------------------------- sign-in flow (real code path, fake Google)


def test_sign_in_confirm_and_refresh(db, fake, mem_keyring):
    a = authm.AuthManager(db)
    email = sign_in_with_fake(a, fake, confirm=False)
    assert email == "tester@example.org"
    s = a.status()
    assert s["signed_in"] and not s["confirmed"] and s["missing_scopes"] == []
    ok, why = a.ready_to_upload()
    assert not ok and "Confirm" in why
    # refresh token lives in the keyring only, never in the ledger
    assert any("refresh-token" in k[1] for k in mem_keyring.d)
    dump = "\n".join(db.conn.iterdump())
    assert "1//fake-refresh" not in dump
    with pytest.raises(authm.AuthError):
        a.confirm("someone-else@example.org")
    a.confirm("Tester@Example.org")
    assert a.ready_to_upload() == (True, "")
    # expected domain warning (not a block); no domain is expected by default
    assert a.status()["domain_ok"] is True
    db.set_setting("expected_domain", "studentrelief.ca")
    assert a.status()["domain_ok"] is False
    # forced refresh gets a new access token
    t1 = a.access_token()
    t2 = a.access_token(force_refresh=True)
    assert t1 != t2 and t2.startswith("ya29.")


def test_state_is_single_use(db, fake):
    a = authm.AuthManager(db)
    url = a.begin("http://127.0.0.1:9/oauth/callback")
    r = httpx.get(url, follow_redirects=False)
    import urllib.parse as up
    q = up.parse_qs(up.urlsplit(r.headers["location"]).query)
    a.complete(q["state"][0], q["code"][0])
    with pytest.raises(authm.AuthError, match="expired or was already used"):
        a.complete(q["state"][0], q["code"][0])
    with pytest.raises(authm.AuthError):
        a.complete("forged-state", "code")


def test_denied_consent(db, fake):
    a = authm.AuthManager(db)
    a.begin("http://127.0.0.1:9/cb")
    state = next(iter(a._pending))
    with pytest.raises(authm.AuthError, match="cancelled or denied"):
        a.complete(state, None, "access_denied")


def test_revoked_refresh_token_signs_out(db, fake):
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    fake.revoke_all()
    with pytest.raises(authm.AuthError) as ei:
        a.access_token(force_refresh=True)
    assert ei.value.kind == "signed_out"
    assert "sign in again" in a.status()["error"].lower()


def test_workspace_reauth_rule_is_explained(db, fake, monkeypatch):
    """WSL tester: sign-in dropped 10 min after login. A Workspace session-control rule answers
    invalid_grant with error_subtype invalid_rapt; say so and point to the guide's fix."""
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    monkeypatch.setattr(authm.httpx, "post", lambda *x, **k: httpx.Response(
        400, json={"error": "invalid_grant", "error_subtype": "invalid_rapt",
                   "error_description": "reauth related error (invalid_rapt)"}))
    with pytest.raises(authm.AuthError) as ei:
        a.access_token(force_refresh=True)
    assert ei.value.kind == "signed_out"
    assert "Workspace requires signing in again" in a.status()["error"]


def test_missing_scopes_detected(db, fake):
    fake.granted_scopes = [config.SCOPE_APPEND, "openid"]
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    s = a.status()
    assert config.SCOPE_READ_APP in s["missing_scopes"]
    assert not a.ready_to_upload()[0]


def test_email_change_resets_confirmation(db, fake):
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    assert a.status()["confirmed"]
    fake.email = "other@example.org"
    sign_in_with_fake(a, fake, confirm=False)
    assert a.status()["email"] == "other@example.org" and not a.status()["confirmed"]


def test_sign_out(db, fake, mem_keyring):
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    a.sign_out()
    assert not a.status()["signed_in"]
    assert not mem_keyring.d


def test_keychain_unavailable_is_explained(db, fake, monkeypatch):
    import keyring
    from keyring.backends import fail

    monkeypatch.setattr(keyring, "get_keyring", lambda: fail.Keyring())
    a = authm.AuthManager(db)
    s = a.status()
    assert "keychain" in (s["error"] or "").lower()


def test_id_token_decode():
    from photomover.fakeapi import _jwt

    assert authm.decode_id_token_unverified(_jwt({"email": "a@b.c"}))["email"] == "a@b.c"
    assert authm.decode_id_token_unverified("garbage") == {}


# ---------------------------------------------------------------- API client


@pytest.fixture
def client(db, fake):
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    c = PhotosClient(a.token_provider(), QuotaCounter(db), timeout_read=2.0)
    yield c
    c.close()


def _file(tmp_path, size, name="f.jpg", seed=1):
    import random
    rnd = random.Random(seed)
    data = bytes(rnd.getrandbits(8) for _ in range(size))
    p = tmp_path / name
    p.write_bytes(data)
    return p, hashlib.sha256(data).hexdigest()


def test_raw_upload_and_create(client, fake, tmp_path):
    p, h = _file(tmp_path, 5000)
    t = Transfer()
    tok = client.upload_raw(str(p), 5000, "f.jpg", t)
    assert t.sent == 5000 and fake.uploads[tok].sha256 == h
    aid = client.create_album("Trip")
    res = client.batch_create([(tok, "f.jpg"), ("bogus", "x.jpg")], aid)
    assert res[0].ok and res[0].media_item_id and not res[1].ok
    got = client.batch_get([res[0].media_item_id, "nope"])
    assert got[0].found and got[0].processed and not got[1].found
    assert fake.albums[aid]["count"] == 1


def test_resumable_upload_with_drop_and_resume(client, fake, tmp_path):
    size = 10 * 1024 + 300
    p, h = _file(tmp_path, size, "v.mov")
    url, gran = client.resumable_start(size, "v.mov")
    assert gran == 1024
    chunk = 4 * gran
    # first chunk ok, second is cut mid-way
    client.resumable_chunk(url, str(p), 0, chunk, False)
    fake.inject("chunk", "drop_mid")
    with pytest.raises(ApiError) as ei:
        client.resumable_chunk(url, str(p), chunk, chunk, False)
    assert ei.value.retryable
    status, received, tok = client.resumable_query(url)
    assert status == "active" and received == chunk and tok is None
    client.resumable_chunk(url, str(p), chunk, chunk, False)
    tok = client.resumable_chunk(url, str(p), 2 * chunk, size - 2 * chunk, True)
    assert fake.uploads[tok].sha256 == h
    assert client.resumable_query(url)[0] == "final"


def test_error_classification(client, fake, tmp_path):
    p, _ = _file(tmp_path, 100)
    for fault, kind in (("429", "rate"), ("429day", "quota"), ("500", "server"), ("503", "server"),
                        ("drop", "network"), ("hang", "timeout")):
        fake.inject("upload", fault)
        with pytest.raises(ApiError) as ei:
            client.upload_raw(str(p), 100, "f.jpg")
        assert ei.value.kind == kind, fault


def test_401_refreshes_once(client, fake, tmp_path):
    p, _ = _file(tmp_path, 100)
    fake.expire_access_tokens()
    tok = client.upload_raw(str(p), 100, "f.jpg")
    assert tok


def test_photos_disabled_is_permission(client, fake):
    fake.photos_disabled = True
    with pytest.raises(ApiError) as ei:
        client.probe()
    assert ei.value.kind == "permission" and not ei.value.retryable


def test_cancel_mid_upload(client, fake, tmp_path):
    p, _ = _file(tmp_path, 3 * 1024 * 1024)
    stop = threading.Event()
    stop.set()
    with pytest.raises(Cancelled):
        client.upload_raw(str(p), 3 * 1024 * 1024, "f.jpg", stop=stop)


def test_missing_source_raises_source_error(client, tmp_path):
    from photomover.photos_api import SourceReadError

    with pytest.raises(SourceReadError):
        client.upload_raw(str(tmp_path / "gone.jpg"), 10, "gone.jpg")


def test_storage_and_userinfo(client, fake):
    sq = client.storage_quota()
    assert int(sq["limit"]) == 100 * 10**12
    fake.drive_disabled = True
    with pytest.raises(ApiError) as ei:
        client.storage_quota()
    assert ei.value.kind == "not_enabled"


def test_classify_other_shapes():
    r = httpx.Response(403, json={"error": {"code": 403, "message": "Photos Library API has not been used "
                                            "in project 123 before or it is disabled.",
                                            "status": "PERMISSION_DENIED"}})
    assert classify_response(r).kind == "not_enabled"
    assert classify_response(httpx.Response(502, text="<html>bad gateway")).kind == "server"
    assert classify_response(httpx.Response(400, json={"error": "invalid_grant"})).kind == "client"


def test_mime_and_names():
    assert mime_for("A.HEIC") == "image/heic" and mime_for("x.cr2") == "image/x-canon-cr2"
    assert mime_for("x.unknown") is None
    long = "a" * 300 + ".jpg"
    assert len(safe_filename(long)) == 255 and safe_filename(long).endswith(".jpg")


# ---------------------------------------------------------------- quota


def test_quota_counter(db, monkeypatch):
    q = QuotaCounter(db, limit=5)
    for _ in range(5):
        q.use()
    with pytest.raises(QuotaExhausted) as ei:
        q.use()
    assert ei.value.resume_at > ei.value.resume_at.replace(year=2000)
    assert q.remaining() == 0
    q2 = QuotaCounter(db, limit=100)
    q2.mark_exhausted()
    assert q2.remaining() == 0 and q2.exhausted_today()


def test_quota_counts_api_requests(client, db, tmp_path):
    p, _ = _file(tmp_path, 10)
    before = QuotaCounter(db).used_today()
    client.upload_raw(str(p), 10, "f.jpg")
    client.storage_quota()  # Drive: not counted
    assert QuotaCounter(db).used_today() == before + 1


def test_next_reset_is_pacific_midnight():
    import datetime as dt
    from zoneinfo import ZoneInfo

    n = dt.datetime(2026, 3, 8, 23, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
    r = next_reset(n)
    assert (r.month, r.day, r.hour, r.minute) == (3, 9, 0, 5)
    assert quota_day(n) == "2026-03-08"


def test_throttle_limits_rate():
    import time
    t = Throttle(200_000)
    t0 = time.monotonic()
    for _ in range(10):
        t.consume(50_000)
    assert time.monotonic() - t0 >= 1.5
    t.set_rate(0)
    t0 = time.monotonic()
    t.consume(10**9)
    assert time.monotonic() - t0 < 0.1
