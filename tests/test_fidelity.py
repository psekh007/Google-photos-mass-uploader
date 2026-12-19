"""Second review: places where the fake Google used to be kinder than the real one.

Each test makes the fake behave like real Google in one awkward way and checks Photo Mover
copes without losing, failing or duplicating anything.
"""

from __future__ import annotations

import hashlib
import random
import time

import httpx
import pytest

from photomover import auth as authm
from photomover import planner, uploader, verify
from photomover.fakeapi import sign_in_with_fake
from photomover.fixtures import make_jpeg
from photomover.photos_api import ApiError, PhotosClient, classify_response
from photomover.quota import QuotaCounter
from photomover.scanner import add_source, run_pipeline


def _setup(db, fake, tmp_path, folders=1, per=3, before_scan=None):
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    rnd = random.Random(2)
    paths = []
    for f in range(folders):
        d = root / f"Folder {f:03d}"
        d.mkdir(parents=True)
        for i in range(per):
            p = d / f"IMG_{i}.jpg"
            p.write_bytes(make_jpeg(300 + rnd.randint(0, 300), 300, color=(f, i, 9),
                                    exif_date="2020:01:02 03:04:05"))
            paths.append(p)
    if before_scan:
        before_scan(paths)
    r = add_source(db, str(root))
    assert r.ok, r.message
    run_pipeline(db, [r.source_id], keep_awake=False)
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    c = PhotosClient(a.token_provider(), QuotaCounter(db), timeout_read=5)
    return a, c, paths


def _run(db, c, a, seconds=120, until=None):
    up = uploader.Uploader(db, c, a, keep_awake=False, account=a.email)
    up.start()
    end = time.monotonic() + seconds
    while up.running and time.monotonic() < end:
        if until and until(up):
            break
        time.sleep(0.1)
    still = up.running
    phase, msg = up.phase, up.message
    up.stop(wait=20)
    return still, phase, msg


def _counts(db):
    return {r["status"]: r["n"] for r in db.query("SELECT status, COUNT(*) n FROM files GROUP BY status")}


def _resp(code, message, status="", details=None):
    body = {"error": {"code": code, "status": status, "message": message}}
    if details:
        body["error"]["details"] = details
    return httpx.Response(code, json=body, request=httpx.Request("GET", "http://x"))


@pytest.mark.parametrize("code,status,message,kind", [
    (403, "RESOURCE_EXHAUSTED", "The user's Drive storage quota has been exceeded.", "storage"),
    (400, "FAILED_PRECONDITION", "Storage is full", "storage"),
    (403, "PERMISSION_DENIED", "Request had insufficient authentication scopes.", "auth_scope"),
    (429, "RESOURCE_EXHAUSTED", "Quota exceeded for quota metric 'All requests' and limit 'All requests per day'",
     "quota"),
    (429, "RESOURCE_EXHAUSTED", "Too many requests", "rate"),
    (503, "UNAVAILABLE", "Backend error", "server"),
])
def test_classify_response(code, status, message, kind):
    assert classify_response(_resp(code, message, status)).kind == kind


def test_error_details_are_kept_in_the_message():
    e = classify_response(_resp(403, "Permission denied", "PERMISSION_DENIED", details=[
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED",
         "metadata": {"service": "photoslibrary.googleapis.com"}}]))
    assert e.kind == "not_enabled"
    assert "photoslibrary.googleapis.com" in str(e)


def test_batch_get_with_repeated_ids(db, fake, tmp_path):
    """Real Google refuses a batchGet that names an id twice (identical files share one item)."""
    a, c, _ = _setup(db, fake, tmp_path, per=1)
    assert not _run(db, c, a)[0]
    mid = db.scalar("SELECT media_item_id FROM files WHERE status='done'")
    res = c.batch_get([mid, mid, "nope"])
    assert [r.found for r in res] == [True, True, False]


def test_identical_files_verify_and_library_matches_count_as_verified(db, fake, tmp_path):
    """Google dedupes identical bytes and may return an item this app can't read back."""
    fake.dedupe = True

    def prep(paths):
        paths[1].write_bytes(paths[0].read_bytes())  # an exact copy under another name
        fake.preexisting.add(hashlib.sha256(paths[2].read_bytes()).hexdigest())

    a, c, paths = _setup(db, fake, tmp_path, per=3, before_scan=prep)
    assert not _run(db, c, a)[0]
    out = verify.verify(db, c)
    rows = db.query("SELECT status, flags FROM files WHERE status NOT IN ('skipped','duplicate')")
    assert rows and all(r["status"] == "verified" for r in rows), (rows, out)
    assert any("matched_existing" in (r["flags"] or "") for r in rows)
    assert out["counts"].get("matched_existing", 0) >= 1


