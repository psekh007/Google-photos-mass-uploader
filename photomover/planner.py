"""Album planning, storage check, request/time estimates and the dry-run plan.

Albums: every source folder becomes an album named by its path relative to the selected
root ("2019 Iceland", "Family/2012 Christmas"); files directly in the selected folder go
into an album named after that folder (or the drive). Over ~20,000 items -> "(Part 2)"...
Assignments are stable: once a file has an album it keeps it, so re-planning never moves
an uploaded item.
"""

from __future__ import annotations

import logging
import math
import os
import secrets
import sqlite3
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from . import config, reports
from .db import Database, now_iso

log = logging.getLogger("photomover.planner")

ACTIVE = "f.missing=0 AND f.is_excluded=0 AND s.enabled=1"
JOIN = "files f JOIN sources s ON s.id=f.source_id"
IN_FLIGHT = ("uploading", "uploaded_bytes")
TODO_STATES = ("ready", "queued", "failed")
FIXABLE_REASONS = ("too_big_video",)


def todo_where(settings: dict[str, Any], include_failed: bool = True) -> str:
    """SQL condition (on alias f) for files that still need uploading."""
    states = ["ready", "queued", *IN_FLIGHT] + (["failed"] if include_failed else [])
    cond = "f.status IN (" + ",".join(f"'{s}'" for s in states) + ")"
    if settings.get("big_video_action", "split") != "skip":
        cond = f"({cond} OR (f.status='needs_fix' AND f.reason IN ('too_big_video')))"
    return cond


def estimated_pieces(size: int, status: str, reason: str | None, fix_action: str | None,
                     settings: dict[str, Any]) -> int:
    """How many Google items this file becomes (split videos -> several)."""
    if status == "needs_fix" and reason == "too_big_video":
        action = fix_action or settings.get("big_video_action", "split")
        if action == "split":
            return max(2, math.ceil(size / config.SPLIT_TARGET_BYTES))
        return 1
    return 1


# ---------------------------------------------------------------------------- album titles


def source_display_name(src: Any) -> str:
    rel = (src["root_relpath"] or "").strip("/")
    if rel:
        return rel.rsplit("/", 1)[-1]
    return str(src["volume_name_at_add"] or "Photos")


def base_title(dir_relpath: str, root_name: str) -> str:
    t = (dir_relpath or "").strip("/") or root_name
    t = " ".join(t.split())  # collapse whitespace/newlines
    return t[:450] or "Photos"


def part_title(base: str, part: int, multi: bool) -> str:
    return f"{base} (Part {part})" if multi else base


# ---------------------------------------------------------------------------- planning


@dataclass
class PlanResult:
    albums: int
    assigned: int
    split_titles: int
    removed: int


