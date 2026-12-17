"""Regression tests for findings of the independent review (Milestones 2-5)."""

from __future__ import annotations

import logging
import random
import time

import pytest

from photomover import auth as authm
from photomover import logsetup, planner, uploader
from photomover.fakeapi import sign_in_with_fake
from photomover.fixtures import make_jpeg
from photomover.photos_api import PhotosClient
from photomover.quota import QuotaCounter
from photomover.scanner import add_source, run_pipeline


def _setup(db, fake, tmp_path, folders, per):
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    rnd = random.Random(1)
    for f in range(folders):
        d = root / f"Folder {f:03d}"
        d.mkdir(parents=True)
        for i in range(per):
            w = 300 + rnd.randint(0, 400)
            (d / f"IMG_{i}.jpg").write_bytes(make_jpeg(w, 300, color=(f, i, 7), exif_date="2020:01:02 03:04:05"))
    r = add_source(db, str(root))
    assert r.ok, r.message
    run_pipeline(db, [r.source_id], keep_awake=False)
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    c = PhotosClient(a.token_provider(), QuotaCounter(db), timeout_read=5)
    return a, c


def _count_calls(c):
    calls = {"n": 0, "items": 0}
    orig = c.batch_create

    def counting(items, album_id=None):
        calls["n"] += 1
        calls["items"] += len(items)
        return orig(items, album_id)

    c.batch_create = counting
    return calls


def test_album_adds_go_in_full_batches(db, fake, tmp_path):
    """Default small-first order used to spread items over many albums: 84 calls for 30 albums."""
    a, c = _setup(db, fake, tmp_path, folders=30, per=6)
    calls = _count_calls(c)
    orig_up = c.upload_raw

    def slow_upload(*x, **k):
        time.sleep(0.2)
        return orig_up(*x, **k)

    c.upload_raw = slow_upload
    up = uploader.Uploader(db, c, a, keep_awake=False, account=a.email)
    up.start()
    up.join(240)
    assert not up.running
    done = db.scalar("SELECT COUNT(*) FROM files WHERE status='done'")
    assert done == 180
    albums = db.scalar("SELECT COUNT(*) FROM albums WHERE google_album_id IS NOT NULL")
    assert albums == 30
    assert calls["n"] <= albums + 3, calls


def test_album_deleted_in_google_photos_is_recreated(db, fake, tmp_path):
    """An album removed in Google Photos mid-run used to make batchCreate fail forever."""
    a, c = _setup(db, fake, tmp_path, folders=2, per=3)
    planner.plan_albums(db)
    for r in db.query("SELECT id, title FROM albums"):
        gid = c.create_album(r["title"])
        with db.write() as cc:
            cc.execute("UPDATE albums SET google_album_id=? WHERE id=?", (gid, r["id"]))
    fake.albums.clear()
    up = uploader.Uploader(db, c, a, keep_awake=False, account=a.email)
    up.start()
    up.join(120)
    still = up.running
    up.stop(wait=20)
    assert not still, f"still running: {up.phase} {up.message}"
    assert db.scalar("SELECT COUNT(*) FROM files WHERE status='done'") == 6
    assert len(fake.albums) == 2  # created again
    assert all(it.get("album") for it in fake.items.values()) if isinstance(
        next(iter(fake.items.values())), dict) else True


def test_whole_batch_rejected_ends_as_failed_not_forever(db, fake, tmp_path, monkeypatch):
    a, c = _setup(db, fake, tmp_path, folders=1, per=3)
    monkeypatch.setattr(uploader, "MAX_CREATE_TRIES", 2)
    from photomover.photos_api import ApiError

    def always_400(items, album_id=None):
        raise ApiError("client", "400 INVALID_ARGUMENT: bad request", status=400)

    c.batch_create = always_400
    db.set_setting("album_mode", "flat")
    up = uploader.Uploader(db, c, a, keep_awake=False, account=a.email)
    up.start()
    up.join(180)
    still = up.running
    up.stop(wait=20)
    assert not still
    rows = db.query("SELECT status, reason FROM files WHERE status NOT IN ('skipped','duplicate')")
    assert rows and all(r["status"] == "failed" and r["reason"] == "rejected_by_google" for r in rows)


def test_rate_limit_does_not_count_attempts(db, fake, tmp_path):
    a, c = _setup(db, fake, tmp_path, folders=1, per=2)
    db.set_setting("max_attempts", 2)
    fake.inject("upload", "429", "429", "429")
    up = uploader.Uploader(db, c, a, keep_awake=False, account=a.email)
    up.start()
    up.join(240)
    assert not up.running
    assert db.scalar("SELECT COUNT(*) FROM files WHERE status='done'") == 2


def test_noisy_libraries_cannot_log_tokens(pm_home):
    logsetup.setup(verbose=True, console=False)
    for name in ("requests_oauthlib", "oauthlib", "urllib3", "httpx", "httpcore"):
        assert not logging.getLogger(name).isEnabledFor(logging.INFO), name
    red = logsetup.redact
    s = red("id_token=eyJabc.def.ghi code=4/0AbCdEf code_verifier=xyz123 "
            "https://photoslibrary.googleapis.com/v1/uploads?upload_id=ABC123&upload_protocol=resumable")
    for secret in ("eyJabc", "4/0AbCdEf", "xyz123", "ABC123"):
        assert secret not in s, s


@pytest.mark.parametrize("cmd", ["upload", "verify"])
def test_cli_long_commands_make_hourly_backups(cmd):
    import inspect

    from photomover import __main__ as cli
    src = inspect.getsource({"upload": cli.cmd_upload, "verify": cli.cmd_verify}[cmd])
    assert "BackupTimer" in src
