"""Scanning pipeline (strictly read-only on the source drive).

Phases, each resumable from the ledger:
  1. fast scan   - walk folders, record path/size/mtime/type (no file reads)
  2. analyze     - per file: readability probe, dimensions, duration, capture date, rules
  3. hash        - only files that could be duplicates (same size), head/tail then full
  4. finalize    - duplicates, Live Photo pairs, sidecars, health warnings
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config, mac, media, preflight
from . import db as dbm
from .db import Database, now_iso

log = logging.getLogger("photomover.scanner")

try:  # BLAKE3 if available, else SHA-256
    import blake3 as _blake3

    HASH_ALGO = "blake3"

    def _new_hasher() -> Any:
        return _blake3.blake3()
except Exception:  # pragma: no cover - depends on install
    HASH_ALGO = "sha256"

    def _new_hasher() -> Any:
        return hashlib.sha256()


class Cancelled(Exception):
    pass


class DriveDisconnected(Exception):
    pass


class SourceUnavailable(Exception):
    pass


# --------------------------------------------------------------------------- progress


@dataclass
class Progress:
    phase: str = "idle"
    message: str = ""
    done: int = 0
    total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    current: str = ""
    started_at: float = 0.0
    errors: list[str] = field(default_factory=list)
    # Upload while scanning: sources of this scan whose listing hasn't finished yet (None = not a
    # scan). The uploader leaves their files alone until the listing is complete.
    listing_pending: frozenset[int] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def set(self, **kw: Any) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def add(self, done: int = 0, bytes_done: int = 0) -> None:
        with self._lock:
            self.done += done
            self.bytes_done += bytes_done

    def error(self, msg: str) -> None:
        with self._lock:
            self.errors.append(msg)
            del self.errors[:-50]

    def listing_done(self, source_id: int) -> None:
        with self._lock:
            if self.listing_pending is not None:
                self.listing_pending = self.listing_pending - {source_id}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "phase": self.phase, "message": self.message, "done": self.done,
                "total": self.total, "bytes_done": self.bytes_done, "bytes_total": self.bytes_total,
                "current": self.current, "started_at": self.started_at, "errors": list(self.errors),
            }


def _check(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


# --------------------------------------------------------------------------- sources


@dataclass
class AddResult:
    ok: bool
    message: str
    source_id: int | None = None


def add_source(db: Database, folder: str, allow_inside_home: bool = False) -> AddResult:
    """Register a folder (or whole drive) by Volume UUID + path relative to the volume."""
    raw = folder.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        raw = raw[1:-1]  # pasted with quotes
    raw = raw.replace("\\ ", " ")  # pasted from Terminal with escaped spaces
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        return AddResult(False, f"Please give a full path (starting with /), got: {folder}")
    try:
        p = Path(os.path.realpath(p))
    except OSError as e:
        return AddResult(False, f"Could not resolve {folder}: {e}")
    if p.is_dir():
        p = mac.canonical_path(p)
    if not p.exists():
        return AddResult(False, f"Folder not found: {p}. Is the drive connected?")
    if not p.is_dir():
        return AddResult(False, f"Not a folder: {p}")
    home = config.home_dir()
    if not allow_inside_home and (p == home or home in p.parents or p in home.parents):
        return AddResult(False, "That folder contains (or is inside) Photo Mover's own data folder.")
    ok, msg = mac.check_readable(p)
    if not ok:
        return AddResult(False, msg)
    vol = mac.volume_for_path(p)
    mount = Path(vol.mount_point)
    try:
        rel = p.relative_to(mount).as_posix()
    except ValueError:
        mount = mac.find_mount_point(p)
        rel = p.relative_to(mount).as_posix()
    rel = "" if rel == "." else rel
    existing = db.one(
        "SELECT id FROM sources WHERE volume_uuid=? AND root_relpath=?", (vol.uuid, rel)
    )
    if existing:
        with db.write() as c:
            c.execute("UPDATE sources SET enabled=1, last_mount_point=? WHERE id=?",
                      (str(mount), existing["id"]))
        return AddResult(True, f"Already added: {p}", existing["id"])
    # Overlap check: nested sources would double count files.
    for s in db.query("SELECT * FROM sources WHERE volume_uuid=? AND enabled=1", (vol.uuid,)):
        other = s["root_relpath"]
        if (_is_under(rel, other) or _is_under(other, rel)
                or _is_under(rel.casefold(), other.casefold()) or _is_under(other.casefold(), rel.casefold())):
            return AddResult(
                False,
                f"This overlaps a folder already added ({s['volume_name_at_add']}/{other or ''}). "
                "Remove that one first, or use folder exclusions instead.",
            )
    with db.write() as c:
        cur = c.execute(
            "INSERT INTO sources(volume_uuid, volume_name_at_add, root_relpath, added_at, enabled, "
            "fs_type, last_mount_point) VALUES (?,?,?,?,1,?,?)",
            (vol.uuid, vol.name, rel, now_iso(), vol.fs_type, str(mount)),
        )
        sid = int(cur.lastrowid or 0)
    note = ""
    if vol.uuid_kind == "fallback":
        note = " This drive has no volume ID, so it is recognised by its name and size instead."
    if vol.internal:
        note += " Note: this folder is on the Mac's internal disk."
    db.event("source_added", f"Added {p} on volume {vol.name} [{vol.fs_type}].{note}", source_id=sid,
             data={"uuid": vol.uuid, "uuid_kind": vol.uuid_kind})
    return AddResult(True, f"Added {p}.{note}", sid)


def _is_under(a: str, b: str) -> bool:
    """Is relpath a equal to or inside relpath b?"""
    if b == "":
        return True
    return a == b or a.startswith(b + "/")


def remove_source(db: Database, source_id: int) -> None:
    """Forget a source locally (never touches the drive or Google)."""
    with db.write() as c:
        c.execute("UPDATE sources SET enabled=0 WHERE id=?", (source_id,))
    db.event("source_disabled", f"Source {source_id} removed from the list", source_id=source_id)


def source_root(db: Database, source: Any) -> Path | None:
    """Current absolute path of a source, or None if its drive is not connected."""
    vi = mac.locate_volume(source["volume_uuid"], source["last_mount_point"])
    if vi is None:
        return None
    if vi.mount_point != source["last_mount_point"]:
        with db.write() as c:
            c.execute("UPDATE sources SET last_mount_point=? WHERE id=?", (vi.mount_point, source["id"]))
        db.event("drive_remounted", f"Drive found at {vi.mount_point}", source_id=source["id"])
    root = Path(vi.mount_point) / source["root_relpath"] if source["root_relpath"] else Path(vi.mount_point)
    return root if root.is_dir() else None


def source_status(db: Database) -> list[dict[str, Any]]:
    out = []
    for s in db.query("SELECT * FROM sources WHERE enabled=1 ORDER BY id"):
        root = source_root(db, s)
        readable, msg = (mac.check_readable(root) if root else (False, "Drive not connected"))
        out.append({
            **dict(s),
            "connected": root is not None,
            "path": str(root) if root else None,
            "readable": readable,
            "message": msg if not readable else "",
            "exclusions": [r["relpath"] for r in db.query(
                "SELECT relpath FROM exclusions WHERE source_id=? ORDER BY relpath", (s["id"],))],
        })
    return out


# --------------------------------------------------------------------------- exclusions


def set_exclusions(db: Database, source_id: int, relpaths: Iterable[str]) -> None:
    clean = sorted({r.strip().strip("/") for r in relpaths if r and r.strip().strip("/")})
    with db.write() as c:
        c.execute("DELETE FROM exclusions WHERE source_id=?", (source_id,))
        c.executemany("INSERT INTO exclusions(source_id, relpath) VALUES (?,?)",
                      [(source_id, r) for r in clean])
        # One pass over the source's files (one full-table UPDATE per folder took ~20 s for 200
        # folders on a big drive), changing only rows whose state differs.
        excl = set(clean)
        changes: list[tuple[int, int]] = []
        for row in c.execute("SELECT id, relpath, is_excluded FROM files WHERE source_id=?", (source_id,)):
            parts = row[1].split("/")
            want = int(any("/".join(parts[:i]) in excl for i in range(1, len(parts) + 1)))
            if want != row[2]:
                changes.append((want, row[0]))
        c.executemany("UPDATE files SET is_excluded=? WHERE id=?", changes)
    db.event("exclusions_changed", f"{len(clean)} folder(s) excluded", source_id=source_id)


def _load_exclusions(db: Database, source_id: int) -> list[str]:
    return [r["relpath"] for r in db.query("SELECT relpath FROM exclusions WHERE source_id=?", (source_id,))]


def _excluded(relpath: str, excl: list[str]) -> bool:
    return any(relpath == e or relpath.startswith(e + "/") for e in excl)


# --------------------------------------------------------------------------- phase 1: fast scan


def _skip_name(name: str) -> bool:
    return name.startswith(".") or name in config.SKIP_NAMES


def _safe_text(s: str) -> tuple[str, bool]:
    """SQLite needs valid UTF-8. Returns (text, was_valid)."""
    try:
        s.encode("utf-8")
        return s, True
    except UnicodeEncodeError:
        return s.encode("utf-8", "surrogateescape").decode("utf-8", "replace"), False


def fast_scan(
    db: Database,
    source_id: int,
    root: Path,
    cancel: threading.Event | None = None,
    progress: Progress | None = None,
) -> dict[str, int]:
    """Walk the source, upserting directory listings into the ledger. No file contents read."""
    progress = progress or Progress()
    scan_id = int(time.time() * 1000)
    excl = _load_exclusions(db, source_id)
    src = db.one("SELECT fs_type FROM sources WHERE id=?", (source_id,))
    # FAT32 stores local time: after a daylight-saving change every mtime shifts by exactly 1 h.
    fat = bool(src and (src["fs_type"] or "").lower() in ("msdos", "fat32", "fat16", "vfat"))
    failed_dirs: list[str] = []
    unlisted: list[str] = []  # folders whose contents are unknown (shown until a scan reads them)
    hidden_media: list[str] = []  # photo/video names starting with "." (hidden in Finder): not uploaded
    stats = {"files": 0, "new": 0, "changed": 0, "unchanged": 0, "dir_errors": 0, "missing": 0,
             "bytes": 0, "bad_names": 0, "changed_after_upload": 0}
    with db.write() as c:
        c.execute("UPDATE sources SET last_scan_started_at=? WHERE id=?", (now_iso(), source_id))
    progress.set(phase="scan", message=f"Listing files in {root}", done=0, total=0,
                 bytes_done=0, bytes_total=0, started_at=time.time())

    ok, msg = mac.check_readable(root)
    if not ok:
        raise SourceUnavailable(msg)

    pending_ins: list[tuple[Any, ...]] = []
    pending_upd: list[tuple[Any, ...]] = []
    pending_reset: list[tuple[Any, ...]] = []
    pending_flag: list[tuple[Any, ...]] = []
    last_flush = time.time()
    ts = now_iso()

    def flush() -> None:
        nonlocal last_flush
        if not (pending_ins or pending_upd or pending_reset or pending_flag):
            return
        with db.write() as c:
            c.executemany(
                "INSERT OR IGNORE INTO files(source_id, relpath, dir_relpath, size, mtime, media_kind, ext, "
                "status, reason, flags, is_excluded, seen_scan, analyzed_at, first_seen_at, last_error) "
                "VALUES (?,?,?,?,?,?,?,?,?,'',?,?,?,?,?)",
                pending_ins,
            )
            c.executemany("UPDATE files SET seen_scan=?, missing=0, is_excluded=? WHERE id=?", pending_upd)
            c.executemany(
                "UPDATE files SET size=?, mtime=?, seen_scan=?, missing=0, is_excluded=?, status=?, reason=?, "
                "flags='', hash=NULL, hash_algo=NULL, partial_hash=NULL, width=NULL, height=NULL, "
                "duration=NULL, capture_date=NULL, date_source=NULL, date_precision=NULL, "
                "duplicate_of=NULL, analyzed_at=?, last_error=NULL, session_url=NULL, upload_token=NULL, "
                "upload_token_at=NULL, upload_path=NULL, bytes_sent=0, create_attempted_at=NULL WHERE id=?",
                pending_reset,
            )
            c.executemany(
                "UPDATE files SET seen_scan=?, missing=0, is_excluded=?, "
                "flags=CASE WHEN instr(flags,'changed_since_upload')>0 THEN flags "
                "WHEN flags='' THEN 'changed_since_upload' ELSE flags || ',changed_since_upload' END "
                "WHERE id=?",
                pending_flag,
            )
        pending_ins.clear()
        pending_upd.clear()
        pending_reset.clear()
        pending_flag.clear()
        last_flush = time.time()

    stack: list[tuple[str, str]] = [(str(root), "")]
    while stack:
        _check(cancel)
        abs_dir, rel_dir = stack.pop()
        progress.set(current=rel_dir or "/")
        entries: list[os.DirEntry[str]] = []
        try:
            with os.scandir(abs_dir) as it:
                for e in it:
                    entries.append(e)
        except OSError as e:
            if not root.exists():
                flush()
                raise DriveDisconnected(f"Drive disappeared while listing {rel_dir or '/'}") from e
            if rel_dir == "":
                raise SourceUnavailable(
                    mac.PERMISSION_HELP if mac.is_tcc_denial(e) else f"Cannot list {abs_dir}: {e}"
                ) from e
            stats["dir_errors"] += 1
            failed_dirs.append(rel_dir)
            msg = f"Could not open folder {rel_dir}: {e.strerror or e}"
            progress.error(msg)
            db.event("scan_dir_error", msg, level="warning", source_id=source_id)
            continue

        existing = {
            r["relpath"]: r
            for r in db.query(
                "SELECT id, relpath, size, mtime, status, reason, create_attempted_at, "
                "EXISTS(SELECT 1 FROM parts p WHERE p.file_id=files.id) AS has_parts "
                "FROM files WHERE source_id=? AND dir_relpath=?",
                (source_id, rel_dir),
            )
        }
        subdirs: list[tuple[str, str]] = []
        dir_name = rel_dir.rsplit("/", 1)[-1] if rel_dir else root.name
        in_library = dir_name.lower().endswith(config.LIBRARY_SUFFIXES)
        if in_library:
            db.event("photo_library", f"{rel_dir or '/'} is a photo library: only its original photos are "
                     "uploaded (not its previews and edited copies). File names inside it are codes, "
                     "not the original names.", source_id=source_id)
        for e in entries:
            name = e.name
            if _skip_name(name):
                if name.startswith(".") and not name.startswith("._") and name not in config.SKIP_NAMES and \
                        preflight.media_kind(preflight.ext_of(name)) != preflight.OTHER:
                    hidden_media.append(f"{rel_dir}/{name}" if rel_dir else name)
                continue
            if in_library and name not in config.LIBRARY_ORIGINALS:
                continue
            if name.lower().endswith(config.SKIP_DIR_SUFFIXES):
                continue
            name_txt, valid = _safe_text(name)
            rel = f"{rel_dir}/{name_txt}" if rel_dir else name_txt
            try:
                if e.is_symlink():
                    log.info("Skipping symlink %s", rel)
                    continue
                if e.is_dir(follow_symlinks=False):
                    if valid:
                        subdirs.append((e.path, rel))
                    else:
                        stats["bad_names"] += 1
                        unlisted.append(rel)
                        progress.error(f"Skipped folder with an unreadable name: {rel}")
                    continue
                if not e.is_file(follow_symlinks=False):
                    continue  # sockets, devices, etc.
                st = e.stat(follow_symlinks=False)
                size, mtime = int(st.st_size), round(float(st.st_mtime), 3)
                unreadable_err = None
            except OSError as err:
                if not root.exists():
                    flush()
                    raise DriveDisconnected(f"Drive disappeared at {rel}") from err
                size, mtime = 0, 0.0
                unreadable_err = f"stat failed: {err.strerror or err}"
            if not valid:
                stats["bad_names"] += 1
                unreadable_err = "file name is not valid UTF-8 (cannot be opened reliably)"

            ext = preflight.ext_of(name_txt)
            kind = preflight.media_kind(ext)
            is_ex = 1 if (excl and _excluded(rel, excl)) else 0
            stats["files"] += 1
            stats["bytes"] += size
            row = existing.get(rel)
            if unreadable_err:
                status, reason, analyzed = "skipped", "unreadable", ts
            else:
                basic = preflight.classify_basic(ext, size)
                status = basic.status if basic else "discovered"
                reason = basic.reason if basic else None
                # Non-media and empty files need no analysis. Media is always analyzed
                # (even if too big) so the report can show its date/duration.
                analyzed = ts if (kind == preflight.OTHER or size == 0) else None
            if row is None:
                stats["new"] += 1
                pending_ins.append((source_id, rel, rel_dir, size, mtime, kind, ext, status, reason,
                                    is_ex, scan_id, analyzed, ts, unreadable_err))
            elif (row["size"] == size and _same_mtime(float(row["mtime"]), mtime, fat) and not unreadable_err
                  and not (row["status"] == "skipped" and row["reason"] == "unreadable")):
                stats["unchanged"] += 1
                pending_upd.append((scan_id, is_ex, row["id"]))
            elif row["status"] in dbm.UPLOAD_STATES and not (
                    # Changed while its bytes were still on the way: nothing is at Google yet,
                    # so it simply starts again with the new content.
                    row["status"] == "uploading" and not row["create_attempted_at"] and not row["has_parts"]):
                stats["changed_after_upload"] += 1
                pending_flag.append((scan_id, is_ex, row["id"]))
            else:
                stats["changed"] += 1
                pending_reset.append((size, mtime, scan_id, is_ex, status, reason, analyzed, row["id"]))
            progress.add(done=1, bytes_done=size)
            if len(pending_ins) + len(pending_upd) + len(pending_reset) >= config.SCAN_COMMIT_EVERY:
                flush()
        if time.time() - last_flush > 2:
            flush()
        # Depth-first, alphabetical within a folder (keeps disk access local).
        for item in sorted(subdirs, key=lambda x: x[1], reverse=True):
            stack.append(item)
    flush()

    # Completed walk: anything not seen is missing (local mark only, never deletes remotely).
    # Files inside folders that could not be listed this time are NOT marked missing.
    keep_sql, keep_params = "", []
    for d in failed_dirs:
        keep_sql += " AND NOT (dir_relpath=? OR substr(dir_relpath, 1, ?)=?)"
        keep_params += [d, len(d) + 1, d + "/"]
    with db.write() as c:
        cur = c.execute(
            "UPDATE files SET missing=1 WHERE source_id=? AND seen_scan<>? AND missing=0" + keep_sql,
            (source_id, scan_id, *keep_params),
        )
        stats["missing"] = cur.rowcount
        c.execute("UPDATE sources SET last_scan_completed_at=? WHERE id=?", (now_iso(), source_id))
    # Folders that couldn't be read have no rows, so without this they'd vanish from every count
    # and the final check could go green with a folder never looked at.
    db.set_kv(f"unlisted_folders:{source_id}", (failed_dirs + unlisted)[:500] or None)
    if hidden_media:
        db.event("hidden_files", f"{len(hidden_media):,} hidden photo/video file(s) (name starts with a dot, "
                 f"e.g. {hidden_media[0]}) were not uploaded. Rename them without the dot and scan again "
                 "if they are real photos.", level="warning", source_id=source_id)
    if stats["changed_after_upload"]:
        db.event("changed_after_upload",
                 f"{stats['changed_after_upload']} already-uploaded file(s) changed on the drive; "
                 "they were NOT re-uploaded (see report)", level="warning", source_id=source_id)
    db.event("scan_done", (
        f"Listed {stats['files']:,} files ({stats['new']:,} new, {stats['changed']:,} changed, "
        f"{stats['missing']:,} missing)"), source_id=source_id, data=stats)
    return stats


# --------------------------------------------------------------------------- phase 2: analyze


def _same_mtime(old: float, new: float, fat: bool) -> bool:
    d = abs(old - new)
    return d < 0.002 or (fat and abs(d - 3600) < 2.5)


MAX_CONSECUTIVE_READ_ERRORS = 10


class ReadErrorGuard:
    """Many read errors in a row usually mean the drive dropped off the bus (often before
    /Volumes/X disappears). Stop instead of marking hundreds of good files unreadable."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.streak = 0

    def ok(self) -> None:
        self.streak = 0

    def failed(self, relpath: str, e: OSError) -> None:
        if not self.root.exists():
            raise DriveDisconnected(f"Drive disappeared while reading {relpath}") from e
        self.streak += 1
        if self.streak >= MAX_CONSECUTIVE_READ_ERRORS:
            raise DriveDisconnected(
                f"{self.streak} read errors in a row (last: {relpath}: {e.strerror or e}). The drive may "
                "have disconnected or be failing. Check the cable, reconnect it and scan again."
            ) from e