def plan_albums(db: Database, capacity: int = config.ALBUM_SAFE_ITEMS, incremental: bool = False) -> PlanResult:
    """Give every file still to upload an album. incremental=True is for use while an upload is
    running (upload while scanning): it only adds albums and assignments, never renames an album
    or removes one, so the uploader's album-create step can't race with it."""
    settings = db.get_settings()
    flat = settings.get("album_mode") == "flat"
    roots = {r["id"]: source_display_name(r) for r in db.query("SELECT * FROM sources")}
    todo = todo_where(settings)
    rows = db.query(
        f"SELECT f.id, f.source_id, f.dir_relpath, f.relpath, f.size, f.status, f.reason, f.fix_action, "
        f"f.album_id FROM {JOIN} WHERE {ACTIVE} AND ({todo} OR f.status IN ('done','verified')) "
        "ORDER BY f.source_id, f.relpath")
    albums = {a["id"]: dict(a) for a in db.query("SELECT * FROM albums")}
    by_base: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in albums.values():
        by_base[a["base_title"] or a["title"]].append(a)
    for lst in by_base.values():
        lst.sort(key=lambda a: (a["part_number"] or 1))

    load: dict[int, int] = defaultdict(int)  # album id -> planned items (kept assignments)
    needs: dict[str, list[tuple[int, int]]] = defaultdict(list)  # base -> [(file id, pieces)]
    clear: list[int] = []
    for r in rows:
        pieces = estimated_pieces(r["size"], r["status"], r["reason"], r["fix_action"], settings)
        locked = r["status"] in ("done", "verified", *IN_FLIGHT)
        aid = r["album_id"]
        if locked:
            if aid is not None and aid in albums:
                load[aid] += pieces
            continue
        if flat:
            if aid is not None:
                clear.append(r["id"])
            continue
        base = base_title(r["dir_relpath"], roots.get(r["source_id"], "Photos"))
        a = albums.get(aid) if aid is not None else None
        if a is not None and (a["base_title"] or a["title"]) == base:
            load[aid] += pieces
            continue
        needs[base].append((r["id"], pieces))

    assignments: list[tuple[int, int]] = []
    split_titles = 0
    with db.write() as c:
        for base, items in needs.items():
            parts = by_base.get(base, [])
            idx = 0
            for a in parts:
                while idx < len(items) and load[a["id"]] + items[idx][1] <= capacity:
                    assignments.append((a["id"], items[idx][0]))
                    load[a["id"]] += items[idx][1]
                    idx += 1
            while idx < len(items):
                part_no = (max((p["part_number"] or 1) for p in parts) + 1) if parts else 1
                multi = part_no > 1 or sum(n for _, n in items[idx:]) > capacity
                title = _unique_title(c, part_title(base, part_no, multi))
                cur = c.execute("INSERT INTO albums(title, base_title, part_number, source_folder, item_count, "
                                "planned_count) VALUES (?,?,?,?,0,0)", (title, base, part_no, base))
                a = {"id": cur.lastrowid, "title": title, "base_title": base, "part_number": part_no,
                     "google_album_id": None}
                albums[a["id"]] = a
                parts.append(a)
                by_base[base] = parts
                while idx < len(items) and (load[a["id"]] + items[idx][1] <= capacity or load[a["id"]] == 0):
                    assignments.append((a["id"], items[idx][0]))
                    load[a["id"]] += items[idx][1]
                    idx += 1
            # A folder that grew past one album: name part 1 "(Part 1)" if Google hasn't got it yet.
            if len(parts) > 1 and not incremental:
                p1 = parts[0]
                if (p1["part_number"] or 1) == 1 and not p1.get("google_album_id") and \
                        p1["title"] == base:
                    new = _unique_title(c, part_title(base, 1, True))
                    c.execute("UPDATE albums SET title=? WHERE id=?", (new, p1["id"]))
                    p1["title"] = new
                split_titles += 1
        c.executemany("UPDATE files SET album_id=? WHERE id=?", assignments)
        if clear:
            c.executemany("UPDATE files SET album_id=NULL WHERE id=?", [(i,) for i in clear])
        for aid in albums:
            c.execute("UPDATE albums SET planned_count=? WHERE id=?", (load.get(aid, 0), aid))
        # Files that dropped out of the upload set (now skipped/duplicate/excluded/missing) free their slot.
        c.execute(f"UPDATE files SET album_id=NULL WHERE album_id IS NOT NULL AND status NOT IN "
                  f"('done','verified','uploading','uploaded_bytes') AND id NOT IN "
                  f"(SELECT f.id FROM {JOIN} WHERE {ACTIVE} AND {todo})")
        for aid in albums:
            load[aid] = load.get(aid, 0)
        # Drop planned albums nobody uses that Google never saw.
        removed = 0 if incremental else c.execute(
            "DELETE FROM albums WHERE google_album_id IS NULL AND id NOT IN "
            "(SELECT DISTINCT album_id FROM files WHERE album_id IS NOT NULL)").rowcount
    n_alb = int(db.scalar("SELECT COUNT(*) FROM albums WHERE planned_count>0") or 0)
    log.info("Album plan: %d albums, %d new assignments, %d removed", n_alb, len(assignments), removed)
    return PlanResult(n_alb, len(assignments), split_titles, removed)


def _unique_title(c: sqlite3.Connection, title: str) -> str:
    t, n = title, 2
    while c.execute("SELECT 1 FROM albums WHERE title=?", (t,)).fetchone():
        t = f"{title} #{n}"
        n += 1
    return t


