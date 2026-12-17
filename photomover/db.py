"""SQLite ledger: schema, migrations, crash-safe access, backups.

Resume logic comes only from this ledger. WAL + synchronous=FULL means a committed
status change survives a crash or power loss.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from . import config

log = logging.getLogger("photomover.db")

SCHEMA_VERSION = 1

# --------------------------------------------------------------------------- statuses

DISCOVERED = "discovered"
READY = "ready"
SKIPPED = "skipped"
NEEDS_FIX = "needs_fix"
DUPLICATE = "duplicate"
QUEUED = "queued"
UPLOADING = "uploading"
UPLOADED_BYTES = "uploaded_bytes"
DONE = "done"
FAILED = "failed"
VERIFIED = "verified"

ALL_STATUSES = (
    DISCOVERED, READY, SKIPPED, NEEDS_FIX, DUPLICATE, QUEUED, UPLOADING,
    UPLOADED_BYTES, DONE, FAILED, VERIFIED,
)
# States the pre-flight classifier is allowed to (re)decide.
PREFLIGHT_STATES = frozenset({DISCOVERED, READY, SKIPPED, NEEDS_FIX, DUPLICATE})
# States meaning "Google already has (or may have) the bytes": never reset automatically.
UPLOAD_STATES = frozenset({UPLOADING, UPLOADED_BYTES, DONE, VERIFIED})

_PRE = PREFLIGHT_STATES
TRANSITIONS: dict[str, frozenset[str]] = {
    DISCOVERED: _PRE,
    READY: _PRE | {QUEUED},
    SKIPPED: _PRE,
    NEEDS_FIX: _PRE | {QUEUED},
    DUPLICATE: _PRE,
    QUEUED: frozenset({QUEUED, UPLOADING, READY, FAILED}),
    UPLOADING: frozenset({UPLOADING, UPLOADED_BYTES, QUEUED, FAILED}),
    UPLOADED_BYTES: frozenset({UPLOADED_BYTES, DONE, QUEUED, FAILED}),
    DONE: frozenset({DONE, VERIFIED, QUEUED}),  # QUEUED only via explicit "retry" after failed verify
    FAILED: frozenset({FAILED, QUEUED, READY}),
    VERIFIED: frozenset({VERIFIED}),
}


class IllegalTransition(ValueError):
    pass


def check_transition(old: str, new: str) -> None:
    if new not in TRANSITIONS.get(old, frozenset()):
        raise IllegalTransition(f"illegal status change {old!r} -> {new!r}")


# --------------------------------------------------------------------------- reasons / flags

REASONS = {
    "too_big_video": "Video larger than 10 GB (can be split - Milestone 4)",
    "too_big_photo": "Photo larger than 200 MB or 200 megapixels",
    "too_small": "Smaller than 256 x 256 pixels",
    "unsupported_type": "File type Google Photos does not accept",
    "may_fail_type": "TIFF/BMP: Google lists it but uploads often fail",
    "not_media": "Not a photo or video",
    "zero_bytes": "Empty file (0 bytes)",
    "unreadable": "Could not read the file (I/O or permission error)",
    "sidecar": "Edit/metadata sidecar (.AAE/.XMP) - won't carry over",
    "live_photo_pair_partner": "Live Photo partner",
    "duplicate": "Exact duplicate of another file on the drive",
    "missing": "File no longer on the drive",
}
FLAGS = {
    "may_fail_type": "TIFF/BMP - may fail at Google",
    "date_from_filename": "Date taken from file name - will be fixed in a copy",
    "date_from_folder": "Date taken from folder name - will be fixed in a copy",
    "date_from_mtime": "Date taken from file modified time",
    "no_date": "No capture date found",
    "live_photo": "Live Photo pair - Google may not re-link them",
    "has_sidecar": "Has an .AAE/.XMP sidecar that won't carry over",
    "large_photo": "Photo over 50 MB (slow but allowed)",
    "changed_since_upload": "File changed on drive after it was uploaded",
    "metadata_error": "Could not read metadata (dimensions/date)",
}

# --------------------------------------------------------------------------- schema

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    volume_uuid TEXT NOT NULL,
    volume_name_at_add TEXT NOT NULL,
    root_relpath TEXT NOT NULL,
    added_at TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    fs_type TEXT,
    last_mount_point TEXT,
    last_scan_started_at TEXT,
    last_scan_completed_at TEXT,
    UNIQUE (volume_uuid, root_relpath)
);
CREATE TABLE IF NOT EXISTS exclusions (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    relpath TEXT NOT NULL,
    UNIQUE (source_id, relpath)
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    relpath TEXT NOT NULL,
    dir_relpath TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    hash TEXT,
    hash_algo TEXT,
    partial_hash TEXT,
    media_kind TEXT NOT NULL,
    ext TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    duration REAL,
    capture_date TEXT,
    date_source TEXT,
    date_precision TEXT,
    status TEXT NOT NULL DEFAULT 'discovered',
    reason TEXT,
    flags TEXT NOT NULL DEFAULT '',
    album_title TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    upload_token TEXT,
    upload_token_at TEXT,
    media_item_id TEXT,
    uploaded_at TEXT,
    verified_at TEXT,
    duplicate_of INTEGER,
    is_excluded INTEGER NOT NULL DEFAULT 0,
    missing INTEGER NOT NULL DEFAULT 0,
    seen_scan INTEGER NOT NULL DEFAULT 0,
    analyzed_at TEXT,
    first_seen_at TEXT NOT NULL,
    UNIQUE (source_id, relpath)
);
CREATE INDEX IF NOT EXISTS ix_files_status ON files(source_id, status);
CREATE INDEX IF NOT EXISTS ix_files_size ON files(size);
CREATE INDEX IF NOT EXISTS ix_files_hash ON files(hash);
CREATE INDEX IF NOT EXISTS ix_files_dir ON files(source_id, dir_relpath);
CREATE INDEX IF NOT EXISTS ix_files_analyzed ON files(analyzed_at);
CREATE TABLE IF NOT EXISTS albums (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    google_album_id TEXT,
    item_count INTEGER NOT NULL DEFAULT 0,
    part_number INTEGER,
    source_folder TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    mode TEXT NOT NULL,
    bytes_uploaded INTEGER NOT NULL DEFAULT 0,
    files_done INTEGER NOT NULL DEFAULT 0,
    stop_reason TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    source_id INTEGER,
    file_id INTEGER,
    data TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(id DESC);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- database


class Database:
    """Thread-safe wrapper. One connection per thread; one process-wide writer lock."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._all_conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            self.conn.executescript(SCHEMA)
        with self.write() as c:
            ver = c.execute("PRAGMA user_version").fetchone()[0]
            if ver < SCHEMA_VERSION:
                self._migrate(c, ver)
                c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # -- connections
    def _new_conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=60, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=60000")
        with self._conns_lock:
            self._all_conns.append(c)
        return c

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._new_conn()
            self._local.conn = c
        return c

    @contextlib.contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """Serialized write transaction. Commits on success, rolls back on error."""
        with self._write_lock:
            c = self.conn
            if c.in_transaction:  # nested use from the same thread: join outer txn
                yield c
                return
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            else:
                c.execute("COMMIT")

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(params)).fetchone()

    def scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        r = self.conn.execute(sql, tuple(params)).fetchone()
        return None if r is None else r[0]

    def close(self) -> None:
        with self._conns_lock:
            for c in self._all_conns:
                with contextlib.suppress(Exception):
                    c.close()
            self._all_conns.clear()
        self._local = threading.local()

    def _migrate(self, c: sqlite3.Connection, from_version: int) -> None:
        log.info("Migrating ledger schema from v%s to v%s", from_version, SCHEMA_VERSION)
        # v1 is the initial schema; future migrations go here.

    # -- integrity
    def quick_check(self) -> str:
        return str(self.scalar("PRAGMA quick_check"))

    # -- settings
    def get_settings(self) -> dict[str, Any]:
        s = dict(config.DEFAULT_SETTINGS)
        for r in self.query("SELECT key, value FROM settings"):
            try:
                s[r["key"]] = json.loads(r["value"])
            except ValueError:
                log.warning("Ignoring corrupt setting %s", r["key"])
        return s

    def set_setting(self, key: str, value: Any) -> None:
        if key not in config.DEFAULT_SETTINGS:
            raise KeyError(f"unknown setting {key!r}")
        with self.write() as c:
            c.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    # -- events
    def event(
        self,
        kind: str,
        message: str,
        level: str = "info",
        source_id: int | None = None,
        file_id: int | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        getattr(log, level if level in ("debug", "info", "warning", "error") else "info")(
            "event %s: %s", kind, message
        )
        try:
            with self.write() as c:
                c.execute(
                    "INSERT INTO events(ts, level, kind, message, source_id, file_id, data) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (now_iso(), level, kind, message, source_id, file_id,
                     json.dumps(data) if data else None),
                )
        except sqlite3.Error:
            log.exception("Could not record event %s", kind)

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(r) for r in self.query("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]

    # -- status changes (validated)
    def set_status(
        self, file_id: int, new: str, reason: str | None = None, **fields: Any
    ) -> None:
        with self.write() as c:
            row = c.execute("SELECT status FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None:
                raise KeyError(file_id)
            check_transition(row["status"], new)
            cols = ["status=?", "reason=?"]
            vals: list[Any] = [new, reason]
            for k, v in fields.items():
                if not k.isidentifier():
                    raise ValueError(k)
                cols.append(f"{k}=?")
                vals.append(v)
            vals.append(file_id)
            c.execute(f"UPDATE files SET {', '.join(cols)} WHERE id=?", vals)

    # -- backups
    def _fingerprint(self) -> tuple[Any, ...]:
        out: list[Any] = []
        for suf in ("", "-wal"):
            try:
                st = os.stat(str(self.path) + suf)
                out += [st.st_size, st.st_mtime_ns]
            except OSError:
                out += [None, None]
        return tuple(out)

    def backup(self, label: str = "auto", only_if_changed: bool = False) -> Path | None:
        """Consistent online snapshot using SQLite's backup API; keep the last N."""
        fp = self._fingerprint()
        if only_if_changed and fp == getattr(self, "_last_backup_fp", None):
            log.debug("Ledger unchanged since last backup; skipping")
            return None
        dest_dir = config.backups_dir()
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = dest_dir / f"ledger-{stamp}-{label}.sqlite3"
        tmp = dest.with_suffix(".tmp")
        try:
            src = sqlite3.connect(self.path, timeout=60)
            try:
                out = sqlite3.connect(tmp)
                try:
                    src.backup(out)
                finally:
                    out.close()
            finally:
                src.close()
            tmp.replace(dest)
            self._last_backup_fp = fp
        except (sqlite3.Error, OSError):
            log.exception("Ledger backup failed")
            with contextlib.suppress(OSError):
                tmp.unlink()
            return None
        prune_backups(dest_dir, config.BACKUP_KEEP)
        log.info("Ledger backed up to %s", dest)
        return dest


def list_backups(dest_dir: Path | None = None) -> list[Path]:
    d = dest_dir or config.backups_dir()
    if not d.exists():
        return []
    return sorted(d.glob("ledger-*.sqlite3"), key=lambda p: p.stat().st_mtime)


def prune_backups(dest_dir: Path, keep: int) -> None:
    files = list_backups(dest_dir)
    for p in files[: max(0, len(files) - keep)]:
        with contextlib.suppress(OSError):
            p.unlink()


_CORRUPTION_MARKERS = ("file is not a database", "malformed", "corrupt", "file is encrypted")


class LedgerUnavailable(RuntimeError):
    """The ledger exists but can't be opened right now (locked, I/O error, permissions)."""


def _is_corruption(e: BaseException) -> bool:
    msg = str(e).lower()
    return isinstance(e, sqlite3.DatabaseError) and any(m in msg for m in _CORRUPTION_MARKERS)


def open_or_recover(path: Path | None = None) -> tuple[Database, str | None]:
    """Open the ledger; if it is corrupt, set it aside and restore the newest good backup.

    Returns (db, message) where message describes any recovery that happened.
    """
    p = Path(path) if path else config.db_path()
    try:
        db = Database(p)
        res = db.quick_check()
        if res == "ok":
            return db, None
        db.close()
        problem = f"integrity check said: {res[:200]}"
    except sqlite3.DatabaseError as e:
        if not _is_corruption(e):
            # "database is locked", "disk I/O error", "unable to open": NOT corruption.
            # Never move the ledger aside for these; tell the user instead.
            raise LedgerUnavailable(
                f"The progress ledger ({p}) can't be opened right now: {e}. If Photo Mover is open in "
                "another window, use that one; otherwise check the Mac's disk and try again."
            ) from e
        problem = f"could not open: {e}"
    log.error("Ledger %s is damaged (%s); attempting restore from backup", p, problem)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        f = Path(str(p) + suffix)
        if f.exists():
            f.replace(Path(str(p) + suffix + f".corrupt-{stamp}"))
    for b in reversed(list_backups()):
        try:
            chk = sqlite3.connect(b)
            ok = chk.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            chk.close()
        except sqlite3.DatabaseError:
            ok = False
        if ok:
            shutil.copy2(b, p)
            db = Database(p)
            msg = f"The progress ledger was damaged ({problem}). Restored from backup {b.name}."
            db.event("ledger_restored", msg, level="warning")
            return db, msg
    db = Database(p)
    msg = f"The progress ledger was damaged ({problem}) and no good backup existed; started a new one."
    db.event("ledger_reset", msg, level="error")
    return db, msg


class BackupTimer:
    """Hourly background snapshots."""

    def __init__(self, db: Database, interval: float = config.BACKUP_INTERVAL_S) -> None:
        self.db = db
        self.interval = interval
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name="backup-timer", daemon=True)

    def start(self) -> None:
        self._t.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.db.backup("hourly", only_if_changed=True)