def _vanished(e: OSError, root: Path) -> bool:
    """The file was deleted or moved since the listing (the drive itself is still there).
    Not a read error: the next scan simply won't find it."""
    return isinstance(e, (FileNotFoundError, NotADirectoryError)) and root.exists()


def _mark_vanished(db: Database, fid: int, relpath: str) -> None:
    log.info("File vanished during the scan (deleted or moved): %s", relpath)
    with db.write() as c:
        c.execute("UPDATE files SET missing=1 WHERE id=?", (fid,))


def _root_name(db: Database, source_id: int) -> str:
    """Folder-name dates may use the selected folder's own name, but never a whole drive's name."""
    s = db.one("SELECT root_relpath FROM sources WHERE id=?", (source_id,))
    rel = (s["root_relpath"] if s else "") or ""
    return rel.rsplit("/", 1)[-1] if rel else ""


def analyze(
    db: Database,
    source_id: int,
    root: Path,
    cancel: threading.Event | None = None,
    progress: Progress | None = None,
    use_exiftool: bool = True,
) -> dict[str, int]:
    progress = progress or Progress()
    settings = db.get_settings()
    use_mtime = bool(settings.get("use_mtime_fallback"))
    root_name = _root_name(db, source_id)
    guard = ReadErrorGuard(root)
    where = ("source_id=? AND analyzed_at IS NULL AND missing=0 AND is_excluded=0 AND "
             "media_kind<>'other' AND status IN ('discovered','ready','skipped','needs_fix','duplicate')")
    total = int(db.scalar(f"SELECT COUNT(*) FROM files WHERE {where}", (source_id,)) or 0)
    stats = {"analyzed": 0, "unreadable": 0, "metadata_errors": 0}
    progress.set(phase="analyze", message="Reading photo/video details", done=0, total=total,
                 bytes_done=0, bytes_total=0, started_at=time.time())
    if total == 0:
        return stats
    tcc_denials = 0
    last_id = 0
    with media.MetadataReader(use_exiftool=use_exiftool) as reader:
        while True:
            _check(cancel)
            rows = db.query(
                f"SELECT id, relpath, dir_relpath, ext, size, mtime, media_kind FROM files "
                f"WHERE {where} AND id>? ORDER BY id LIMIT ?",
                (source_id, last_id, config.EXIFTOOL_BATCH),
            )
            if not rows:
                break
            last_id = rows[-1]["id"]
            readable: list[Any] = []
            unreadable: dict[int, str] = {}
            for r in rows:
                path = str(root / r["relpath"])
                try:
                    media.probe_read(path)
                    readable.append(r)
                    guard.ok()
                except OSError as e:
                    if _vanished(e, root):
                        _mark_vanished(db, r["id"], r["relpath"])
                        continue
                    if mac.is_tcc_denial(e):
                        tcc_denials += 1
                        if tcc_denials >= 5 and stats["analyzed"] == 0:
                            raise SourceUnavailable(mac.PERMISSION_HELP) from e
                    guard.failed(r["relpath"], e)
                    unreadable[r["id"]] = f"{type(e).__name__}: {e.strerror or e}"
            metas = reader.read_many(
                [(str(root / r["relpath"]), r["ext"], r["media_kind"]) for r in readable]
            ) if readable else []
            updates: list[tuple[Any, ...]] = []
            ts = now_iso()
            for r, m in zip(readable, metas, strict=True):
                name = r["relpath"].rsplit("/", 1)[-1]
                emb = (m.capture_date, m.date_precision or "second") if m.capture_date else None
                cdate, dsrc, dprec = preflight.resolve_date(
                    emb, name, r["dir_relpath"], root_name, r["mtime"], use_mtime
                )
                dec = preflight.classify_full({
                    "ext": r["ext"], "size": r["size"], "media_kind": r["media_kind"],
                    "width": m.width, "height": m.height, "date_source": dsrc,
                    "metadata_error": m.error,
                }, settings)
                if m.error and not m.has_dims:
                    stats["metadata_errors"] += 1
                updates.append((m.width, m.height, m.duration, cdate, dsrc, dprec, dec.status, dec.reason,
                                dec.flags_str(), ts, (f"metadata ({m.tool}): {m.error}" if m.error else None),
                                r["id"]))
            for fid, err in unreadable.items():
                stats["unreadable"] += 1
                updates.append((None, None, None, None, None, None, "skipped", "unreadable", "", ts, err, fid))
                progress.error(f"Unreadable: {next(r['relpath'] for r in rows if r['id'] == fid)} ({err})")
            with db.write() as c:
                c.executemany(
                    "UPDATE files SET width=?, height=?, duration=?, capture_date=?, date_source=?, "
                    "date_precision=?, status=?, reason=?, flags=?, analyzed_at=?, last_error=? "
                    "WHERE id=? AND status IN ('discovered','ready','skipped','needs_fix','duplicate')",
                    updates,
                )
            stats["analyzed"] += len(rows)
            progress.add(done=len(rows))
            progress.set(current=rows[-1]["relpath"])
    db.event("analyze_done", f"Analyzed {stats['analyzed']:,} files ({stats['unreadable']} unreadable)",
             source_id=source_id, data=stats)
    return stats


