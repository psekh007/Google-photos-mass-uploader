"""Running in the background: closing windows never stops an upload, and an interrupted upload
continues by itself the next time Photo Mover starts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from photomover import app as appm
from photomover.app import AppState

ROOT = Path(__file__).resolve().parent.parent


class FakeAuth:
    def __init__(self, ok=True, why="", confirmed=True):
        self.ok, self.why, self.confirmed = ok, why, confirmed

    def status(self):
        return {"confirmed": self.confirmed}

    def ready_to_upload(self):
        return self.ok, self.why


def _state(db, auth):
    st = AppState(db=db)
    st.auth = auth
    st.sources = lambda: [{"id": 1}]  # type: ignore[method-assign]
    calls = []
    st.start_upload_cb = lambda: calls.append(time.time())
    return st, calls


def _wait(cond, t=10):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_no_resume_without_an_interrupted_upload(db):
    st, calls = _state(db, FakeAuth())
    assert appm.schedule_auto_resume(st, delay=0.1) is False
    assert st.auto_resume_at is None


def test_resumes_after_interruption(db):
    db.set_kv(appm.UPLOAD_WANTED, "1")
    st, calls = _state(db, FakeAuth())
    assert appm.schedule_auto_resume(st, delay=0.3) is True
    assert st.auto_resume_at is not None
    assert _wait(lambda: calls), "did not continue by itself"
    assert st.auto_resume_at is None


def test_cancel_and_setting_off(db):
    db.set_kv(appm.UPLOAD_WANTED, "1")
    st, calls = _state(db, FakeAuth())
    appm.schedule_auto_resume(st, delay=0.5)
    st.auto_resume_at = None  # what Cancel does
    time.sleep(1.0)
    assert not calls
    db.set_setting("auto_resume", False)
    assert appm.schedule_auto_resume(st, delay=0.1) is False


def test_waits_until_ready_then_gives_up(db, monkeypatch):
    db.set_kv(appm.UPLOAD_WANTED, "1")
    monkeypatch.setattr(appm, "AUTO_RESUME_GIVE_UP", 1.5)
    st, calls = _state(db, FakeAuth(False, "no internet"))
    appm.schedule_auto_resume(st, delay=0.1)
    assert _wait(lambda: st.auto_resume_note == "no internet", 5)
    # It retries every 30 s; move the next try forward and let the give-up deadline pass.
    time.sleep(1.6)
    st.auto_resume_at = time.time()
    assert _wait(lambda: st.auto_resume_at is None, 5)
    assert not calls
    assert db.scalar("SELECT COUNT(*) FROM events WHERE kind='auto_resume_gave_up'") == 1


def test_keeps_waiting_for_sign_in(db, monkeypatch):
    db.set_kv(appm.UPLOAD_WANTED, "1")
    monkeypatch.setattr(appm, "AUTO_RESUME_GIVE_UP", 0.5)
    auth = FakeAuth(False, "Sign in to Google first.", confirmed=False)
    st, calls = _state(db, auth)
    appm.schedule_auto_resume(st, delay=0.1)
    assert _wait(lambda: st.auto_resume_note == "Sign in to Google first.", 5)
    time.sleep(0.8)
    st.auto_resume_at = time.time()
    time.sleep(1.0)
    assert st.auto_resume_at is not None, "gave up while waiting for the person to sign in"
    auth.ok, auth.confirmed = True, True  # the person signs in and confirms
    st.auto_resume_at = time.time()
    assert _wait(lambda: calls, 5)


def test_stop_and_quit_clear_the_wish(db):
    from fastapi.testclient import TestClient

    st = AppState(db=db)
    c = TestClient(appm.create_app(st))
    c.headers["X-PM-Token"] = st.token
    db.set_kv(appm.UPLOAD_WANTED, "1")
    assert c.post("/api/upload/stop", json={}).status_code == 200
    assert not db.get_kv(appm.UPLOAD_WANTED)
    db.set_kv(appm.UPLOAD_WANTED, "1")
    st.auto_resume_at = time.time() + 100
    assert c.get("/api/state").json()["auto_resume_in"] > 0
    assert c.post("/api/upload/auto-cancel", json={}).status_code == 200
    assert st.auto_resume_at is None and not db.get_kv(appm.UPLOAD_WANTED)
    db.set_kv(appm.UPLOAD_WANTED, "1")
    assert c.post("/api/shutdown", json={}).status_code == 200
    assert not db.get_kv(appm.UPLOAD_WANTED) and st.shutdown_reason == "quit in Photo Mover"


@pytest.mark.skipif(sys.platform == "win32", reason="posix only")
def test_background_server_survives_its_launcher(tmp_path):
    home = tmp_path / "pmhome"
    env = dict(os.environ, PHOTOMOVER_HOME=str(home), PHOTOMOVER_MEMORY_KEYRING="1", HOME=str(tmp_path))
    env.pop("PHOTOMOVER_BACKGROUND_CHILD", None)
    run = lambda: subprocess.run([sys.executable, "-m", "photomover", "--background", "--no-browser"],  # noqa: E731
                                 cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
    r = run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "running in the background" in r.stdout
    url = (home / "app.url").read_text().strip()
    token = url.split("t=")[1]
    base = url.split("/?")[0]

    def call(path, body=None):
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-PM-Token": token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())

    try:
        st = call("/api/state")  # the launcher has exited; the server still answers
        assert st["background"] is True
        r2 = run()  # starting again just shows the running one
        assert r2.returncode == 0 and "already running" in r2.stdout
        assert (home / "app.url").read_text().strip() == url
    finally:
        call("/api/shutdown", {})
    assert _wait(lambda: not (home / "app.url").exists(), 30), "background server did not quit"


def test_login_item(tmp_path, monkeypatch):
    import plistlib

    from photomover import mac

    monkeypatch.setenv("HOME", str(tmp_path))
    app = tmp_path / "Applications" / "Photo Mover.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "PhotoMover").write_text("#!/bin/bash\n")
    assert mac.sync_login_agent(True, str(app)) == "on"
    pl = plistlib.loads(mac.login_agent_path().read_bytes())
    assert pl["ProgramArguments"] == [str(app / "Contents" / "MacOS" / "PhotoMover"), "--login"]
    assert mac.sync_login_agent(False, str(app)) == "off" and not mac.login_agent_path().exists()
    # Not from a temporary place (quarantine translocation) or a USB drive.
    assert "Applications" in mac.sync_login_agent(True, "/private/var/folders/x/AppTranslocation/y/Photo Mover.app")
    assert not mac.login_agent_path().exists()


def test_upload_was_interrupted(db):
    from photomover.__main__ import _upload_was_interrupted

    assert _upload_was_interrupted() is False
    db.set_kv(appm.UPLOAD_WANTED, "1")
    assert _upload_was_interrupted() is True
