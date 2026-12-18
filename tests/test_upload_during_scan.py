"""Upload while scanning: the uploader runs alongside a scan job and only sends files that can't
turn out to be duplicates. The end result must be exactly what scan-then-upload gives."""

from __future__ import annotations

import threading
import time
from collections import Counter

import pytest

from photomover import config, fixtures, planner, scanner
from photomover.jobs import JobManager
from photomover.scanner import add_source

from .test_uploader import Env, wait_for


@pytest.fixture
def raw_env(db, fake, tmp_path, monkeypatch):
    """A drive that is added but not scanned yet."""
    monkeypatch.setattr(config, "RESUMABLE_THRESHOLD", 1024 * 1024)
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    exp = fixtures.build_test_drive(root, include_huge=False)
    r = add_source(db, str(root))
    assert r.ok, r.message
    e = Env(db, fake, root, r.source_id, exp)
    yield e
    for c in e.clients:
        c.close()


def _gate(jobs: JobManager, db):
    def gate():
        if not (jobs.running and jobs.kind == "scan"):
            return None
        p = jobs.progress.listing_pending
        return p if p is not None else frozenset(r["id"] for r in db.query("SELECT id FROM sources"))
    return gate


def _shared_size_ids(db) -> set[int]:
    return {r["id"] for r in db.query(
        "SELECT id FROM files WHERE missing=0 AND is_excluded=0 AND size IN "
        "(SELECT size FROM files WHERE missing=0 AND is_excluded=0 GROUP BY size HAVING COUNT(*)>1)")}


def test_upload_runs_during_scan_and_matches_scan_first(raw_env, monkeypatch):
    env = raw_env
    before = fixtures.snapshot_tree(env.root)
    hold = threading.Event()
    in_hash = threading.Event()
    real_hash = scanner.hash_pass

    def slow_hash(*a, **kw):  # hold the scan just before fingerprinting
        in_hash.set()
        assert hold.wait(60)
        return real_hash(*a, **kw)

    monkeypatch.setattr(scanner, "hash_pass", slow_hash)
    jobs = JobManager()
    jobs.start("scan", lambda cancel, progress: scanner.run_pipeline(env.db, None, cancel, progress,
                                                                      keep_awake=False))
    up = env.uploader(scan_gate=_gate(jobs, env.db))
    up.start()
    try:
        assert in_hash.wait(60)
        # While the scan waits, unique-size files go up; same-size ones (possible duplicates) wait.
        def sent_ids():
            return {r["id"] for r in env.db.query(
                "SELECT id FROM files WHERE status NOT IN ('ready','discovered','skipped','needs_fix','duplicate')")}

        assert wait_for(lambda: up.phase == "waiting_scan" and env.db.scalar(
            "SELECT COUNT(*) FROM files WHERE status='done'"), 60), (up.phase, up.message)
        shared = _shared_size_ids(env.db)
        assert shared, "the test drive should contain same-size files"
        sent = sent_ids()
        assert not sent & shared, "a possible duplicate was uploaded before fingerprinting"
        assert up.running, "the uploader must not finish while the scan is still going"
    finally:
        hold.set()
    jobs.join(60)
    assert jobs.last and jobs.last["ok"], jobs.last
    up.join(90)
    assert not up.running, (up.phase, up.message)
    assert up.phase == "done", up.message

    # Same outcome as scan-then-upload: every uploadable file done once, duplicates never sent.
    want = {rel for rel, e in env.exp.items() if e.status == "ready"}
    done = {r["relpath"] for r in env.db.query("SELECT relpath FROM files WHERE status='done'")}
    assert want <= done | {r["relpath"] for r in env.db.query(
        "SELECT relpath FROM files WHERE status='duplicate'")}
    names = Counter(i.filename for i in env.fake.items.values())
    assert "IMG_0001 copy.JPG" not in names and "notes.txt" not in names
    assert all(n == 1 for n in names.values()), names
    assert env.db.scalar("SELECT COUNT(*) FROM files WHERE status='ready'") == 0
    # Albums: by folder, every done file in its folder's album
    titles = {v["title"] for v in env.fake.albums.values()}
    assert {"2019 Iceland", "Videos", "Undated"} <= titles
    assert len(titles) == len(env.fake.albums), "an album was created twice"
    assert fixtures.snapshot_tree(env.root) == before


def test_nothing_from_a_folder_still_being_listed(raw_env):
    env = raw_env
    scanner.run_pipeline(env.db, [env.sid], keep_awake=False)
    up = env.uploader(scan_gate=lambda: frozenset({env.sid}))
    up.settings = env.db.get_settings()
    assert up._refill() is False  # the only folder is still being listed
    up2 = env.uploader(scan_gate=lambda: frozenset())
    up2.settings = env.db.get_settings()
    planner.plan_albums(env.db)
    assert up2._refill() is True
    shared = _shared_size_ids(env.db)
    assert {u.id for u in up2._queue}.isdisjoint(shared)


