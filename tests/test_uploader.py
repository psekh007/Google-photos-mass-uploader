"""End-to-end uploader tests against the fake Google server (spec section 9)."""

from __future__ import annotations

import hashlib
import io
import os
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from photomover import auth as authm
from photomover import config, fixtures, journal, uploader
from photomover.fakeapi import sign_in_with_fake
from photomover.photos_api import PhotosClient
from photomover.quota import QuotaCounter
from photomover.scanner import add_source, run_pipeline

HAS_EXIFTOOL = bool(__import__("shutil").which("exiftool"))


class Env:
    def __init__(self, db, fake, root, sid, exp):
        self.db, self.fake, self.root, self.sid, self.exp = db, fake, root, sid, exp
        self.auth = authm.AuthManager(db)
        sign_in_with_fake(self.auth, fake)
        self.clients: list[PhotosClient] = []

    def client(self, read_timeout=5.0):
        c = PhotosClient(self.auth.token_provider(), QuotaCounter(self.db), timeout_read=read_timeout)
        self.clients.append(c)
        return c

    def uploader(self, read_timeout=5.0, stall=600, chunk=None, **kw):
        u = uploader.Uploader(self.db, self.client(read_timeout), self.auth, keep_awake=False,
                              stall_seconds=stall, account=self.auth.email, **kw)
        if chunk:
            u._chunk_bytes = lambda: chunk  # type: ignore[method-assign]
        return u

    def status(self):
        return {r["relpath"]: r["status"] for r in self.db.query("SELECT relpath, status FROM files")}

    def sha(self, rel):
        return hashlib.sha256((self.root / rel).read_bytes()).hexdigest()


