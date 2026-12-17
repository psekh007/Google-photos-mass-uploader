"""Append-only upload journal: a second, independent record of every item Google created.

Why: if the ledger is ever damaged and restored from an hourly backup, files uploaded after
that backup would otherwise look "not uploaded" and be sent again (duplicates in Google
Photos). Each successful batchCreate result is appended here and fsynced, and the journal
is replayed into the ledger after a restore and after scans.

Contents: ids, paths, sizes, hashes and Google media item ids. No tokens, no file contents.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from . import config
from .db import Database, now_iso

log = logging.getLogger("photomover.journal")
_lock = threading.Lock()


def journal_file() -> Path:
    return config.journal_dir() / "uploads.jsonl"


def _full_fsync(fd: int) -> None:
    """fsync, and on macOS F_FULLFSYNC: a plain fsync there can stay in the drive's cache."""
    try:
        import fcntl
        full = getattr(fcntl, "F_FULLFSYNC", None)
        if full is not None:
            fcntl.fcntl(fd, full)
            return
    except (OSError, ImportError):
        pass  # some file systems don't support it: fall back to fsync
    os.fsync(fd)


def append(entries: Iterable[dict[str, Any]], path: Path | None = None) -> None:
    lines = "".join(json.dumps({"ts": now_iso(), **e}, separators=(",", ":")) + "\n" for e in entries)
    if not lines:
        return
    p = path or journal_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, lines.encode("utf-8"))
            _full_fsync(fd)
        finally:
            os.close(fd)


def read(path: Path | None = None, start: int = 0, end: list[int] | None = None) -> Iterator[dict[str, Any]]:
    """Entries from byte `start` on. `end` (a one-item list) receives the offset after the last
    complete line, so a later call can carry on from there."""
    p = path or journal_file()
    if not p.exists():
        return
    with open(p, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        if start > size:  # a different (shorter) journal: read it all
            start = 0
        fh.seek(start)
        pos = start
        for raw in fh:
            if not raw.endswith(b"\n"):
                break  # a torn last line after power loss: read it next time, once complete
            pos += len(raw)
            if end is not None:
                end[:] = [pos]
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("media_item_id"):
                yield e


OFFSET_KEY = "journal_applied_offset"


def catch_up(db: Database, path: Path | None = None) -> dict[str, int]:
    """Apply journal entries the ledger hasn't seen yet. Run at every upload start: if the
    ledger lost its last commits (power cut) without being damaged, the journal still knows
    what Google created, and those files must not be uploaded again. The offset lives in the
    ledger itself, so an older ledger automatically re-reads the newer part of the journal."""
    return replay(db, path=path, incremental=True)


def replay(db: Database, path: Path | None = None, incremental: bool = False) -> dict[str, int]:
    """Mark files/parts that the journal says Google created, but the ledger doesn't know.
    Matches on (drive UUID, path, size) so it also works after a full rescan."""
    fixed_files = fixed_parts = 0
    src = {(r["volume_uuid"], r["root_relpath"]): r["id"] for r in db.query("SELECT * FROM sources")}
    start = int(db.get_kv(OFFSET_KEY) or 0) if incremental else 0
    end = [start]
    with db.write() as c:
        for e in read(path, start, end):
            sid = src.get((e.get("volume_uuid"), e.get("root_relpath")))
            if sid is None:
                continue
            row = c.execute("SELECT id, status, size FROM files WHERE source_id=? AND relpath=?",
                            (sid, e.get("relpath"))).fetchone()
            if row is None or int(row["size"]) != int(e.get("size") or -1):
                continue
            if e.get("part_index") is not None:
                p = c.execute("SELECT id, status FROM parts WHERE file_id=? AND kind=? AND part_index=?",
                              (row["id"], e.get("part_kind"), e["part_index"])).fetchone()
                if p is not None and p["status"] not in ("done", "verified"):
                    c.execute("UPDATE parts SET status='done', media_item_id=?, uploaded_at=?, upload_token=NULL "
                              "WHERE id=?", (e["media_item_id"], e.get("ts"), p["id"]))
                    fixed_parts += 1
                continue
            if row["status"] not in ("done", "verified"):
                c.execute("UPDATE files SET status='done', reason=NULL, media_item_id=?, uploaded_at=?, "
                          "upload_token=NULL, session_url=NULL WHERE id=?",
                          (e["media_item_id"], e.get("ts"), row["id"]))
                fixed_files += 1
    if end[0] != start or not incremental:
        db.set_kv(OFFSET_KEY, end[0])
    if fixed_files or fixed_parts:
        db.event("journal_replayed", f"Recovered {fixed_files} uploaded file(s) and {fixed_parts} piece(s) from "
                 "the upload journal, so they won't be uploaded again.", level="warning")
    return {"files": fixed_files, "parts": fixed_parts}