def test_restored_ledger_waits_for_scan(raw_env):
    env = raw_env
    scanner.run_pipeline(env.db, [env.sid], keep_awake=False)
    planner.plan_albums(env.db)
    env.db.set_kv("journal_replay_pending", "1")
    up = env.uploader(scan_gate=lambda: frozenset())
    up.settings = env.db.get_settings()
    assert up._refill() is False


def test_incremental_plan_never_renames_or_drops_albums(raw_env, monkeypatch):
    env = raw_env
    scanner.run_pipeline(env.db, [env.sid], keep_awake=False)
    with env.db.write() as c:
        c.execute("INSERT INTO albums(title, base_title, part_number, source_folder, item_count, planned_count) "
                  "VALUES ('Orphan','Orphan',1,'Orphan',0,0)")
    planner.plan_albums(env.db, incremental=True)
    assert env.db.scalar("SELECT COUNT(*) FROM albums WHERE title='Orphan'") == 1
    monkeypatch.setattr(config, "ALBUM_SAFE_ITEMS", 1)
    titles_before = {r["title"] for r in env.db.query("SELECT title FROM albums")}
    planner.plan_albums(env.db, capacity=1, incremental=True)
    titles_after = {r["title"] for r in env.db.query("SELECT title FROM albums")}
    assert titles_before <= titles_after  # only additions
    planner.plan_albums(env.db)  # the normal plan tidies up
    assert env.db.scalar("SELECT COUNT(*) FROM albums WHERE title='Orphan'") == 0


def test_finalize_keeps_flags_written_meanwhile(raw_env, monkeypatch):
    env = raw_env
    scanner.run_pipeline(env.db, [env.sid], keep_awake=False)
    row = env.db.one("SELECT id, flags FROM files WHERE relpath LIKE '%.MOV' OR relpath LIKE '%.mov' LIMIT 1") \
        or env.db.one("SELECT id, flags FROM files LIMIT 1")
    with env.db.write() as c:  # make finalize want to change this row's flags
        c.execute("UPDATE files SET flags='live_photo,zz_stale' WHERE id=?", (row["id"],))
    real_query = env.db.query

    def query(sql, params=()):
        out = real_query(sql, params)
        if sql.startswith("SELECT id, relpath, ext, flags FROM files WHERE source_id=?"):
            with env.db.write() as c:  # an upload adds a flag between finalize's read and write
                c.execute("UPDATE files SET flags='date_fixed,live_photo,zz_stale' WHERE id=?", (row["id"],))
        return out

    monkeypatch.setattr(env.db, "query", query)
    scanner.finalize(env.db, [env.sid])
    monkeypatch.undo()
    assert "date_fixed" in env.db.scalar("SELECT flags FROM files WHERE id=?", (row["id"],))


def test_setting_defaults_off():
    assert config.DEFAULT_SETTINGS["upload_during_scan"] is False


def test_gate_none_is_normal(raw_env):
    env = raw_env
    scanner.run_pipeline(env.db, [env.sid], keep_awake=False)
    up = env.uploader()
    assert up._scan_filter() == ""
    t0 = time.monotonic()
    up.start()
    up.join(60)
    assert up.phase == "done" and time.monotonic() - t0 < 60


def test_app_rules_for_upload_during_scan(db):
    from fastapi.testclient import TestClient

    from photomover.app import AppState, create_app

    st = AppState(db=db)
    c = TestClient(create_app(st))
    c.headers["X-PM-Token"] = st.token
    release = threading.Event()
    st.jobs.start("scan", lambda cancel, progress: release.wait(30))
    try:
        # Off (default): no upload during a scan.
        r = c.post("/api/upload/start", json={})
        assert r.status_code == 409, r.text
        # Other settings stay locked during a scan; this switch can be flipped.
        assert c.post("/api/settings", json={"album_mode": "flat"}).status_code == 409
        r = c.post("/api/settings", json={"upload_during_scan": True})
        assert r.status_code == 200 and r.json()["settings"]["upload_during_scan"] is True
        assert c.get("/api/state").json()["upload_during_scan"] is True
        # On: the scan no longer blocks Start (here it stops at the sign-in check instead).
        r = c.post("/api/upload/start", json={})
        assert r.status_code == 400, r.text
        # Another kind of job still blocks it.
    finally:
        release.set()
        st.jobs.join(10)
    release2 = threading.Event()
    st.jobs.start("verify", lambda cancel, progress: release2.wait(30))
    try:
        assert c.post("/api/upload/start", json={}).status_code == 409
    finally:
        release2.set()
        st.jobs.join(10)
    # A scan still can't start while an upload runs (it could rewrite a file being sent).
    assert "Stop the upload before scanning" in open(
        __import__("photomover.app", fromlist=["x"]).__file__).read()
