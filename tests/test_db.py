from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from photomover import config
from photomover import db as dbm
from photomover.db import Database, IllegalTransition, check_transition, open_or_recover


def _add_file(db: Database, relpath: str = "a.jpg", status: str = "discovered") -> int:
    with db.write() as c:
        if not c.execute("SELECT 1 FROM sources WHERE id=1").fetchone():
            c.execute("INSERT INTO sources(id, volume_uuid, volume_name_at_add, root_relpath, added_at) "
                      "VALUES (1,'U','Vol','',?)", (dbm.now_iso(),))
        cur = c.execute(
            "INSERT INTO files(source_id, relpath, dir_relpath, size, mtime, media_kind, ext, status, first_seen_at) "
            "VALUES (1,?,'',10,1.0,'photo','.jpg',?,?)", (relpath, status, dbm.now_iso()))
        return int(cur.lastrowid)


def test_pragmas(db):
    assert db.scalar("PRAGMA journal_mode").lower() == "wal"
    assert db.scalar("PRAGMA synchronous") == 2  # FULL
    assert db.scalar("PRAGMA foreign_keys") == 1
    assert db.scalar("PRAGMA user_version") == dbm.SCHEMA_VERSION


def test_reopen_is_idempotent(pm_home):
    d1 = Database(pm_home / "x.sqlite3")
    d1.close()
    d2 = Database(pm_home / "x.sqlite3")
    assert d2.quick_check() == "ok"
    d2.close()


def test_unique_source_relpath(db):
    _add_file(db, "a.jpg")
    with pytest.raises(sqlite3.IntegrityError):
        _add_file(db, "a.jpg")


def test_write_rolls_back_on_error(db):
    with pytest.raises(RuntimeError), db.write() as c:
        c.execute("INSERT INTO settings(key, value) VALUES ('x', '1')")
        raise RuntimeError("boom")
    assert db.scalar("SELECT COUNT(*) FROM settings") == 0


# ----- state machine --------------------------------------------------------------

LEGAL = [
    ("discovered", "ready"), ("discovered", "skipped"), ("discovered", "needs_fix"),
    ("ready", "duplicate"), ("ready", "queued"), ("queued", "uploading"), ("uploading", "uploaded_bytes"),
    ("uploaded_bytes", "done"), ("done", "verified"), ("uploading", "failed"), ("failed", "queued"),
    ("uploading", "queued"), ("uploaded_bytes", "queued"), ("duplicate", "ready"), ("needs_fix", "queued"),
]
ILLEGAL = [
    ("discovered", "done"), ("ready", "done"), ("ready", "uploading"), ("done", "ready"),
    ("done", "discovered"), ("verified", "queued"), ("verified", "ready"), ("uploaded_bytes", "ready"),
    ("skipped", "queued"), ("duplicate", "queued"), ("uploading", "done"), ("uploaded_bytes", "discovered"),
]


@pytest.mark.parametrize("old,new", LEGAL)
def test_legal_transitions(old, new):
    check_transition(old, new)


@pytest.mark.parametrize("old,new", ILLEGAL)
def test_illegal_transitions(old, new):
    with pytest.raises(IllegalTransition):
        check_transition(old, new)


def test_every_status_has_transitions():
    assert set(dbm.TRANSITIONS) == set(dbm.ALL_STATUSES)
    for targets in dbm.TRANSITIONS.values():
        assert targets <= set(dbm.ALL_STATUSES)


def test_upload_states_cannot_return_to_preflight():
    """Once Google may have the bytes, nothing can silently send it back to 'ready'."""
    for s in ("uploaded_bytes", "done", "verified"):
        assert not (dbm.TRANSITIONS[s] & {"ready", "discovered", "skipped", "duplicate"})


def test_set_status_validates_and_persists(db):
    fid = _add_file(db)
    db.set_status(fid, "ready")
    db.set_status(fid, "queued")
    db.set_status(fid, "uploading", attempts=1)
    with pytest.raises(IllegalTransition):
        db.set_status(fid, "done")
    db.set_status(fid, "uploaded_bytes", upload_token="tok", upload_token_at=dbm.now_iso())
    db.set_status(fid, "done", media_item_id="m1")
    r = db.one("SELECT * FROM files WHERE id=?", (fid,))
    assert (r["status"], r["media_item_id"], r["attempts"]) == ("done", "m1", 1)


def test_set_status_rejects_bad_column(db):
    fid = _add_file(db)
    with pytest.raises(ValueError):
        db.set_status(fid, "ready", **{"x=1; --": 1})


