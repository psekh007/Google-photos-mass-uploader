"""Verification: ask Google (by the ids we stored) whether every uploaded item exists and is
processed. Uses only mediaItems:batchGet on app-created items; never lists the library.

Result is green when every file that should be uploaded is verified; otherwise red, with the
list of what's missing and a "Retry these" action.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

from . import config, planner, reports
from .auth import AuthError
from .db import Database, now_iso
from .photos_api import ApiError
from .quota import QuotaExhausted

# Real Mac: Google kept reporting two short videos as "processing" for hours although they played
# in Google Photos. The item exists in the library either way, so after this long a video still
# listed as processing counts as safely there (with a note), and the screen no longer waits on it.
PROCESSING_GRACE_S = 2 * 3600


def _age_s(iso: str | None) -> float:
    import datetime as dt

    if not iso:
        return 0.0
    try:
        t = dt.datetime.fromisoformat(iso)
    except ValueError:
        return 0.0
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.UTC)
    return (dt.datetime.now(dt.UTC) - t).total_seconds()

log = logging.getLogger("photomover.verify")


class VerifyStopped(Exception):
    pass


def _targets(db: Database) -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []
    for r in db.query("SELECT id, media_item_id FROM files WHERE status='done' AND media_item_id IS NOT NULL "
                      "ORDER BY id"):
        out.append(("file", r["id"], r["media_item_id"]))
    for r in db.query("SELECT id, media_item_id FROM parts WHERE status='done' AND media_item_id IS NOT NULL "
                      "ORDER BY id"):
        out.append(("part", r["id"], r["media_item_id"]))
    return out


def verify(db: Database, client: Any, cancel: threading.Event | None = None,
           progress: Any = None) -> dict[str, Any]:
    targets = _targets(db)
    counts = {"checked": 0, "verified": 0, "processing": 0, "missing": 0, "failed_processing": 0, "unknown": 0}
    stopped = None
    total = len(targets)
    with db.write() as c:
        run_id = c.execute("INSERT INTO runs(started_at, mode) VALUES (?, 'verify')", (now_iso(),)).lastrowid
    for i in range(0, total, config.BATCH_GET_MAX_ITEMS):
        if cancel is not None and cancel.is_set():
            stopped = "stopped by user"
            break
        batch = targets[i:i + config.BATCH_GET_MAX_ITEMS]
        if progress is not None:
            progress.set(phase="verify", message=f"Checking with Google: {i:,} of {total:,}", done=i, total=total)
        try:
            results = client.batch_get([m for _, _, m in batch])
        except QuotaExhausted:
            stopped = "daily Google limit reached - run Verify again tomorrow (it continues where it stopped)"
            break
        except AuthError as e:
            stopped = str(e)
            break
        except ApiError as e:
            if e.kind == "quota":
                client.quota.mark_exhausted()
                stopped = "daily Google limit reached - run Verify again tomorrow"
                break
            if e.retryable:
                try:
                    results = client.batch_get([m for _, _, m in batch])
                except Exception as e2:
                    stopped = f"Google didn't answer ({e2}); run Verify again later"
                    break
            else:
                # One bad id must not block every later check: split the batch until the bad
                # id is on its own, and record just that one as unclear.
                try:
                    results = _split_get(client, [m for _, _, m in batch], e)
                except Exception as e2:
                    stopped = f"Google refused the check: {e2}"
                    break
        _apply(db, batch, results, counts)
    _complete_parents(db)
    with db.write() as c:
        c.execute("UPDATE runs SET ended_at=?, files_done=?, stop_reason=?, summary=? WHERE id=?",
                  (now_iso(), counts["verified"], stopped or "completed",
                   ", ".join(f"{k} {v}" for k, v in counts.items()), run_id))
    s = final_summary(db)
    msg = (f"Verify: {counts['verified']:,} confirmed, {counts['processing']:,} still processing, "
           f"{counts['missing']:,} missing" + (f" ({stopped})" if stopped else ""))
    db.event("verify", msg, level="info" if not counts["missing"] and not stopped else "warning")
    return {"counts": counts, "stopped": stopped, "summary": s, "message": msg}


def _split_get(client: Any, ids: list[str], err: Exception) -> list[Any]:
    from .photos_api import ApiError, GetResult

    if len(ids) == 1:
        return [GetResult(ids[0], False, False, "ERROR", f"Google refused to check this item: {err}")]
    half = len(ids) // 2
    out = []
    for part in (ids[:half], ids[half:]):
        try:
            out.extend(client.batch_get(part))
        except ApiError as e:
            if e.retryable or e.kind in ("quota", "auth", "rate"):
                raise
            out.extend(_split_get(client, part, e))
    return out


def _apply(db: Database, batch: list[tuple[str, int, str]], results: list[Any], counts: dict[str, int]) -> None:
    now = now_iso()
    with db.write() as c:
        for (kind, rid, _mid), r in zip(batch, results, strict=True):
            counts["checked"] += 1
            if r.found and r.processed:
                counts["verified"] += 1
                if kind == "file":
                    db.set_status(rid, "verified", verified_at=now, verify_note=None)
                else:
                    c.execute("UPDATE parts SET status='verified', verified_at=?, verify_note=NULL WHERE id=?",
                              (now, rid))
            elif r.found and r.state in ("PROCESSING", "UNSPECIFIED") and _age_s(c.execute(
                    f"SELECT uploaded_at FROM {'files' if kind == 'file' else 'parts'} WHERE id=?",
                    (rid,)).fetchone()[0]) > PROCESSING_GRACE_S:
                counts["verified"] += 1
                note = "In Google Photos (Google still lists this video as processing)"
                if kind == "file":
                    db.set_status(rid, "verified", verified_at=now, verify_note=note)
                else:
                    c.execute("UPDATE parts SET status='verified', verified_at=?, verify_note=? WHERE id=?",
                              (now, note, rid))
            elif r.found and r.state in ("PROCESSING", "UNSPECIFIED"):
                counts["processing"] += 1
                note = "Google is still processing this video; Verify again later"
                if kind == "file":
                    c.execute("UPDATE files SET verify_note=? WHERE id=?", (note, rid))
                else:
                    c.execute("UPDATE parts SET verify_note=? WHERE id=?", (note, rid))
            elif r.found and r.state == "FAILED":
                counts["failed_processing"] += 1
                _mark_bad(db, c, kind, rid, "processing_failed", "Google could not process this video")
            elif not r.found and r.state == "NOT_VISIBLE":
                # Google accepted the upload but matched it to a copy that was already in the
                # library (same bytes), which this app isn't allowed to read. It IS in Google Photos.
                counts["verified"] += 1
                counts["matched_existing"] = counts.get("matched_existing", 0) + 1
                note = "Already in your Google Photos library (Google matched an existing copy)"
                if kind == "file":
                    flags = c.execute("SELECT flags FROM files WHERE id=?", (rid,)).fetchone()[0] or ""
                    if "matched_existing" not in flags.split(","):
                        flags = ",".join(x for x in (flags, "matched_existing") if x)
                    db.set_status(rid, "verified", verified_at=now, verify_note=note, flags=flags)
                else:
                    c.execute("UPDATE parts SET status='verified', verified_at=?, verify_note=? WHERE id=?",
                              (now, note, rid))
            elif not r.found and r.state == "NOT_FOUND":
                counts["missing"] += 1
                _mark_bad(db, c, kind, rid, "not_found_on_verify",
                          "Google can't find this item (deleted in Google Photos, or the upload was lost)")
            else:
                counts["unknown"] += 1
                note = f"Google gave no clear answer: {r.message}"[:300]
                tbl = "files" if kind == "file" else "parts"
                c.execute(f"UPDATE {tbl} SET verify_note=? WHERE id=?", (note, rid))


def _mark_bad(db: Database, c: Any, kind: str, rid: int, reason: str, note: str) -> None:
    if kind == "file":
        db.set_status(rid, "queued", reason=reason)
        db.set_status(rid, "failed", reason=reason, verify_note=note, last_error=note)
    else:
        c.execute("UPDATE parts SET status='failed', verify_note=?, last_error=? WHERE id=?", (note, note, rid))
        fid = c.execute("SELECT file_id FROM parts WHERE id=?", (rid,)).fetchone()[0]
        st = c.execute("SELECT status FROM files WHERE id=?", (fid,)).fetchone()[0]
        if st == "done":
            db.set_status(fid, "queued", reason=reason)
            db.set_status(fid, "failed", reason=reason, last_error=f"a piece: {note}")


def _complete_parents(db: Database) -> None:
    """Split/re-encoded originals are verified when every piece is."""
    with db.write():
        for r in db.query("SELECT f.id FROM files f WHERE f.status='done' AND f.media_item_id IS NULL AND "
                          "EXISTS (SELECT 1 FROM parts p WHERE p.file_id=f.id) AND NOT EXISTS (SELECT 1 FROM "
                          "parts p WHERE p.file_id=f.id AND p.status <> 'verified')"):
            db.set_status(r["id"], "verified", verified_at=now_iso())


def final_summary(db: Database) -> dict[str, Any]:
    settings = db.get_settings()
    todo = planner.todo_where(settings, include_failed=False)
    q = f"SELECT COUNT(*) n, COALESCE(SUM(f.size),0) b FROM {planner.JOIN} WHERE {planner.ACTIVE} AND "
    pending = db.one(q + todo)
    failed = db.one(q + "f.status='failed'")
    done_unverified = db.one(q + "f.status='done'")
    verified = db.one(q + "f.status='verified'")
    processing = int(db.scalar("SELECT COUNT(*) FROM files WHERE status='done' AND verify_note LIKE "
                               "'%still processing%'") or 0)
    by_reason = {r["reason"] or "upload_failed": r["n"] for r in db.query(
        "SELECT reason, COUNT(*) n FROM files WHERE status='failed' GROUP BY reason")}
    total = pending["n"] + failed["n"] + done_unverified["n"] + verified["n"]
    unlisted = unlisted_folders(db)
    if unlisted and total and pending["n"] == 0 and failed["n"] == 0:
        state = "red"
        msg = (f"{len(unlisted):,} folder(s) on the drive could not be opened, so their photos were never "
               f"looked at (first: {unlisted[0]}). Fix access to them and scan again.")
    elif total == 0:
        state, msg = "empty", "Nothing has been uploaded yet."
    elif pending["n"] == 0 and failed["n"] == 0 and done_unverified["n"] == 0:
        state, msg = "green", f"All {verified['n']:,} files are safely in Google Photos and verified."
    elif pending["n"] == 0 and failed["n"] == 0:
        state = "unverified"
        msg = (f"Upload complete. {done_unverified['n']:,} file(s) not verified yet"
               + (f" ({processing:,} videos still processing at Google)" if processing else "")
               + ". Run Verify.")
    else:
        state = "red"
        parts = []
        if failed["n"]:
            parts.append(f"{failed['n']:,} failed")
        if pending["n"]:
            parts.append(f"{pending['n']:,} not uploaded yet ({reports.human_bytes(pending['b'])})")
        if unlisted:
            parts.append(f"{len(unlisted):,} folder(s) could not be opened")
        msg = "Not finished: " + ", ".join(parts) + "."
    return {"state": state, "message": msg, "verified": verified["n"], "done_unverified": done_unverified["n"],
            "failed": failed["n"], "pending": pending["n"], "pending_bytes": pending["b"],
            "processing": processing, "failed_by_reason": by_reason, "total": total,
            "unlisted_folders": unlisted[:50]}


def unlisted_folders(db: Database) -> list[str]:
    """Folders the last scan of each (still added) source couldn't open."""
    out: list[str] = []
    for r in db.query("SELECT k.value, s.id FROM kv k JOIN sources s ON k.key = 'unlisted_folders:' || s.id"):
        try:
            out += [str(x) for x in json.loads(r["value"]) or []]
        except (ValueError, TypeError):
            continue
    return out


def retry_failed(db: Database) -> int:
    """'Retry these': failed files (and pieces) go back in the queue with a fresh attempt count."""
    n = 0
    with db.write() as c:
        for r in db.query("SELECT id, reason FROM files WHERE status='failed'"):
            big = r["reason"] == "too_big_video" or bool(
                c.execute("SELECT 1 FROM parts WHERE file_id=?", (r["id"],)).fetchone())
            if big:
                c.execute("UPDATE parts SET status='pending', attempts=0, upload_token=NULL, session_url=NULL, "
                          "bytes_sent=0 WHERE file_id=? AND status='failed'", (r["id"],))
                db.set_status(r["id"], "queued", reason="too_big_video", attempts=0)
                db.set_status(r["id"], "uploading", reason="too_big_video")
            else:
                db.set_status(r["id"], "queued", reason=None, attempts=0, upload_token=None, session_url=None,
                              bytes_sent=0, media_item_id=None, create_attempted_at=None)
            n += 1
    if n:
        db.event("retry", f"{n} failed file(s) queued to try again")
    return n
