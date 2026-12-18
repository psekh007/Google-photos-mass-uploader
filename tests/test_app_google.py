"""App endpoints and Terminal commands for Milestones 2-5, against the fake Google server."""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
import urllib.parse
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from photomover import __main__ as cli
from photomover import auth as authm
from photomover import config, fixtures, notify, verify
from photomover.app import AppState, create_app, validate_setting
from photomover.db import SCHEMA_VERSION, Database, open_or_recover
from photomover.fakeapi import FAKE_CLIENT, sign_in_with_fake
from photomover.scanner import add_source, run_pipeline

DATA = Path(__file__).parent / "data"


@pytest.fixture
def scanned(db, tmp_path):
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    fixtures.build_test_drive(root, include_huge=False)
    r = add_source(db, str(root))
    assert r.ok, r.message
    run_pipeline(db, [r.source_id], keep_awake=False)
    return root


@pytest.fixture
def app(db, fake):
    st = AppState(db=db)
    st.port = 8123
    c = TestClient(create_app(st))
    c.headers["X-PM-Token"] = st.token
    c.pm = st  # type: ignore[attr-defined]
    yield c
    if st.uploading:
        st.uploader.stop(wait=30)


def _wait(fn, timeout=90, step=0.1):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = fn()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("timed out")


def _browser_sign_in(app) -> str:
    """What the browser does: open the Google URL, follow its redirect to our callback."""
    url = app.post("/api/auth/start").json()["url"]
    r = httpx.get(url, follow_redirects=False, timeout=10)
    loc = urllib.parse.urlsplit(r.headers["location"])
    assert loc.path == "/oauth/callback" and loc.port == 8123
    # The callback must work without the app token (Google's redirect doesn't carry it).
    bare = TestClient(app.app)
    page = bare.get("/oauth/callback?" + loc.query)
    assert page.status_code == 200 and "Signed in as" in page.text
    return app.get("/api/auth").json()["email"]


# ------------------------------------------------------------------ account


def test_upload_refused_until_signed_in_and_confirmed(app, scanned):
    r = app.post("/api/upload/start")
    assert r.status_code == 400
    assert app.post("/api/auth/client", json={"json": "{not json"}).status_code == 400
    assert app.post("/api/auth/client", json={"json": json.dumps({"web": {"client_id": "x"}})}).status_code == 400
    assert app.post("/api/auth/client", json={"json": json.dumps(FAKE_CLIENT)}).status_code == 200
    a = app.get("/api/auth").json()
    assert a["client"] and not a["signed_in"]
    email = _browser_sign_in(app)
    assert email == "tester@example.org"
    a = app.get("/api/auth").json()
    assert a["signed_in"] and not a["confirmed"]
    assert app.post("/api/upload/start").status_code == 400  # still needs explicit confirmation
    assert app.post("/api/auth/confirm", json={"email": "someone.else@example.org"}).status_code == 400
    assert app.post("/api/auth/confirm", json={"email": email.upper()}).status_code == 200
    assert app.get("/api/auth").json()["confirmed"]


def test_callback_with_forged_state_is_rejected(app):
    app.post("/api/auth/start")
    bare = TestClient(app.app)
    page = bare.get("/oauth/callback?state=forged&code=abc")
    assert page.status_code == 200 and "Sign-in didn" in page.text
    assert not app.get("/api/auth").json()["signed_in"]


def test_callback_error_param_is_shown_safely(app):
    app.post("/api/auth/start")
    page = TestClient(app.app).get("/oauth/callback?state=x&error=%3Cscript%3Ealert(1)%3C/script%3E")
    assert "<script>alert" not in page.text


def test_domain_warning(app, db, fake):
    sign_in_with_fake(authm.AuthManager(db), fake)
    a = app.get("/api/auth").json()
    assert a["expected_domain"] is None and a["domain_ok"] is True  # no domain expected by default
    app.post("/api/settings", json={"expected_domain": "studentrelief.ca"})
    assert app.get("/api/auth").json()["domain_ok"] is False
    app.post("/api/settings", json={"expected_domain": "example.org"})
    assert app.get("/api/auth").json()["domain_ok"] is True


def test_google_setup_guide_is_served_without_the_token(app):
    page = TestClient(app.app).get("/google-setup")  # no token: it's opened in the real browser
    assert page.status_code == 200 and "Desktop app" in page.text and "Publish app" in page.text
    assert "studentrelief" not in page.text


def test_signin_change_of_account_drops_confirmation(app, db, fake):
    am = authm.AuthManager(db)
    sign_in_with_fake(am, fake)
    assert app.get("/api/auth").json()["confirmed"]
    fake.email = "other@example.org"
    sign_in_with_fake(am, fake, confirm=False)
    a = app.get("/api/auth").json()
    assert a["email"] == "other@example.org" and not a["confirmed"]