@pytest.fixture
def env(db, fake, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RESUMABLE_THRESHOLD", 1024 * 1024)  # exercise resumable uploads
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    exp = fixtures.build_test_drive(root, include_huge=False)
    r = add_source(db, str(root))
    assert r.ok, r.message
    run_pipeline(db, [r.source_id], keep_awake=False)
    e = Env(db, fake, root, r.source_id, exp)
    yield e
    for c in e.clients:
        c.close()


def run(up, timeout=60.0):
    up.start()
    up.join(timeout)
    assert not up.running, f"uploader still running in phase {up.phase}: {up.message}"
    return up


def wait_for(cond, timeout=20.0, step=0.05):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        time.sleep(step)
    return False


def expected_uploads(env):
    return {rel for rel, e in env.exp.items() if e.status == "ready"
            and env.db.scalar("SELECT status FROM files WHERE relpath=?", (rel,)) in ("ready", "done")}


# ---------------------------------------------------------------- happy path


def test_full_upload(env):
    before = fixtures.snapshot_tree(env.root)
    want = expected_uploads(env)
    assert len(want) >= 10
    up = run(env.uploader())
    assert up.phase == "done", up.message
    st = env.status()
    assert {r for r, s in st.items() if s == "done"} == want
    # nothing that pre-flight excluded was sent
    names = Counter(i.filename for i in env.fake.items.values())
    assert "notes.txt" not in names and "IMG_0001 copy.JPG" not in names
    assert all(n == 1 for n in names.values()), names
    # bytes Google got == bytes on the drive (except date-fixed copies)
    by_name = {i.filename: i for i in env.fake.items.values()}
    fixed = {r["relpath"] for r in env.db.query("SELECT relpath FROM files WHERE flags LIKE '%date_fixed%'")}
    for rel in want - fixed:
        assert by_name[os.path.basename(rel)].sha256 == env.sha(rel), rel
    # albums named by folder, items in the right album
    titles = {v["title"] for v in env.fake.albums.values()}
    assert {"2019 Iceland", "Family/2012 Christmas", "Videos", "Undated"} <= titles
    alb = {aid: v["title"] for aid, v in env.fake.albums.items()}
    assert alb[by_name["IMG_0002.JPG"].album_id] == "2019 Iceland"
    # source drive untouched
    assert fixtures.snapshot_tree(env.root) == before
    # journal holds every created item
    assert len(list(journal.read())) == len(want)
    # ledger: every done file has a media item id; run recorded
    assert env.db.scalar("SELECT COUNT(*) FROM files WHERE status='done' AND media_item_id IS NULL") == 0
    run_row = env.db.one("SELECT * FROM runs WHERE mode='upload'")
    assert run_row["stop_reason"] == "finished" and run_row["files_done"] == len(want)
    # work folder cleaned up
    wd = config.work_dir_default()
    assert not wd.exists() or not any(p.is_file() for p in wd.rglob("*"))


def test_second_run_uploads_nothing(env):
    run(env.uploader())
    n_items = len(env.fake.items)
    reqs = env.fake.photos_requests
    up = run(env.uploader())
    assert up.phase == "done"
    assert len(env.fake.items) == n_items
    assert env.fake.photos_requests == reqs  # not even a listing: resume comes from the ledger only


@pytest.mark.skipif(not HAS_EXIFTOOL, reason="exiftool missing")
def test_date_fixed_copy_is_uploaded(env):
    from PIL import Image

    env.db.set_setting("date_fix", "fix")  # opt-in (default is as_is)
    run(env.uploader())
    item = next(i for i in env.fake.items.values() if i.filename == "scan001.jpg")
    assert item.sha256 != env.sha("Family/2012 Christmas/scan001.jpg")  # a copy, not the original
    exif = Image.open(io.BytesIO(item.data)).getexif()
    assert exif.get(306) == "2012:01:01 12:00:00"  # DateTime written into the copy
    row = env.db.one("SELECT flags, upload_path FROM files WHERE relpath='Family/2012 Christmas/scan001.jpg'")
    assert "date_fixed" in row["flags"] and row["upload_path"] is None
    item2 = next(i for i in env.fake.items.values() if i.filename == "IMG_20190704_123456.jpg")
    assert Image.open(io.BytesIO(item2.data)).getexif().get(306) == "2019:07:04 12:34:56"


def test_date_fix_off_uploads_originals(env):
    assert env.db.get_settings()["date_fix"] == "as_is"  # the default: files go up unchanged
    run(env.uploader())
    item = next(i for i in env.fake.items.values() if i.filename == "scan001.jpg")
    assert item.sha256 == env.sha("Family/2012 Christmas/scan001.jpg")


def test_flat_mode_no_albums(env):
    env.db.set_setting("album_mode", "flat")
    run(env.uploader())
    assert env.fake.albums == {}
    assert all(i.album_id is None for i in env.fake.items.values())


def test_album_split_into_parts(env, monkeypatch):
    monkeypatch.setattr(config, "ALBUM_SAFE_ITEMS", 2)
    from photomover import planner
    monkeypatch.setattr(planner.plan_albums, "__defaults__", (2, False))
    run(env.uploader())
    titles = Counter(v["title"] for v in env.fake.albums.values())
    assert "2019 Iceland (Part 1)" in titles and "2019 Iceland (Part 2)" in titles
    assert all(v["count"] <= 2 for v in env.fake.albums.values())


# ---------------------------------------------------------------- faults


def test_transient_faults_are_retried(env):
    env.fake.inject("upload", "429", "500", "drop", "503", None, "drop_mid")
    env.fake.inject("batchCreate", "500", "drop")
    env.fake.inject("albums", "503")
    up = run(env.uploader(), timeout=120)
    assert up.phase == "done", up.message
    assert {r for r, s in env.status().items() if s == "done"} == expected_uploads(env)
    names = Counter(i.filename for i in env.fake.items.values())
    assert all(n == 1 for n in names.values()), names
    assert env.db.scalar("SELECT COUNT(*) FROM files WHERE attempts > 0") >= 1


def test_hang_times_out_and_retries(env):
    env.fake.hang_seconds = 3
    env.fake.inject("upload", "hang")
    up = run(env.uploader(read_timeout=1.0), timeout=120)
    assert up.phase == "done"


def test_lost_batchcreate_reply_never_loses_files(env):
    """Google created the items but the reply never arrived. Every file must still end up done,
    and the items Google already made are found in their album, not uploaded twice."""
    import collections
    env.fake.inject("batchCreate", "lost_reply")
    up = run(env.uploader(), timeout=120)
    assert up.phase == "done"
    assert {r for r, s in env.status().items() if s == "done"} == expected_uploads(env)
    flagged = env.db.scalar("SELECT COUNT(*) FROM files WHERE flags LIKE '%create_recovered%'")
    assert flagged >= 1
    per_album = collections.Counter((i.album_id, i.filename) for i in env.fake.items.values())
    assert max(per_album.values()) == 1, per_album


def test_rejected_item_fails_after_cap_and_others_finish(env):
    env.fake.reject_names.add("random.png")
    want = expected_uploads(env)
    up = run(env.uploader(), timeout=120)
    r = env.db.one("SELECT * FROM files WHERE relpath='Undated/random.png'")
    assert r["status"] == "failed" and r["reason"] == "rejected_by_google"
    assert "Unsupported" in r["last_error"]
    assert up.phase == "done"
    assert env.db.scalar("SELECT COUNT(*) FROM files WHERE status='done'") == len(want) - 1


def test_resumable_interrupted_then_resumed_from_offset(env):
    big = env.root / "Videos" / "long.mp4"
    data = os.urandom(3 * 1024 * 1024 + 123)
    big.write_bytes(data)
    run_pipeline(env.db, [env.sid], keep_awake=False)
    # make it the only thing to upload
    env.db.conn.execute("UPDATE files SET status='skipped' WHERE relpath <> 'Videos/long.mp4' AND status='ready'")
    env.fake.hang_seconds = 30
    env.fake.inject("chunk", None, "hang")  # 1st chunk ok, 2nd hangs
    up = env.uploader(read_timeout=60, chunk=1024 * 1024)
    up.start()
    assert wait_for(lambda: env.fake.requests.get("POST /upload-session/" + next(iter(env.fake.sessions), ""), 0) >= 0
                    and any(s.received >= 1024 * 1024 for s in env.fake.sessions.values()), 20)
    time.sleep(0.3)
    up.stop(wait=30)  # Stop abandons the in-flight chunk; session stays in the ledger
    row = env.db.one("SELECT * FROM files WHERE relpath='Videos/long.mp4'")
    assert row["status"] == "uploading" and row["session_url"] and row["bytes_sent"] == 1024 * 1024
    sess = next(iter(env.fake.sessions.values()))
    assert sess.received == 1024 * 1024
    # "restart the app": a new uploader resumes from the confirmed offset
    up2 = run(env.uploader(chunk=1024 * 1024), timeout=60)
    assert up2.phase == "done"
    assert len(env.fake.sessions) == 1  # no new session: resumed
    item = next(i for i in env.fake.items.values() if i.filename == "long.mp4")
    assert item.sha256 == hashlib.sha256(data).hexdigest()


def test_quota_exhausted_pauses_until_reset(env, monkeypatch):
    env.fake.quota_limit = 6
    up = env.uploader()
    up.start()
    assert wait_for(lambda: up.phase == "daily_limit", 30), (up.phase, up.message)
    assert "resuming automatically" in up.message and up.resume_at
    assert QuotaCounter(env.db).exhausted_today()
    up.stop(wait=30)
    assert not up.running
    # nothing left in an impossible state
    bad = env.db.scalar("SELECT COUNT(*) FROM files WHERE status='uploading' AND session_url IS NULL "
                        "AND bytes_sent > 0")
    assert bad == 0
    # next day: quota available again
    env.fake.quota_limit = None
    from photomover import quota as qm
    monkeypatch.setattr(qm, "quota_day", lambda now=None: "2099-01-01")
    up2 = run(env.uploader(), timeout=120)
    assert up2.phase == "done"
    assert {r for r, s in env.status().items() if s == "done"} == expected_uploads(env)


def test_own_counter_stops_before_google_limit(env):
    env.db.set_setting("daily_request_limit", config.QUOTA_RESERVE + 5)
    up = env.uploader()
    up.start()
    assert wait_for(lambda: up.phase == "daily_limit", 30), (up.phase, up.message)
    up.stop(wait=30)
    assert QuotaCounter(env.db).used_today() <= config.QUOTA_RESERVE + 5
    # tokens already uploaded were turned into items (creates may use the reserve)
    assert env.db.scalar("SELECT COUNT(*) FROM files WHERE status='uploaded_bytes'") == 0


def test_drive_disconnect_waits_and_resumes(env):
    env.fake.hang_seconds = 1
    up = env.uploader()
    moved = env.root.parent.parent.with_name("Archive-unplugged")
    env.root.parent.rename(moved)  # unplug before start
    up.start()
    assert wait_for(lambda: up.phase == "waiting_drive", 30), (up.phase, up.message)
    moved.rename(env.root.parent)  # plug back in
    up.join(90)
    assert not up.running and up.phase == "done", (up.phase, up.message)
    ev = [e["kind"] for e in env.db.recent_events(200)]
    assert "drive_disconnected" in ev


def test_network_loss_waits(env, monkeypatch):
    up = env.uploader()
    online = {"v": False}
    monkeypatch.setattr(up.client, "probe_internet", lambda: online["v"])
    env.fake.inject("upload", *(["drop"] * 3))
    up.start()
    assert wait_for(lambda: up.phase == "waiting_network", 30), (up.phase, up.message)
    env.fake.faults.clear()  # the connection is fine again
    online["v"] = True
    up.join(90)
    assert up.phase == "done"
    assert env.db.scalar("SELECT MAX(attempts) FROM files") == 0  # offline time is not the file's fault


def test_pause_and_resume(env):
    env.fake.hang_seconds = 0.5
    up = env.uploader()
    up.start()
    up.pause()
    assert wait_for(lambda: up.phase == "paused", 30), up.phase
    n = len(env.fake.items)
    time.sleep(1.0)
    assert len(env.fake.items) == n  # nothing new while paused (creates of finished uploads are allowed)
    up.resume()
    up.join(60)
    assert up.phase == "done"


def test_signed_out_mid_run(env):
    up = env.uploader()
    env.fake.revoke_all()
    up.start()
    assert wait_for(lambda: up.phase == "signed_out", 30), (up.phase, up.message)
    up.stop(wait=30)
    assert not up.running


def test_photos_disabled_blocks_with_explanation(env):
    env.fake.photos_disabled = True
    up = env.uploader()
    up.start()
    assert wait_for(lambda: up.phase == "blocked", 30), (up.phase, up.message)
    assert "How to set up Google" in up.message
    up.stop(wait=30)


def test_changed_file_not_uploaded(env):
    p = env.root / "Undated" / "random.png"
    p.write_bytes(p.read_bytes() + b"extra")
    up = run(env.uploader())
    assert up.phase == "done"
    assert "random.png" not in {i.filename for i in env.fake.items.values()}
    r = env.db.one("SELECT status, last_error FROM files WHERE relpath='Undated/random.png'")
    assert r["status"] == "ready" and "changed" in r["last_error"]


def test_stall_watchdog_reconnects(env):
    env.fake.hang_seconds = 4
    env.fake.inject("upload", "hang")
    up = env.uploader(read_timeout=30, stall=1)
    run(up, timeout=120)
    assert up.phase == "done"
    assert "stalled" in [e["kind"] for e in env.db.recent_events(300)]


# ---------------------------------------------------------------- crash recovery


def _crash_after_upload(env):
    """Simulate a crash right after Google returned upload tokens (before batchCreate)."""
    from photomover import planner
    planner.plan_albums(env.db)
    c = env.client()
    rows = env.db.query("SELECT * FROM files WHERE status='ready' LIMIT 3")
    for r in rows:
        tok = c.upload_raw(str(env.root / r["relpath"]), r["size"], os.path.basename(r["relpath"]))
        env.db.set_status(r["id"], "queued")
        env.db.set_status(r["id"], "uploading")
        env.db.set_status(r["id"], "uploaded_bytes", upload_token=tok,
                          upload_token_at=__import__("photomover.db", fromlist=["now_iso"]).now_iso())
    return [r["relpath"] for r in rows]


def test_crash_with_fresh_tokens_only_creates(env):
    rels = _crash_after_upload(env)
    uploads_before = env.fake.requests["POST /v1/uploads"]
    env.db.set_setting("date_fix", "as_is")
    up = run(env.uploader())
    assert up.phase == "done"
    for rel in rels:
        assert env.status()[rel] == "done"
    # the 3 recovered files were not uploaded again
    total_done = env.db.scalar("SELECT COUNT(*) FROM files WHERE status='done'")
    assert env.fake.requests["POST /v1/uploads"] - uploads_before == total_done - 3


def test_crash_with_expired_tokens_reuploads(env):
    rels = _crash_after_upload(env)
    env.db.conn.execute("UPDATE files SET upload_token_at='2000-01-01T00:00:00+00:00' WHERE status='uploaded_bytes'")
    up = run(env.uploader())
    assert up.phase == "done"
    for rel in rels:
        assert env.status()[rel] == "done"


def test_journal_replay_after_restore(env):
    run(env.uploader())
    done = env.db.scalar("SELECT COUNT(*) FROM files WHERE status='done'")
    # pretend the ledger was restored from an old backup: uploads forgotten
    env.db.conn.execute("UPDATE files SET status='ready', media_item_id=NULL WHERE status='done'")
    res = journal.replay(env.db)
    assert res["files"] == done
    n_items = len(env.fake.items)
    run(env.uploader())
    assert len(env.fake.items) == n_items  # nothing re-uploaded


def test_ledger_never_has_tokens_in_logs(env, pm_home):
    run(env.uploader())
    logs = "\n".join(p.read_text(errors="replace") for p in (pm_home / "logs").glob("*.log*")) \
        if (pm_home / "logs").exists() else ""
    assert "upload-token-" not in logs and "ya29." not in logs and "upload-session/" not in logs


# ---------------------------------------------------------------- units


def test_in_window():
    import datetime as dt
    assert uploader._in_window(dt.time(23, 0), "22:00", "07:00")
    assert uploader._in_window(dt.time(3, 0), "22:00", "07:00")
    assert not uploader._in_window(dt.time(12, 0), "22:00", "07:00")
    assert uploader._in_window(dt.time(12, 0), "09:00", "17:00")
    assert not uploader._in_window(dt.time(12, 0), "bad", "17:00")


def test_backoff_grows_and_caps():
    assert uploader.backoff_seconds(1) < uploader.backoff_seconds(8)
    assert uploader.backoff_seconds(50) <= 900 * 1.5
    assert 5 <= uploader.backoff_seconds(1, retry_after=5) <= 7


def test_progress_numbers(env):
    p = uploader.progress_numbers(env.db)
    assert p["percent"] == 0 and p["remaining_files"] > 0
    run(env.uploader())
    p = uploader.progress_numbers(env.db)
    assert p["percent"] == 100 and p["done"]


def test_bandwidth_limit_applied(env):
    env.db.set_setting("bandwidth_limit_mbps", 3)
    env.db.set_setting("night_full_speed", False)
    up = env.uploader()
    up._update_rate()
    assert up.throttle.rate == 3 * 1024 * 1024


def test_rerun_after_success_keeps_files_unique_in_google(env, tmp_path: Path):
    run(env.uploader())
    # rescan: nothing changed -> nothing new
    run_pipeline(env.db, [env.sid], keep_awake=False)
    n = len(env.fake.items)
    run(env.uploader())
    assert len(env.fake.items) == n


def test_stop_during_an_album_add_still_cuts_hanging_uploads_quickly(env):
    """Real Mac: Quit while an album-add was running left in-flight uploads going until they
    finished (~45 s), so the app stayed alive and a quick reopen showed nothing. The uploads
    must be cut as soon as the album-add has its answer."""
    big = env.root / "Videos" / "long.mp4"
    big.write_bytes(os.urandom(3 * 1024 * 1024 + 123))
    run_pipeline(env.db, [env.sid], keep_awake=False)
    env.db.conn.execute("UPDATE files SET status='skipped' WHERE relpath <> 'Videos/long.mp4' AND status='ready'")
    env.fake.hang_seconds = 40
    env.fake.inject("chunk", None, "hang")  # 1st chunk ok, 2nd hangs
    up = env.uploader(read_timeout=60, chunk=1024 * 1024)
    up.start()
    assert wait_for(lambda: any(s.received >= 1024 * 1024 for s in env.fake.sessions.values()), 20)
    time.sleep(0.3)
    fake_create = threading.Thread(target=time.sleep, args=(1.0,), daemon=True)  # an album-add in progress
    fake_create.start()
    up._create_thread = fake_create
    t0 = time.monotonic()
    up.stop(wait=20)
    assert not up.running and time.monotonic() - t0 < 15
    row = env.db.one("SELECT * FROM files WHERE relpath='Videos/long.mp4'")
    assert row["status"] == "uploading" and row["session_url"]  # resumes from the ledger later
