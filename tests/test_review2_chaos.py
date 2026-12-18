"""Second review: findings of the randomized crash/fault ("chaos") testing."""

from __future__ import annotations

import hashlib
import threading
import time

from photomover import config, fixers, journal, scanner, uploader
from photomover.photos_api import ApiError
from tests.test_fidelity import _run, _setup


def _datefix_setup(db, fake, tmp_path, per=1):
    """Photos without EXIF dates in a folder whose name gives the date: they get a date-fixed copy."""
    from photomover import auth as authm
    from photomover.fakeapi import sign_in_with_fake
    from photomover.fixtures import make_jpeg
    from photomover.photos_api import PhotosClient
    from photomover.quota import QuotaCounter
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    (root / "2012 Summer").mkdir(parents=True)
    for i in range(per):
        (root / "2012 Summer" / f"IMG_{i}.jpg").write_bytes(make_jpeg(320, 300, color=(i * 40, 2, 3)))
    r = scanner.add_source(db, str(root))
    scanner.run_pipeline(db, [r.source_id], keep_awake=False)
    db.set_setting("date_fix", "fix")  # opt in (default: upload as is)
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    c = PhotosClient(a.token_provider(), QuotaCounter(db), timeout_read=5)
    return a, c, root


def test_stale_ledger_is_caught_up_from_the_journal(db, fake, tmp_path):
    """A power cut can lose the ledger's last commits without damaging it. The journal still
    knows what Google created: nothing may be uploaded twice."""
    a, c, _ = _setup(db, fake, tmp_path, per=3)
    assert not _run(db, c, a)[0]
    assert len(fake.items) == 3
    # Roll the ledger back to "not uploaded yet" (what a lost tail of commits looks like).
    with db.write() as cc:
        cc.execute("UPDATE files SET status='ready', media_item_id=NULL, uploaded_at=NULL WHERE status='done'")
        cc.execute("DELETE FROM kv WHERE key=?", (journal.OFFSET_KEY,))
    assert not _run(db, c, a)[0]
    assert len(fake.items) == 3, "uploaded again"
    assert db.scalar("SELECT COUNT(*) FROM files WHERE status='done'") == 3
    # And the catch-up is incremental: a second start reads nothing new.
    assert journal.catch_up(db) == {"files": 0, "parts": 0}


def test_drive_blip_during_date_fix_keeps_the_date(db, fake, tmp_path, monkeypatch):
    a, c, root = _datefix_setup(db, fake, tmp_path)
    orig = fixers.make_date_copy
    gone = root.with_name("Photos.unplugged")
    calls = {"n": 0}

    def flaky(row, src, settings, cancel=None):
        calls["n"] += 1
        if calls["n"] == 1:
            root.rename(gone)
            try:
                return orig(row, src, settings, cancel)
            finally:
                gone.rename(root)
        return orig(row, src, settings, cancel)

    monkeypatch.setattr(uploader.fixers, "make_date_copy", flaky)
    assert not _run(db, c, a)[0]
    f = db.one("SELECT relpath, status, flags FROM files")
    assert f["status"] == "done"
    assert "date_fixed" in f["flags"] and "date_fix_skipped" not in f["flags"], f["flags"]
    it = next(iter(fake.items.values()))
    assert it.sha256 != hashlib.sha256((root / f["relpath"]).read_bytes()).hexdigest()


def test_drive_unplugged_before_size_check_waits(db, fake, tmp_path, monkeypatch):
    a, c, _ = _setup(db, fake, tmp_path, per=1)
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    gone = root.with_name("Photos.unplugged")
    orig = uploader.Uploader._begin_file
    state = {"done": False}

    def begin(self, u):
        orig(self, u)
        if not state["done"]:
            state["done"] = True
            root.rename(gone)
            threading.Timer(1.0, lambda: gone.rename(root)).start()

    monkeypatch.setattr(uploader.Uploader, "_begin_file", begin)
    assert not _run(db, c, a)[0]
    f = db.one("SELECT status, attempts FROM files")
    assert f["status"] == "done" and f["attempts"] == 0, dict(f)


def test_changing_the_work_folder_cleans_old_copies(db, fake, tmp_path):
    a, c, _ = _datefix_setup(db, fake, tmp_path)
    real = c.batch_create

    def boom(items, album_id=None):
        raise ApiError("server", "boom", status=503)

    c.batch_create = boom
    _run(db, c, a, seconds=30, until=lambda up: db.scalar("SELECT status FROM files") == "uploaded_bytes")
    assert db.scalar("SELECT upload_path FROM files")
    custom = tmp_path / "MyWork"
    custom.mkdir()
    db.set_setting("work_dir", str(custom))
    c.batch_create = real
    assert not _run(db, c, a)[0]
    assert db.scalar("SELECT status FROM files") == "done"
    assert [p for p in config.work_dir_default().rglob("*") if p.is_file()] == []