def album_list(db: Database, limit: int = 5000) -> list[dict[str, Any]]:
    return [dict(r) for r in db.query(
        "SELECT a.id, a.title, a.part_number, a.planned_count, a.google_album_id IS NOT NULL AS created, "
        "(SELECT COUNT(*) FROM files f WHERE f.album_id=a.id AND f.status IN ('done','verified')) AS uploaded "
        "FROM albums a WHERE a.planned_count>0 ORDER BY a.title LIMIT ?", (limit,))]


# ---------------------------------------------------------------------------- estimates


def upload_requests(size: int, chunk: int) -> int:
    if size <= config.RESUMABLE_THRESHOLD:
        return 1
    return 1 + max(1, math.ceil(size / chunk))


def estimate(db: Database, bytes_per_s: float | None = None) -> dict[str, Any]:
    settings = db.get_settings()
    chunk = int(settings.get("chunk_mb", 256)) * 1024 * 1024
    todo = todo_where(settings)
    n_files = n_items = total_bytes = reqs = big_bytes = 0
    per_album: dict[Any, int] = defaultdict(int)
    for r in db.query(f"SELECT f.size, f.status, f.reason, f.fix_action, f.album_id, f.bytes_sent "
                      f"FROM {JOIN} WHERE {ACTIVE} AND {todo}"):
        pieces = estimated_pieces(r["size"], r["status"], r["reason"], r["fix_action"], settings)
        n_files += 1
        n_items += pieces
        left = max(0, int(r["size"]) - (int(r["bytes_sent"] or 0) if r["status"] == "uploading" else 0))
        total_bytes += left
        if int(r["size"]) >= 1_000_000_000:
            big_bytes += int(r["size"])
        if pieces > 1:
            reqs += sum(upload_requests(min(config.SPLIT_TARGET_BYTES, left), chunk) for _ in range(pieces))
        else:
            reqs += upload_requests(left, chunk)
        per_album[r["album_id"]] += pieces
    create_calls = sum(math.ceil(n / config.BATCH_CREATE_MAX_ITEMS) for n in per_album.values())
    new_albums = int(db.scalar("SELECT COUNT(*) FROM albums WHERE google_album_id IS NULL AND planned_count>0") or 0)
    verify_calls = math.ceil(
        (n_items + int(db.scalar("SELECT COUNT(*) FROM files WHERE status='done'") or 0))
        / config.BATCH_GET_MAX_ITEMS)
    total_reqs = reqs + create_calls + new_albums
    limit = int(settings.get("daily_request_limit") or config.REQUESTS_PER_DAY) - config.QUOTA_RESERVE
    quota_days = (total_reqs + verify_calls) / max(1, limit)
    secs = total_bytes / bytes_per_s if bytes_per_s else None
    # Google lets very large videos in only slowly (see uploader.BigVideoPace).
    from .uploader import BigVideoPace
    big_secs = big_bytes / (BigVideoPace(db).realistic_gb_per_hour() * 1e9) * 3600 if big_bytes else 0.0
    return {
        "files": n_files, "items": n_items, "bytes": total_bytes,
        "requests": {"uploads": reqs, "batch_create": create_calls, "albums": new_albums,
                     "verify": verify_calls, "total": total_reqs + verify_calls, "daily_limit": limit},
        "quota_days": round(quota_days, 2),
        "bytes_per_s": bytes_per_s,
        "upload_seconds": secs,
        # The real duration is whichever is slower: the connection, or Google's daily request limit.
        "big_video_bytes": big_bytes,
        "big_video_seconds": round(big_secs),
        "estimated_seconds": max(secs or 0, big_secs,
                                 (math.ceil(quota_days) - 1) * 86400 if quota_days > 1 else 0) or secs,
    }


# ---------------------------------------------------------------------------- storage