# --------------------------------------------------------------------------- phase 3: hashing


def hash_file(path: str, cancel: threading.Event | None = None,
              on_bytes: Callable[[int], None] | None = None) -> str:
    h = _new_hasher()
    with media.open_source(path) as f:
        while True:
            _check(cancel)
            chunk = f.read(config.HASH_CHUNK)
            if not chunk:
                break
            h.update(chunk)
            if on_bytes:
                on_bytes(len(chunk))
    return str(h.hexdigest())


def partial_hash(path: str, size: int) -> str:
    """Hash of size + first and last PARTIAL_HASH_BYTES. Cheap duplicate pre-filter."""
    h = _new_hasher()
    h.update(str(size).encode())
    n = config.PARTIAL_HASH_BYTES
    with media.open_source(path) as f:
        h.update(f.read(n))
        if size > 2 * n:
            f.seek(size - n)
            h.update(f.read(n))
        elif size > n:
            h.update(f.read())
    return str(h.hexdigest())


_HASH_CANDIDATE_STATES = ("ready", "duplicate", "uploading", "uploaded_bytes", "done", "verified")


def hash_pass(
    db: Database,
    roots: dict[int, Path],
    cancel: threading.Event | None = None,
    progress: Progress | None = None,
) -> dict[str, int]:
    """Hash only what's needed to find exact duplicates (across all connected sources)."""
    progress = progress or Progress()
    settings = db.get_settings()
    stats = {"partial": 0, "full": 0, "errors": 0}
    if not roots:
        return stats
    src_list = ",".join(str(int(s)) for s in roots)
    states = ",".join(f"'{s}'" for s in _HASH_CANDIDATE_STATES)
    base = f"missing=0 AND is_excluded=0 AND status IN ({states}) AND source_id IN ({src_list})"
    # Grouping looks at the WHOLE ledger (incl. drives not plugged in right now), so a file on
    # this drive is fingerprinted when it might duplicate one already recorded from another drive.
    base_all = f"missing=0 AND is_excluded=0 AND status IN ({states})"
    guards = {sid: ReadErrorGuard(r) for sid, r in roots.items()}

    def read_error(fid: int, relpath: str, e: OSError, root: Path, sid: int) -> None:
        if _vanished(e, root):
            _mark_vanished(db, fid, relpath)
            return
        guards[sid].failed(relpath, e)
        stats["errors"] += 1
        msg = f"{type(e).__name__}: {e.strerror or e}"
        progress.error(f"Unreadable while hashing: {relpath} ({msg})")
        with db.write() as c:
            c.execute("UPDATE files SET status='skipped', reason='unreadable', last_error=? "
                      "WHERE id=? AND status IN ('ready','duplicate')", (msg, fid))

    if settings.get("hash_all_files"):
        todo = db.query(f"SELECT id, source_id, relpath, size FROM files WHERE {base} AND hash IS NULL "
                        "ORDER BY source_id, relpath")
        full_ids = [(r["id"], r["source_id"], r["relpath"], r["size"]) for r in todo]
    else:
        # Step A: partial hashes for every file whose size is shared with another file.
        todo = db.query(
            f"SELECT id, source_id, relpath, size FROM files WHERE {base} AND hash IS NULL AND "
            f"partial_hash IS NULL AND size IN (SELECT size FROM files WHERE {base_all} GROUP BY size "
            "HAVING COUNT(*)>1) ORDER BY source_id, relpath"
        )
        progress.set(phase="hash", message="Checking possible duplicates (quick pass)", done=0,
                     total=len(todo), bytes_done=0, bytes_total=0, started_at=time.time())
        batch: list[tuple[str, int]] = []
        for r in todo:
            _check(cancel)
            root = roots[r["source_id"]]
            try:
                ph = partial_hash(str(root / r["relpath"]), r["size"])
                batch.append((ph, r["id"]))
                stats["partial"] += 1
                guards[r["source_id"]].ok()
            except OSError as e:
                if batch:  # keep finished work even if we have to stop
                    with db.write() as c:
                        c.executemany("UPDATE files SET partial_hash=? WHERE id=?", batch)
                    batch.clear()
                read_error(r["id"], r["relpath"], e, root, r["source_id"])
            progress.add(done=1)
            progress.set(current=r["relpath"])
            if len(batch) >= 500:
                with db.write() as c:
                    c.executemany("UPDATE files SET partial_hash=? WHERE id=?", batch)
                batch.clear()
        if batch:
            with db.write() as c:
                c.executemany("UPDATE files SET partial_hash=? WHERE id=?", batch)
        # Step B: full hash where size+partial still collide.
        todo = db.query(
            f"SELECT id, source_id, relpath, size FROM files WHERE {base} AND hash IS NULL AND "
            f"partial_hash IN (SELECT partial_hash FROM files WHERE {base_all} AND partial_hash IS NOT NULL "
            "GROUP BY partial_hash HAVING COUNT(*)>1) ORDER BY source_id, relpath"
        )
        full_ids = [(r["id"], r["source_id"], r["relpath"], r["size"]) for r in todo]

    total_bytes = sum(x[3] for x in full_ids)
    progress.set(phase="hash", message="Fingerprinting possible duplicates", done=0, total=len(full_ids),
                 bytes_done=0, bytes_total=total_bytes, started_at=time.time())
    for fid, sid, relpath, _size in full_ids:
        _check(cancel)
        root = roots[sid]
        progress.set(current=relpath)
        try:
            hx = hash_file(str(root / relpath), cancel, on_bytes=lambda n: progress.add(bytes_done=n))
            with db.write() as c:
                c.execute("UPDATE files SET hash=?, hash_algo=? WHERE id=?", (hx, HASH_ALGO, fid))
            stats["full"] += 1
            guards[sid].ok()
        except OSError as e:
            read_error(fid, relpath, e, root, sid)
        progress.add(done=1)
    return stats