def test_google_outage_waits_instead_of_failing_files(db, fake, tmp_path, monkeypatch):
    """A long Google outage used to burn every file's attempts and leave them failed."""
    monkeypatch.setattr(uploader, "OUTAGE_WAIT_MIN", 1.0)
    monkeypatch.setattr(uploader, "OUTAGE_WAIT_MAX", 2.0)
    a, c, _ = _setup(db, fake, tmp_path, folders=2, per=4)
    db.set_setting("max_attempts", 3)
    seen = set()
    fake.outage_until = time.time() + 8
    still, *_ = _run(db, c, a, seconds=180, until=lambda up: seen.add(up.phase) and False)
    assert not still
    counts = _counts(db)
    assert counts.get("failed", 0) == 0, counts
    assert counts.get("done") == 8, counts
    assert "waiting_google" in seen


@pytest.mark.parametrize("where", ["upload", "item"])
def test_google_storage_full_pauses_without_failing(db, fake, tmp_path, where):
    a, c, _ = _setup(db, fake, tmp_path, per=3)
    db.set_setting("album_mode", "flat")
    fake.storage_full = where
    still, phase, msg = _run(db, c, a, seconds=60, until=lambda up: up.phase == "storage_full")
    assert phase == "storage_full", (phase, msg)
    assert "storage" in msg.lower()
    assert _counts(db).get("failed", 0) == 0
    # Space freed: it carries on by itself.
    fake.storage_full = None
    still, phase, msg = _run(db, c, a, seconds=120)
    assert not still, (phase, msg)
    assert _counts(db).get("done") == 3


def test_missing_permission_says_sign_in_again(db, fake, tmp_path):
    a, c, _ = _setup(db, fake, tmp_path, per=1)
    fake.inject("upload", "403scope")
    still, phase, msg = _run(db, c, a, seconds=60, until=lambda up: up.phase == "blocked")
    assert phase == "blocked"
    assert "sign in again" in msg.lower()
    assert _counts(db).get("failed", 0) == 0