def storage_check(storage: dict[str, Any] | None, needed: int) -> dict[str, Any]:
    """storage: Drive about.storageQuota (strings) or None if unavailable."""
    if storage is None:
        return {"state": "unknown", "message": "Couldn't check Google storage (optional; How to set up Google, step 2)."}
    try:
        usage = int(storage.get("usage") or 0)
        limit = int(storage["limit"]) if storage.get("limit") not in (None, "") else None
    except (TypeError, ValueError):
        return {"state": "unknown", "message": "Google returned storage numbers we couldn't read."}
    if limit is None:
        return {"state": "ok", "usage": usage, "limit": None, "free": None,
                "message": "Google reports no per-user limit (pooled/unlimited storage)."}
    free = max(0, limit - usage)
    if free >= needed * 1.10 + 5 * 10**9:
        state, msg = "ok", f"Plenty of space: {reports.human_bytes(free)} free, need {reports.human_bytes(needed)}."
    elif free >= needed:
        state, msg = "tight", (f"Space is tight: {reports.human_bytes(free)} free, need "
                               f"{reports.human_bytes(needed)}.")
    else:
        state, msg = "short", (f"Not enough space: {reports.human_bytes(free)} free but "
                               f"{reports.human_bytes(needed)} to upload. Free up space or add storage first.")
    return {"state": state, "usage": usage, "limit": limit, "free": free, "message": msg}


# ---------------------------------------------------------------------------- speed test


def speed_test(client: Any, seconds: float = 8.0, max_bytes: int = 24 * 1024 * 1024) -> dict[str, Any]:
    """Upload throwaway random bytes to Google's upload endpoint (never turned into a photo:
    the token is discarded and expires). Costs 2 API requests."""
    from .photos_api import Transfer

    work = config.home_dir() / "tmp"
    work.mkdir(parents=True, exist_ok=True)
    results = []
    for size in (512 * 1024, max_bytes):
        fd, path = tempfile.mkstemp(dir=work, suffix=".bin")
        try:
            with os.fdopen(fd, "wb") as fh:
                left = size
                while left:
                    n = min(left, 1024 * 1024)
                    fh.write(secrets.token_bytes(n))
                    left -= n
            t = Transfer()
            t0 = time.monotonic()
            client.upload_raw(path, size, "photomover-speedtest.bin", t)
            dt_s = max(0.001, time.monotonic() - t0)
            results.append((size, dt_s))
            if dt_s > seconds:
                break
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    size, dt_s = results[-1]
    bps = size / dt_s
    return {"bytes_per_s": bps, "tested_bytes": size, "seconds": round(dt_s, 2), "at": now_iso()}


# ---------------------------------------------------------------------------- dry run


def dry_run(db: Database, client: Any | None = None, run_speed_test: bool = True) -> dict[str, Any]:
    """Full plan without uploading. client=None -> offline plan (no storage/speed)."""
    started = now_iso()
    pr = plan_albums(db)
    summ = reports.summary(db)
    speed = db.get_kv("speed_test")
    storage = None
    storage_error = None
    speed_error = None
    if client is not None:
        try:
            storage = client.storage_quota()
        except Exception as e:
            storage_error = str(e)
            log.info("Storage check unavailable: %s", e)
        if run_speed_test:
            try:
                speed = speed_test(client)
                db.set_kv("speed_test", speed)
            except Exception as e:
                speed_error = str(e)
                log.warning("Speed test failed: %s", e)
    est = estimate(db, (speed or {}).get("bytes_per_s"))
    sc = storage_check(storage, est["bytes"])
    if storage_error:
        sc["error"] = storage_error
    plan = {
        "generated_at": now_iso(),
        "summary": summ,
        "albums": {"count": pr.albums, "split": pr.split_titles, "mode": db.get_settings().get("album_mode")},
        "estimate": est,
        "storage": sc,
        "speed": speed,
        "speed_error": speed_error,
    }
    with db.write() as c:
        c.execute("INSERT INTO runs(started_at, ended_at, mode, stop_reason, summary) VALUES (?,?,?,?,?)",
                  (started, now_iso(), "dry_run", "completed",
                   f"{est['files']} files, {reports.human_bytes(est['bytes'])}, {pr.albums} albums"))
    db.set_kv("last_plan", plan)
    db.event("dry_run", f"Dry run: {est['files']} files ({reports.human_bytes(est['bytes'])}) in "
             f"{pr.albums} albums; about {est['requests']['total']} Google requests "
             f"(~{est['quota_days']} days of quota). {sc['message']}")
    return plan