def test_connection_test_endpoint(app, db, fake):
    sign_in_with_fake(authm.AuthManager(db), fake)
    r = app.post("/api/auth/test").json()
    assert r["ok"], r
    fake.photos_disabled = True
    r = app.post("/api/auth/test").json()
    assert not r["ok"]
    photos = [s for s in r["steps"] if s["name"] == "Google Photos"][0]
    assert not photos["ok"]


def test_signout_removes_keychain_entry(app, db, fake, mem_keyring):
    sign_in_with_fake(authm.AuthManager(db), fake)
    assert mem_keyring.d
    assert app.post("/api/auth/signout").json()["ok"]
    assert not mem_keyring.d
    assert not app.get("/api/auth").json()["signed_in"]


# ------------------------------------------------------------------ plan / upload / verify


def test_full_upload_through_the_api(app, db, fake, scanned):
    sign_in_with_fake(authm.AuthManager(db), fake)
    assert app.post("/api/plan", json={"speed_test": True}).json()["ok"]
    _wait(lambda: not app.get("/api/state").json()["job"]["running"])
    plan = app.get("/api/plan").json()["plan"]
    assert plan["estimate"]["files"] > 0 and plan["storage"]["state"] == "ok"
    assert plan["speed"]["bytes_per_s"] > 0
    assert app.get("/api/albums").json()["albums"]
    items = {i["key"]: i["state"] for i in app.get("/api/checklist").json()["items"]}
    assert items["account"] in ("ok", "warn") and items["drive"] == "ok"

    assert app.post("/api/upload/start").json()["ok"]
    assert app.post("/api/upload/start").json().get("already")
    # While uploading: scanning, removing folders and sign-out are refused.
    assert app.post("/api/scan", json={}).status_code == 409
    assert app.post("/api/auth/signout").status_code == 409
    assert app.post("/api/settings", json={"album_mode": "flat"}).json()["errors"].get("album_mode")
    st = _wait(lambda: (lambda s: s if s["upload"] and not s["upload"]["running"] else None)(
        app.get("/api/state").json()), timeout=120)
    assert st["upload"]["phase"] == "done"
    assert st["progress"]["done"] and st["verify"]["state"] == "unverified"
    assert st["status"] == "Upload finished"

    assert app.post("/api/verify").json()["ok"]
    _wait(lambda: not app.get("/api/state").json()["job"]["running"])
    s = app.get("/api/verify/summary").json()
    assert s["state"] == "green", s
    app.pm.invalidate()
    assert app.get("/api/state").json()["status"] == "Done"
    runs = app.get("/api/runs").json()["runs"]
    assert {r["mode"] for r in runs} >= {"dry_run", "upload", "verify"}
    # Items really are in the fake Google Photos, each in an album.
    assert len(fake.items) == s["verified"]
    assert app.get("/api/files?category=status:verified").json()["total"] == s["verified"]


def test_pause_resume_stop_endpoints(app, db, fake, scanned):
    sign_in_with_fake(authm.AuthManager(db), fake)
    assert app.post("/api/upload/pause").status_code == 409  # nothing running
    fake.inject("upload", *["hang"] * 2)
    app.post("/api/upload/start")
    assert app.post("/api/upload/pause").json()["ok"]
    _wait(lambda: app.get("/api/state").json()["upload"]["phase"] in ("paused", "pausing", "done"))
    assert app.post("/api/upload/resume").json()["ok"]
    assert app.post("/api/upload/speed", json={"bandwidth_limit_mbps": 5}).json()["settings"][
        "bandwidth_limit_mbps"] == 5
    assert app.post("/api/upload/stop").json()["ok"]
    _wait(lambda: not app.pm.uploading, timeout=60)


def test_retry_and_failed_category(app, db, fake, scanned):
    sign_in_with_fake(authm.AuthManager(db), fake)
    fid = db.scalar("SELECT id FROM files WHERE status='ready' LIMIT 1")
    db.set_status(fid, "queued")
    db.set_status(fid, "failed", reason="upload_failed")
    assert app.get("/api/files?category=status:failed").json()["total"] == 1
    assert app.get("/api/verify/summary").json()["failed"] == 1
    assert app.post("/api/retry").json()["queued"] == 1
    assert db.scalar("SELECT status FROM files WHERE id=?", (fid,)) == "queued"
    assert app.get("/api/files?category=status:bogus").status_code in (400, 422, 500)


def test_fix_videos_endpoint(app):
    r = app.post("/api/fix/videos", json={"action": "reencode"}).json()
    assert r["settings"]["big_video_action"] == "reencode"
    assert app.post("/api/fix/videos", json={"action": "explode"}).status_code == 400