# --------------------------------------------------------------------------- phase 4: finalize


def finalize(db: Database, source_ids: Iterable[int], progress: Progress | None = None) -> dict[str, Any]:
    progress = progress or Progress()
    progress.set(phase="finalize", message="Finding duplicates and Live Photos", done=0, total=0)
    ids = [int(s) for s in source_ids]
    result: dict[str, Any] = {"duplicates": 0, "live_photo_files": 0, "with_sidecar": 0}
    if not ids:
        return result
    src_list = ",".join(str(s) for s in ids)

    # Live Photo pairs and sidecar flags (per source).
    for sid in ids:
        rows = db.query(
            "SELECT id, relpath, ext, flags FROM files WHERE source_id=? AND missing=0 AND is_excluded=0",
            (sid,),
        )
        live, sidecar = preflight.find_live_pairs_and_sidecars(rows)
        result["live_photo_files"] += len(live)
        result["with_sidecar"] += len(sidecar)
        updates = []
        for r in rows:
            flags = {f for f in (r["flags"] or "").split(",") if f} - {"live_photo", "has_sidecar"}
            if r["id"] in live:
                flags.add("live_photo")
            if r["id"] in sidecar:
                flags.add("has_sidecar")
            new = ",".join(sorted(flags))
            if new != (r["flags"] or ""):
                updates.append((new, r["id"], r["flags"] or ""))
        if updates:
            # Compare-and-set: an upload running alongside the scan may have added a flag since
            # the read above; that row keeps its flags (Live Photo marks are advisory).
            with db.write() as c:
                c.executemany("UPDATE files SET flags=? WHERE id=? AND COALESCE(flags,'')=?", updates)

    # Duplicates across all connected sources (and anything already uploaded anywhere).
    with db.write() as c:
        c.execute(f"UPDATE files SET status='ready', reason=NULL, duplicate_of=NULL "
                  f"WHERE status='duplicate' AND source_id IN ({src_list})")
        rows = c.execute(
            "SELECT id, relpath, status, date_source, hash FROM files WHERE hash IS NOT NULL AND missing=0 "
            "AND is_excluded=0 AND status IN ('ready','uploading','uploaded_bytes','done','verified') "
            "AND hash IN (SELECT hash FROM files WHERE hash IS NOT NULL AND missing=0 AND is_excluded=0 "
            "AND status IN ('ready','uploading','uploaded_bytes','done','verified') "
            "GROUP BY hash HAVING COUNT(*)>1)"
        ).fetchall()
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            groups.setdefault(r["hash"], []).append(dict(r))
        plan = preflight.plan_duplicates(groups.values())
        c.executemany(
            "UPDATE files SET status='duplicate', reason='duplicate', duplicate_of=? WHERE id=? AND status='ready'",
            [(keeper, dup) for dup, keeper in plan.items()],
        )
        result["duplicates"] = len(plan)

    # Drive health.
    for sid in ids:
        bad = int(db.scalar(
            "SELECT COUNT(*) FROM files WHERE source_id=? AND reason='unreadable' AND missing=0", (sid,)) or 0)
        if bad >= config.UNREADABLE_WARNING_THRESHOLD:
            db.event(
                "drive_health",
                f"{bad} files could not be read. The drive may be failing: consider copying it to "
                "another drive before uploading.", level="warning", source_id=sid,
            )
            result.setdefault("health_warnings", []).append(sid)
    return result