def test_album_add_429_without_retry_after_waits_30s(db, fake, tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(uploader.Uploader, "_create_sleep", lambda self, s: sleeps.append(s))
    a, c, _ = _setup(db, fake, tmp_path, per=2)
    fake.inject("batchCreate", "429bare", "429bare")
    still, *_ = _run(db, c, a)
    assert not still
    assert _counts(db).get("done") == 2
    assert sleeps[:2] == [30.0, 60.0], sleeps


@pytest.mark.parametrize("code", [400, 403, 404])
def test_deleted_album_recreated_once(db, fake, tmp_path, code):
    a, c, _ = _setup(db, fake, tmp_path, folders=1, per=3)
    planner.plan_albums(db)
    r = db.query("SELECT id, title FROM albums")[0]
    gid = c.create_album(r["title"])
    with db.write() as cc:
        cc.execute("UPDATE albums SET google_album_id=? WHERE id=?", (gid, r["id"]))
    fake.delete_album(gid, code)
    assert c.album_exists(gid) is False
    still, *_ = _run(db, c, a)
    assert not still
    assert _counts(db).get("done") == 3
    assert len(fake.albums) == 1  # recreated exactly once
    new = db.scalar("SELECT google_album_id FROM albums WHERE id=?", (r["id"],))
    assert new and new != gid and all(it.album_id == new for it in fake.items.values())


def test_album_exists_unknown_on_network_error(db, fake, tmp_path):
    a, c, _ = _setup(db, fake, tmp_path, per=1)
    gid = c.create_album("x")
    fake.inject("albums", "503", "503", "503", "503", "503", "503")
    assert c.album_exists(gid) is None


def test_one_bad_item_does_not_reupload_the_rest(db, fake, tmp_path, monkeypatch):
    """Google refusing a whole batch over one item: split with the same tokens, no re-uploads."""
    monkeypatch.setattr(uploader, "MAX_CREATE_TRIES", 2)
    a, c, _ = _setup(db, fake, tmp_path, per=6)
    db.set_setting("album_mode", "flat")
    orig = c.batch_create

    def picky(items, album_id=None):
        if any(name == "IMG_3.jpg" for _, name in items):
            raise ApiError("client", "400 INVALID_ARGUMENT: Request contains an invalid media item", status=400)
        return orig(items, album_id)

    c.batch_create = picky
    uploads = {"n": 0}
    orig_up = c.upload_raw

    def counting(*x, **k):
        uploads["n"] += 1
        return orig_up(*x, **k)

    c.upload_raw = counting
    still, *_ = _run(db, c, a, seconds=180)
    assert not still
    rows = {r["relpath"].rsplit("/", 1)[-1]: r for r in db.query("SELECT relpath, status, reason FROM files")}
    assert rows["IMG_3.jpg"]["status"] == "failed"
    assert rows["IMG_3.jpg"]["reason"] == "rejected_by_google"
    assert sum(1 for r in rows.values() if r["status"] == "done") == 5
    assert uploads["n"] == 5 + uploader.REJECT_TRIES, uploads


def test_client_file_without_secret_explains_what_to_do():
    import json as _json

    from photomover.auth import AuthError, parse_client_config
    with pytest.raises(AuthError) as ei:
        parse_client_config(_json.dumps({"installed": {"client_id": "1-x.apps.googleusercontent.com"}}))
    assert "only once" in str(ei.value) and "NEW" in str(ei.value)


def test_long_album_add_limit_is_shown_and_logged(db, fake, tmp_path, monkeypatch, caplog):
    """Overnight Windows test: three hours of 429s on batchCreate only showed up in the log.
    Now the reason is logged in full and the wait is shown on screen with the next try time."""
    import logging

    monkeypatch.setattr(uploader.Uploader, "_create_sleep", lambda self, s: None)
    monkeypatch.setattr(uploader, "CREATE_RATE_SHOW", 60.0)
    phases = []
    real_wait = uploader.Uploader._wait

    def spy(self, kind, recheck_s, message, resume_at=None):
        phases.append((kind, message, resume_at))
        return real_wait(self, kind, 0.05, message, resume_at)

    monkeypatch.setattr(uploader.Uploader, "_wait", spy)
    a, c, _ = _setup(db, fake, tmp_path, per=2)
    fake.inject("batchCreate", "429bare", "429bare", "429bare")
    with caplog.at_level(logging.WARNING, logger="photomover.uploader"):
        still, *_ = _run(db, c, a)
    assert not still and _counts(db).get("done") == 2
    shown = [p for p in phases if p[0] == "google"]
    assert shown and "limiting how fast new photos can be added" in shown[0][1] and shown[0][2]
    assert "next try at" in shown[0][1]
    assert any("Google is limiting new items (HTTP 429" in r.getMessage() for r in caplog.records)
    assert db.scalar("SELECT COUNT(*) FROM events WHERE kind='google_limit_over'") == 1


def test_big_videos_are_paced_by_volume_and_grouped(db, fake, tmp_path, monkeypatch):
    """Windows test: ~25 GB of video at once, and later ~45 GB in 20 minutes, each set off
    Google's per-user 'concurrent write request' limit for hours. Large items are now added at
    an hourly pace (in GB), grouped up to 10 GB per request, while small ones are never held."""
    monkeypatch.setattr(uploader, "BIG_CREATE_BYTES", 1)  # every test file counts as large
    batches = []
    a, c, paths = _setup(db, fake, tmp_path, per=3)
    sizes = sorted(p.stat().st_size for p in paths)
    # Room for two of the three files in "this hour".
    db.set_kv("big_video_gb_per_hour", (sizes[0] + sizes[1] + 1) / 1e9)
    orig = c.batch_create

    def spy(items, album_id=None):
        batches.append(len(items))
        return orig(items, album_id)

    monkeypatch.setattr(c, "batch_create", spy)
    still, phase, msg = _run(db, c, a, seconds=60, until=lambda up: up.phase == "pacing")
    assert phase == "pacing" and "GB per hour" in msg
    assert _counts(db).get("done") == 2 and sum(batches) == 2, batches
    # An hour later (the window empties) the rest goes in.
    db.set_kv("big_video_recent", [])
    still, *_ = _run(db, c, a)
    assert not still and _counts(db).get("done") == 3


def test_big_video_pace_learns(db):
    pace = uploader.BigVideoPace(db)
    assert pace.rate_gb() == pace.START_GB and pace.allowance() == int(pace.START_GB * 1e9)
    pace.record(int(15e9))
    assert pace.allowance() == int(5e9) and not pace.window_empty()
    assert pace.slow_down() == pace.START_GB / 2
    for _ in range(5):
        pace.slow_down()
    assert pace.rate_gb() == pace.MIN_GB  # never below the minimum
    db.set_kv("big_video_calm_since", time.time() - 4 * 3600)  # hours without trouble
    pace.record(1)
    assert pace.rate_gb() == pace.MIN_GB + pace.STEP_GB


def test_time_left_counts_speed_pace_and_daily_limit(db):
    now = 1_000_000.0
    quota = {"remaining": 9_000, "limit": 10_000, "resets_at": "1970-01-12T22:00:00+00:00"}
    prog = {"remaining_files": 100, "remaining_bytes": int(100e9), "big_remaining_bytes": 0, "done": False}
    up = {"phase": "uploading", "speed_bps": 10e6, "avg_bps": 10e6}
    t = uploader.time_left(db, prog, quota, up, now=now)
    assert t["by"] == "speed" and t["seconds"] == 10_000  # 100 GB at 10 MB/s
    # 80 GB of it is large videos, added at 2 GB per hour: that is slower than the connection.
    db.set_kv("big_video_gb_per_hour", 2.0)
    t = uploader.time_left(db, {**prog, "big_remaining_bytes": int(80e9)}, quota, up, now=now)
    assert t["by"] == "pace" and t["seconds"] == 40 * 3600 and t["rate_gb_per_hour"] == 2.0
    # While Google pauses, the speed is 0: the remembered average is used and the pause is flagged.
    t = uploader.time_left(db, prog, quota, {"phase": "waiting_google", "speed_bps": 0, "avg_bps": 10e6}, now=now)
    assert t["by"] == "speed" and t["seconds"] == 10_000 and t["google_pause"]
    # 300,000 small photos need about 30 days of Google's daily request limit.
    many = {"remaining_files": 300_000, "remaining_bytes": int(300e9), "big_remaining_bytes": 0, "done": False}
    t = uploader.time_left(db, many, quota, up, now=now)
    assert t["by"] == "quota" and 29 * 86400 < t["seconds"] < 33 * 86400
    assert uploader.time_left(db, {**prog, "done": True}, quota, up, now=now) is None


def test_time_left_uses_what_google_really_let_in(db):
    pace = uploader.BigVideoPace(db)
    # No history yet: assume the realistic daily amount, not the (higher) hourly pace.
    assert pace.realistic_gb_per_hour() == pytest.approx(pace.ESTIMATE_GB_PER_DAY / 24)
    pace.slow_down()  # first limit: from now on, count what goes in
    db.set_kv("big_video_first_limit", time.time() - 10 * 3600)
    pace.record(int(30e9))
    assert pace.realistic_gb_per_hour() == pytest.approx(3.0, rel=0.01)  # 30 GB in 10 h, gaps included


def test_concurrent_write_limit_explains_itself(db, fake, tmp_path, monkeypatch):
    from photomover.photos_api import ApiError

    monkeypatch.setattr(uploader.Uploader, "_create_sleep", lambda self, s: None)
    a, c, _ = _setup(db, fake, tmp_path, per=1)
    up = uploader.Uploader(db, c, a, keep_awake=False)
    up._create_rate_wait = 300.0
    up._create_error(ApiError("rate", "Quota exceeded for quota 'concurrent write request' of service "
                              "'photoslibrary.googleapis.com'.", 429, None, "RESOURCE_EXHAUSTED"))
    assert up.phase == "waiting_google"
    assert "still busy with earlier uploads" in up.message and "next try at" in up.message
    info = up.limit_info()  # the screen's live "checked N times, next check in M min" line
    assert info and info["tries"] == 1 and info["next_try"] > info["last_try"]


def test_restart_during_a_google_limit_does_not_halve_the_pace_again(db, fake, tmp_path, monkeypatch):
    from photomover.photos_api import ApiError

    monkeypatch.setattr(uploader.Uploader, "_create_sleep", lambda self, s: None)
    a, c, _ = _setup(db, fake, tmp_path, per=1)
    db.set_kv("big_video_gb_per_hour", 8.0)
    db.set_kv("google_limit_since", time.time() - 3 * 3600)  # an episode already running before the restart
    up = uploader.Uploader(db, c, a, keep_awake=False)
    up._create_error(ApiError("rate", "Quota exceeded for quota 'concurrent write request'.",
                              429, None, "RESOURCE_EXHAUSTED"))
    assert uploader.BigVideoPace(db).rate_gb() == 8.0


def test_items_already_with_google_do_not_need_the_drive(db, fake, tmp_path, monkeypatch):
    a, c, _ = _setup(db, fake, tmp_path, per=2)
    up = uploader.Uploader(db, c, a, keep_awake=False)
    monkeypatch.setattr(up, "_connected_sources", lambda: [])  # the drive is unplugged
    assert up._only_disconnected_left()  # files still to upload: they need the drive
    with db.write() as w:
        w.execute("UPDATE files SET status='uploaded_bytes'")  # bytes with Google, only the add is left
    assert not up._only_disconnected_left()


def test_pause_and_stop_are_quiet_while_google_limits_new_items(db, fake, tmp_path, monkeypatch):
    """Tester finding: while Google refused new items, a paused app kept retrying every 600 s, and
    Stop sent one more try on its way out."""
    import types

    a, c, _ = _setup(db, fake, tmp_path, per=1)
    up = uploader.Uploader(db, c, a, keep_awake=False)
    calls = []
    monkeypatch.setattr(up, "_flush_creates", lambda **kw: calls.append(kw))
    up._create_q.append(types.SimpleNamespace(size=1000, album_id=None, token_at=time.time(), key="x"))
    up._pause.set()
    up._maybe_flush_creates()
    assert calls == [{"albums": None}]  # pausing normally sends what's waiting (tokens age)
    calls.clear()
    up._limit_tries = 1  # Google is refusing new items
    up._maybe_flush_creates()
    assert calls == []  # paused means quiet
    up._pause.clear()
    up._stop.set()
    up._stop_why = "stopped"
    assert up._loop() == "stopped" and calls == []  # Stop doesn't try again either


def test_video_google_keeps_calling_processing_counts_as_there_after_a_while(db, fake, tmp_path):
    """Real Mac: two short videos stayed 'processing' in batchGet for hours although they played,
    so the screen stayed on 'Almost there' for good."""
    from photomover.photos_api import GetResult

    a, c, _ = _setup(db, fake, tmp_path, per=2)
    assert not _run(db, c, a)[0]
    rows = db.query("SELECT id, media_item_id FROM files WHERE status='done' ORDER BY id")
    assert len(rows) == 2
    with db.write() as w:  # one created 3 h ago, one just now
        w.execute("UPDATE files SET uploaded_at=? WHERE id=?", ("2000-01-01T00:00:00+00:00", rows[0]["id"]))
    batch = [("file", r["id"], r["media_item_id"]) for r in rows]
    results = [GetResult(r["media_item_id"], True, False, "PROCESSING") for r in rows]
    counts = {"checked": 0, "verified": 0, "processing": 0, "missing": 0, "failed_processing": 0, "unknown": 0}
    verify._apply(db, batch, results, counts)
    assert counts["verified"] == 1 and counts["processing"] == 1
    st = {r["id"]: r["status"] for r in db.query("SELECT id, status FROM files")}
    assert st[rows[0]["id"]] == "verified" and st[rows[1]["id"]] == "done"


def test_try_now_lets_one_large_video_skip_the_pace(db, fake, tmp_path):
    """Tester: the last 7.6 GB piece waited an hour for the pace with no way to try sooner."""
    import types

    a, c, _ = _setup(db, fake, tmp_path, per=1)
    up = uploader.Uploader(db, c, a, keep_awake=False)
    db.set_kv("big_video_gb_per_hour", 2.0)
    up.pace.record(int(6.33e9))  # the hour's allowance is used up
    big = types.SimpleNamespace(size=int(7.6e9), album_id=None, token_at=time.time(), key="p3")
    up._create_q.append(big)
    assert up._big_gated()
    info = up.pacing_info()
    assert info["gated"] and info["next_at"] > time.time()
    sent = []
    up._create_batch = lambda album, batch: sent.append([u.key for u in batch]) or True
    assert up.try_big_now()
    assert not up._big_gated()
    up._create_worker()
    assert sent == [["p3"]] and not up._try_big_now  # once only