def test_set_status_unknown_file(db):
    with pytest.raises(KeyError):
        db.set_status(999, "ready")


def test_resume_after_crash_mid_transaction(pm_home):
    """A transaction that never committed (simulated crash) leaves the previous state intact."""
    p = pm_home / "crash.sqlite3"
    d = Database(p)
    fid = _add_file(d)
    d.set_status(fid, "ready")
    c = sqlite3.connect(p, isolation_level=None)
    c.execute("BEGIN IMMEDIATE")
    c.execute("UPDATE files SET status='queued' WHERE id=?", (fid,))
    c.close()  # closing without COMMIT == crash before commit
    d.close()
    d2 = Database(p)
    assert d2.scalar("SELECT status FROM files WHERE id=?", (fid,)) == "ready"
    d2.close()


# ----- settings & events ---------------------------------------------------------

def test_settings_defaults_and_set(db):
    assert db.get_settings()["hash_all_files"] is False
    db.set_setting("hash_all_files", True)
    assert db.get_settings()["hash_all_files"] is True
    with pytest.raises(KeyError):
        db.set_setting("nope", 1)


def test_corrupt_setting_ignored(db):
    with db.write() as c:
        c.execute("INSERT INTO settings(key, value) VALUES ('min_dimension', '{not json')")
    assert db.get_settings()["min_dimension"] == config.MIN_DIMENSION


def test_events(db):
    db.event("x", "hello", level="warning", data={"a": 1})
    ev = db.recent_events()
    assert ev[0]["kind"] == "x" and ev[0]["level"] == "warning"


# ----- concurrency ---------------------------------------------------------------

def test_concurrent_writers(db):
    _add_file(db)
    errors = []

    def worker(n):
        try:
            for i in range(50):
                db.event("t", f"{n}-{i}")
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    assert db.scalar("SELECT COUNT(*) FROM events WHERE kind='t'") == 300


# ----- backups & recovery ---------------------------------------------------------

def test_backup_and_prune(db, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_KEEP", 3)
    _add_file(db)
    paths = []
    for i in range(5):
        p = db.backup(f"t{i}")
        assert p and p.exists()
        paths.append(p)
        time.sleep(0.01)
    dbm.prune_backups(config.backups_dir(), 3)
    left = dbm.list_backups()
    assert len(left) == 3
    c = sqlite3.connect(left[-1])
    assert c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    c.close()


def test_recover_from_corruption(pm_home):
    p = pm_home / "ledger.sqlite3"
    d = Database(p)
    _add_file(d, "keep.jpg")
    assert d.backup("good")
    d.close()
    for suf in ("-wal", "-shm"):
        Path(str(p) + suf).unlink(missing_ok=True)
    p.write_bytes(b"this is not a database" * 100)
    d2, msg = open_or_recover(p)
    assert msg and "Restored" in msg
    assert d2.scalar("SELECT relpath FROM files") == "keep.jpg"
    assert list(pm_home.glob("ledger.sqlite3.corrupt-*"))
    d2.close()


def test_recover_without_backup_starts_fresh(pm_home):
    p = pm_home / "ledger.sqlite3"
    p.write_bytes(b"\x00garbage" * 1000)
    d, msg = open_or_recover(p)
    assert msg and "no good backup" in msg
    assert d.scalar("SELECT COUNT(*) FROM files") == 0
    d.close()


def test_open_healthy_no_message(pm_home):
    d, msg = open_or_recover(pm_home / "ledger.sqlite3")
    assert msg is None
    d.close()


def test_backup_timer_runs(db):
    t = dbm.BackupTimer(db, interval=0.05)
    t.start()
    time.sleep(0.3)
    t.stop()
    assert dbm.list_backups()


def test_locked_ledger_is_not_treated_as_corrupt(pm_home, monkeypatch):
    """'database is locked' / I/O errors must never move the ledger aside."""
    p = pm_home / "ledger.sqlite3"
    d = Database(p)
    _add_file(d, "keep.jpg")
    d.close()

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(dbm.Database, "__init__", locked)
    with pytest.raises(dbm.LedgerUnavailable):
        open_or_recover(p)
    monkeypatch.undo()
    assert not list(pm_home.glob("*.corrupt-*"))
    d2, msg = open_or_recover(p)
    assert msg is None and d2.scalar("SELECT relpath FROM files") == "keep.jpg"
    d2.close()


def test_hourly_backup_skips_when_unchanged(db):
    _add_file(db)
    assert db.backup("first", only_if_changed=True)
    assert db.backup("second", only_if_changed=True) is None
    db.event("x", "change")
    assert db.backup("third", only_if_changed=True)