def reclassify(db: Database) -> dict[str, int]:
    """Re-apply the pre-flight rules from data already in the ledger (no drive access).

    Used after a settings change (minimum size, date-modified fallback) so nothing has to be
    re-read from the drive. Embedded (EXIF/QuickTime) dates are kept; inferred dates are
    re-derived from names/mtime.
    """
    settings = db.get_settings()
    use_mtime = bool(settings.get("use_mtime_fallback"))
    keep_flags = {"live_photo", "has_sidecar", "changed_since_upload"}
    changed = 0
    root_names: dict[int, str] = {}
    last_id = 0
    while True:
        rows = db.query(
            "SELECT id, source_id, relpath, dir_relpath, ext, size, mtime, media_kind, width, height, "
            "capture_date, date_source, date_precision, status, reason, flags, last_error FROM files "
            "WHERE id>? AND analyzed_at IS NOT NULL AND media_kind<>'other' "
            "AND status IN ('ready','skipped','needs_fix','duplicate') "
            "AND COALESCE(reason,'')<>'unreadable' ORDER BY id LIMIT 5000",
            (last_id,),
        )
        if not rows:
            break
        last_id = rows[-1]["id"]
        updates = []
        for r in rows:
            sid = r["source_id"]
            if sid not in root_names:
                root_names[sid] = _root_name(db, sid)
            if r["date_source"] == "exif":
                cdate, dsrc, dprec = r["capture_date"], "exif", r["date_precision"]
            else:
                cdate, dsrc, dprec = preflight.resolve_date(
                    None, r["relpath"].rsplit("/", 1)[-1], r["dir_relpath"], root_names[sid],
                    r["mtime"], use_mtime)
            dec = preflight.classify_full({
                "ext": r["ext"], "size": r["size"], "media_kind": r["media_kind"],
                "width": r["width"], "height": r["height"], "date_source": dsrc,
                "metadata_error": (r["last_error"] or "").startswith("metadata"),
            }, settings)
            old_flags = {f for f in (r["flags"] or "").split(",") if f}
            flags = ",".join(sorted(dec.flags | (old_flags & keep_flags)))
            status, reason = dec.status, dec.reason
            if r["status"] == "duplicate" and status == "ready":
                status, reason = "duplicate", "duplicate"  # finalize() re-decides duplicates
            if (status, reason, flags, cdate, dsrc) != (r["status"], r["reason"], r["flags"] or "",
                                                        r["capture_date"], r["date_source"]):
                updates.append((status, reason, flags, cdate, dsrc, dprec, r["id"]))
        if updates:
            changed += len(updates)
            with db.write() as c:
                c.executemany(
                    "UPDATE files SET status=?, reason=?, flags=?, capture_date=?, date_source=?, "
                    "date_precision=? WHERE id=? AND status IN ('ready','skipped','needs_fix','duplicate')",
                    updates,
                )
    ids = [r["id"] for r in db.query("SELECT id FROM sources WHERE enabled=1")]
    finalize(db, ids)
    db.event("reclassified", f"Settings applied: {changed:,} file decision(s) changed")
    return {"changed": changed}