def test_file_edited_mid_upload_uploads_after_one_rescan(db, fake, tmp_path):
    a, c, paths = _setup(db, fake, tmp_path, per=1)
    with db.write() as cc:
        cc.execute("UPDATE files SET status='uploading', bytes_sent=4096")
    p = paths[0]
    p.write_bytes(p.read_bytes() + b"edited")
    time.sleep(0.01)
    sid = db.scalar("SELECT id FROM sources")
    scanner.run_pipeline(db, [sid], keep_awake=False)
    f = db.one("SELECT status, flags, size, bytes_sent FROM files")
    assert f["status"] == "ready" and "changed_since_upload" not in f["flags"], dict(f)
    assert f["size"] == p.stat().st_size and f["bytes_sent"] == 0
    assert not _run(db, c, a)[0]
    assert db.scalar("SELECT status FROM files") == "done" and len(fake.items) == 1


def test_date_copy_survives_a_leftover_from_a_crashed_run(db, tmp_path):
    """A tool left running by a crash used to collide with the next run's copy."""
    from photomover.fixtures import make_jpeg
    src = tmp_path / "IMG_9.jpg"
    src.write_bytes(make_jpeg(320, 300))
    settings = db.get_settings()
    wd = fixers.work_dir(settings) / "datefix"
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "7_IMG_9.jpg").write_bytes(b"half-written by a crashed run")
    row = {"id": 7, "relpath": "x/IMG_9.jpg", "ext": ".jpg", "size": src.stat().st_size,
           "capture_date": "2012-07-01T00:00:00", "date_precision": "day"}
    out = fixers.make_date_copy(row, str(src), settings)
    assert out.endswith("7_IMG_9.jpg")
    assert sorted(p.name for p in wd.iterdir()) == ["7_IMG_9.jpg"]  # no temp files left


def _names(fake):
    import collections
    return collections.Counter(i.filename for i in fake.items.values())


def test_lost_album_add_reply_makes_no_duplicates(db, fake, tmp_path):
    """Google created the batch but the reply was lost: the album is checked, nothing re-uploaded."""
    a, c, _ = _setup(db, fake, tmp_path, per=3)
    fake.inject("batchCreate", "lost_reply")
    assert not _run(db, c, a)[0]
    assert set(_names(fake).values()) == {1}, _names(fake)
    rows = db.query("SELECT status, flags FROM files")
    assert all(r["status"] == "done" and "create_recovered" in r["flags"] for r in rows)
    # The recovered ids are real and verify.
    from photomover import verify
    verify.verify(db, c)
    assert db.scalar("SELECT COUNT(*) FROM files WHERE status='verified'") == 3


def test_lost_reply_item_not_in_album_is_uploaded_again(db, fake, tmp_path, monkeypatch):
    a, c, _ = _setup(db, fake, tmp_path, per=2)
    fake.inject("batchCreate", "lost_reply")
    monkeypatch.setattr(c, "album_items_page", lambda gid, tok=None: ([], None))
    assert not _run(db, c, a)[0]
    rows = db.query("SELECT status, flags FROM files")
    assert all(r["status"] == "done" and "create_unconfirmed" in r["flags"] for r in rows)


def test_album_check_waits_when_google_is_busy(db, fake, tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(uploader.Uploader, "_create_sleep", lambda self, s: sleeps.append(s))
    a, c, _ = _setup(db, fake, tmp_path, per=3)
    fake.inject("batchCreate", "lost_reply")
    fake.inject("search", "429", "503")
    assert not _run(db, c, a)[0]
    assert set(_names(fake).values()) == {1}, _names(fake)
    assert db.scalar("SELECT COUNT(*) FROM files WHERE status='done'") == 3


def test_album_check_after_a_crash_with_an_old_token(db, fake, tmp_path):
    """Crash right after an album-add was sent; on restart its upload token is too old to reuse.
    The album is still checked first, so nothing is uploaded twice."""
    from photomover import planner
    a, c, paths = _setup(db, fake, tmp_path, per=2)
    planner.plan_albums(db)
    alb = db.one("SELECT id, title FROM albums")
    gid = c.create_album(alb["title"])
    rows = db.query("SELECT id, relpath, size FROM files ORDER BY id")
    toks = []
    for r in rows:
        p = tmp_path / "Volumes" / "Archive" / "Photos" / r["relpath"]
        toks.append(c.upload_raw(str(p), r["size"], p.name))
    c.batch_create([(t, (tmp_path / r["relpath"]).name) for t, r in zip(toks, rows, strict=True)], gid)
    # ...the app crashed before it saw the reply:
    with db.write() as cc:
        cc.execute("UPDATE albums SET google_album_id=? WHERE id=?", (gid, alb["id"]))
        for t, r in zip(toks, rows, strict=True):
            cc.execute("UPDATE files SET status='uploaded_bytes', upload_token=?, "
                       "upload_token_at='2020-01-01T00:00:00+00:00', create_attempted_at='2020-01-01T00:00:00+00:00', "
                       "album_id=? WHERE id=?", (t, alb["id"], r["id"]))
    assert not _run(db, c, a)[0]
    assert set(_names(fake).values()) == {1}, _names(fake)
    rows = db.query("SELECT status, flags FROM files")
    assert all(r["status"] == "done" and "create_recovered" in r["flags"] for r in rows), [tuple(r) for r in rows]