def test_notify_test_never_sends_paths(app, db, monkeypatch):
    sent = []
    monkeypatch.setattr(notify.mac, "notify", lambda t, m: sent.append(("mac", m)))

    def fake_post(url, content=b"", headers=None, timeout=None):
        sent.append(("ntfy", url, content.decode()))
        return httpx.Response(200)

    monkeypatch.setattr(notify.httpx, "post", fake_post)
    app.post("/api/settings", json={"ntfy_topic": "pm-test-topic-123"})
    r = app.post("/api/notify/test").json()
    assert r["mac"] and r["ntfy"] == "sent"
    n = notify.Notifier(db)
    n("finished", "Photo Mover", "Uploaded 12 files from /Volumes/Archive/Secret Party/IMG_1.JPG")
    phone = [x for x in sent if x[0] == "ntfy"][-1][2]
    assert "Secret" not in phone and "/Volumes" not in phone and "12 files" in phone
    # Same kind is not repeated within 10 minutes
    before = len(sent)
    n("finished", "Photo Mover", "again")
    assert len(sent) == before


# ------------------------------------------------------------------ settings validation


@pytest.mark.parametrize("key,value,ok", [
    ("night_start", "22:30", True), ("night_start", "25:00", False), ("night_start", "banana", False),
    ("concurrency", 4, True), ("concurrency", 0, False), ("concurrency", "x", False),
    ("album_mode", "flat", True), ("album_mode", "pile", False),
    ("work_dir", "/Volumes/USB/work", False), ("work_dir", "relative/path", False),
    ("notify_mac", "yes", False), ("notify_mac", False, True), ("no_such_setting", 1, False),
    ("daily_request_limit", 75_000, True), ("daily_request_limit", 5, False),
])
def test_validate_setting(key, value, ok):
    err, _ = validate_setting(key, value)
    assert (err is None) == ok, err


def test_settings_endpoint_reports_errors_and_keeps_old_value(app):
    r = app.post("/api/settings", json={"night_start": "99:99", "concurrency": 5}).json()
    assert "night_start" in r["errors"] and r["settings"]["night_start"] == "22:00"
    assert r["settings"]["concurrency"] == 5


# ------------------------------------------------------------------ migration from Milestone 1


def test_milestone1_ledger_upgrades_in_place(pm_home):
    dst = config.db_path()
    shutil.copy(DATA / "ledger_v1.sqlite3", dst)
    raw = sqlite3.connect(dst)
    before = raw.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
    raw.close()
    db, msg = open_or_recover()
    try:
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        assert db.scalar("SELECT COUNT(*) FROM files") == before
        assert db.get_settings()["min_dimension"] == 300  # user setting kept
        assert db.get_settings()["big_video_action"] == "split"  # new default added
        cols = {r[1] for r in db.query("PRAGMA table_info(files)")}
        assert {"album_id", "session_url", "bytes_sent", "upload_path"} <= cols
        from photomover import planner
        planner.plan_albums(db)
        assert verify.final_summary(db)["state"] in ("red", "empty")
    finally:
        db.close()
    # Opening again is a no-op (idempotent migration)
    db2 = Database(dst)
    assert db2.scalar("SELECT COUNT(*) FROM files") == before
    db2.close()


# ------------------------------------------------------------------ Terminal commands


def test_cli_google_commands(fake, scanned, db, capsys, tmp_path, monkeypatch):
    db.close()
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    assert cli.main(["setup-client", str(bad)]) == 2
    good = tmp_path / "client.json"
    good.write_text(json.dumps(FAKE_CLIENT))
    assert cli.main(["setup-client", str(good)]) == 0
    assert cli.main(["account"]) == 1  # not signed in
    d, _ = open_or_recover()
    sign_in_with_fake(authm.AuthManager(d), fake, confirm=False)
    d.close()
    assert cli.main(["upload"]) == 2  # not confirmed yet
    assert "Confirm" in capsys.readouterr().out
    d, _ = open_or_recover()
    am = authm.AuthManager(d)
    am.confirm(am.email)
    d.close()
    assert cli.main(["account"]) == 0
    assert cli.main(["plan"]) == 0
    out = capsys.readouterr().out
    assert "Google requests" in out and "Google storage" in out
    assert cli.main(["upload"]) == 0
    assert "Upload ended (finished)" in capsys.readouterr().out
    assert cli.main(["verify"]) == 0
    assert "verified" in capsys.readouterr().out
    assert cli.main(["retry"]) == 0
    assert cli.main(["signout"]) == 0
    assert cli.main(["account"]) == 1


def test_cli_signin_typed_confirmation(fake, db, monkeypatch, capsys):
    db.close()
    from photomover.fakeapi import write_fake_client
    write_fake_client()

    def fake_cli_sign_in(auth, open_browser=True, timeout=600):
        return sign_in_with_fake(auth, fake, confirm=False)

    monkeypatch.setattr(authm, "cli_sign_in", fake_cli_sign_in)
    monkeypatch.setattr("builtins.input", lambda prompt="": "wrong@example.org")
    assert cli.main(["signin", "--no-browser"]) == 1
    monkeypatch.setattr("builtins.input", lambda prompt="": "Tester@Example.org")
    assert cli.main(["signin", "--no-browser"]) == 0
    assert cli.main(["account"]) == 0