# --------------------------------------------------------------------------- orchestration


def run_pipeline(
    db: Database,
    source_ids: list[int] | None = None,
    cancel: threading.Event | None = None,
    progress: Progress | None = None,
    use_exiftool: bool = True,
    keep_awake: bool = True,
) -> dict[str, Any]:
    """Full scan + analysis + hashing + pre-flight for the given (or all enabled) sources."""
    progress = progress or Progress()
    if source_ids is None:
        source_ids = [r["id"] for r in db.query("SELECT id FROM sources WHERE enabled=1 ORDER BY id")]
    summary: dict[str, Any] = {"sources": {}, "not_connected": [], "errors": []}
    awake = mac.KeepAwake()
    if keep_awake:
        awake.start()
    roots: dict[int, Path] = {}
    progress.set(listing_pending=frozenset(int(i) for i in source_ids))
    try:
        for sid in source_ids:
            s = db.one("SELECT * FROM sources WHERE id=?", (sid,))
            if s is None:
                continue
            root = source_root(db, s)
            label = f"{s['volume_name_at_add']}/{s['root_relpath']}".rstrip("/")
            if root is None:
                summary["not_connected"].append(label)
                db.event("drive_not_connected", f"Drive for {label} is not connected", level="warning",
                         source_id=sid)
                continue
            try:
                st = fast_scan(db, sid, root, cancel, progress)
                progress.listing_done(sid)
                an = analyze(db, sid, root, cancel, progress, use_exiftool=use_exiftool)
                summary["sources"][sid] = {"path": str(root), "scan": st, "analyze": an}
                roots[sid] = root
            except SourceUnavailable as e:
                summary["errors"].append(f"{label}: {e}")
                db.event("source_unavailable", f"{label}: {e}", level="error", source_id=sid)
        if roots:
            summary["hash"] = hash_pass(db, roots, cancel, progress)
            summary["finalize"] = finalize(db, list(roots), progress)
            if db.get_kv("journal_replay_pending"):
                from . import journal

                summary["journal"] = journal.replay(db)
                if not summary["not_connected"] and not summary["errors"]:
                    db.set_kv("journal_replay_pending", None)  # every drive has been rescanned
        db.backup("scan", only_if_changed=True)  # a scan's work is worth keeping before the first hour
    finally:
        awake.stop()
        progress.set(phase="idle", current="")
    return summary

