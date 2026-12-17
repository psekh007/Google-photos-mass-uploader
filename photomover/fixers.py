"""Fixers. Everything here writes ONLY into the work folder on the Mac, never the source drive.

* Date fixes: exiftool reads the source (read-only) and writes a *copy* with the inferred
  capture date into the work folder (`exiftool -o <copy> <source>`). The copy is uploaded and
  deleted after Google confirms it.
* Videos over 10 GB: either a lossless split (`ffmpeg -c copy`, pieces of at most ~9 GB) or an
  HEVC re-encode (hevc_videotoolbox on a Mac). Pieces are made one at a time, uploaded, and
  deleted, so the work folder never holds more than a couple of pieces.
* Space guard: never let derivatives grow the work folder past its cap or leave the Mac's disk
  with less than `min_free_gb` free.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import config, media
from .db import Database, now_iso

log = logging.getLogger("photomover.fixers")

DATE_FLAGS = ("date_from_filename", "date_from_folder", "date_from_mtime")
PHOTO_WRITABLE = frozenset({".jpg", ".jpeg", ".jpe", ".heic", ".heif", ".png", ".tif", ".tiff", ".webp",
                            ".avif", ".dng", ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".orf", ".rw2", ".pef",
                            ".raf", ".srw", ".erf", ".3fr", ".mrw", ".mos", ".iiq", ".x3f"})
VIDEO_WRITABLE = frozenset({".mov", ".mp4", ".m4v", ".3gp", ".3g2"})
SPLIT_PLAN_BYTES = 9_000_000_000  # aim lower than the 9.5 GB cap: keyframe cuts vary
SPLIT_KEEP_EXTS = frozenset({".mov", ".mp4", ".m4v", ".mkv", ".mts", ".m2ts", ".m2t", ".avi", ".mpg", ".mpeg"})


class FixError(Exception):
    pass


class NeedSpace(Exception):
    """Not enough room in the work folder / on the Mac's disk right now."""


# ---------------------------------------------------------------------------- work folder & space


def work_dir(settings: dict[str, Any]) -> Path:
    custom = str(settings.get("work_dir") or "").strip()
    p = Path(custom).expanduser() if custom else config.work_dir_default()
    if str(p.resolve()).startswith("/Volumes/"):
        # Spec: derived files go on the Mac's internal disk. Refuse anything under /Volumes.
        log.warning("Work folder %s is on an external volume; using the default instead", p)
        p = config.work_dir_default()
    p.mkdir(parents=True, exist_ok=True)
    return p


def dir_size(p: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


_space_lock = threading.Lock()
_reserved = 0


def reserve_space(settings: dict[str, Any], needed: int) -> None:
    """Raise NeedSpace unless `needed` more bytes fit under both limits. Pair with release_space."""
    global _reserved
    wd = work_dir(settings)
    with _space_lock:
        cap = int(settings.get("work_dir_max_gb", 40)) * 10**9
        min_free = int(settings.get("min_free_gb", 15)) * 10**9
        used = dir_size(wd) + _reserved
        free = shutil.disk_usage(wd).free - _reserved
        if used + needed > cap:
            raise NeedSpace(f"work folder would exceed its {cap // 10**9} GB limit "
                            f"({used // 10**9} GB used, {math.ceil(needed / 10**9)} GB needed)")
        if free - needed < min_free:
            raise NeedSpace(f"the Mac's disk would drop below {min_free // 10**9} GB free "
                            f"({free // 10**9} GB free, {math.ceil(needed / 10**9)} GB needed)")
        _reserved += needed


def release_space(needed: int) -> None:
    global _reserved
    with _space_lock:
        _reserved = max(0, _reserved - needed)


def remove_work_file(path: str | None, settings: dict[str, Any]) -> None:
    """Delete a derived file - but only if it really is inside the work folder."""
    if not path:
        return
    try:
        p = Path(path).resolve()
        wd = work_dir(settings).resolve()
        if wd in p.parents and not str(p).startswith("/Volumes/"):
            p.unlink(missing_ok=True)
        else:
            log.error("Refusing to delete %s: not inside the work folder", path)
    except OSError:
        log.debug("could not remove %s", path, exc_info=True)


def clean_orphans(db: Database, settings: dict[str, Any]) -> int:
    """Delete work-folder files the ledger no longer needs (after done / crashes)."""
    wd = work_dir(settings)
    keep = {r[0] for r in db.query("SELECT upload_path FROM files WHERE upload_path IS NOT NULL "
                                   "AND status IN ('uploading','queued')")}
    keep |= {r[0] for r in db.query("SELECT work_path FROM parts WHERE work_path IS NOT NULL "
                                    "AND status IN ('pending','uploading')")}
    n = 0
    for root, _d, files in os.walk(wd):
        for f in files:
            p = os.path.join(root, f)
            if p not in keep:
                try:
                    os.unlink(p)
                    n += 1
                except OSError:
                    pass
    return n


# ---------------------------------------------------------------------------- date fixes


def flags_of(row: Any) -> set[str]:
    return {f for f in (row["flags"] or "").split(",") if f}


def needs_date_fix(row: Any, settings: dict[str, Any]) -> bool:
    if settings.get("date_fix", "fix") != "fix" or not row["capture_date"]:
        return False
    if not (flags_of(row) & set(DATE_FLAGS)):
        return False
    if row["date_precision"] == "year" and not settings.get("write_year_only_dates", True):
        return False
    ext = (row["ext"] or "").lower()
    return ext in PHOTO_WRITABLE or ext in VIDEO_WRITABLE


def exif_datetime(capture_date: str, precision: str | None) -> str:
    d = dt.datetime.fromisoformat(capture_date[:19])
    if precision not in ("second", "minute"):
        d = d.replace(hour=12, minute=0, second=0)  # midday: no timezone shift to the day before
    return d.strftime("%Y:%m:%d %H:%M:%S")


def make_date_copy(row: Any, src: str, settings: dict[str, Any], cancel: threading.Event | None = None) -> str:
    """Copy src into the work folder with the inferred date written in. Returns the copy's path."""
    exe = media.exiftool_path()
    if not exe:
        raise FixError("exiftool is not installed (brew install exiftool)")
    ext = (row["ext"] or "").lower()
    when = exif_datetime(row["capture_date"], row["date_precision"])
    dest_dir = work_dir(settings) / "datefix"
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = os.path.basename(row["relpath"])
    dest = dest_dir / f"{row['id']}_{name}"
    dest.unlink(missing_ok=True)
    size = int(row["size"])
    reserve_space(settings, size + 10**6)
    try:
        if ext in VIDEO_WRITABLE:
            tags = [f"-QuickTime:CreateDate={when}", f"-QuickTime:ModifyDate={when}",
                    f"-QuickTime:TrackCreateDate={when}", f"-QuickTime:MediaCreateDate={when}",
                    "-api", "QuickTimeUTC=1"]
        else:
            tags = [f"-AllDates={when}"]
            if ext in (".png", ".webp", ".avif", ".heic", ".heif"):
                tags.append(f"-XMP:DateCreated={when}")
        cmd = [exe, "-q", "-q", "-m", "-P", *tags, "-o", str(dest), src]
        _run(cmd, timeout=max(120, size // (20 * 1024 * 1024)), cancel=cancel)
        if not dest.exists() or dest.stat().st_size == 0:
            raise FixError("exiftool did not produce the copy")
        return str(dest)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    finally:
        release_space(size + 10**6)


# ---------------------------------------------------------------------------- videos over 10 GB


def ffmpeg_path() -> str | None:
    for c in (shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if c and os.path.exists(c):
            return c
    return None


def probe_duration(src: str) -> float | None:
    exe = media.ffprobe_path()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration", "-of",
                            "default=noprint_wrappers=1:nokey=1", src], capture_output=True, timeout=120)
        return float(r.stdout.decode().strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def hevc_encoder() -> tuple[str, list[str]]:
    """Best HEVC encoder available: Apple's hardware encoder, else libx265, else libx264."""
    exe = ffmpeg_path()
    out = ""
    if exe:
        try:
            out = subprocess.run([exe, "-hide_banner", "-encoders"], capture_output=True, timeout=30).stdout.decode()
        except (OSError, subprocess.TimeoutExpired):
            out = ""
    if "hevc_videotoolbox" in out:
        return "hevc_videotoolbox", ["-tag:v", "hvc1"]
    if "libx265" in out:
        return "libx265", ["-tag:v", "hvc1"]
    return "libx264", []


def plan_parts(db: Database, frow: Any, src: str, action: str) -> int:
    """Create part rows for a too-big video. Returns the number of parts."""
    if action not in ("split", "reencode"):
        raise FixError(f"unknown fix action {action}")
    if not ffmpeg_path():
        raise FixError("ffmpeg is not installed (brew install ffmpeg)")
    dur = frow["duration"] or probe_duration(src)
    if not dur or dur <= 0:
        raise FixError("could not read the video's length (ffprobe)")
    size = int(frow["size"])
    rows: list[tuple[Any, ...]] = []
    if action == "split":
        n = max(2, math.ceil(size / SPLIT_PLAN_BYTES))
        seg = dur / n
        for i in range(n):
            rows.append((frow["id"], "split", i + 1, n, i * seg, None if i == n - 1 else seg))
    else:
        rows.append((frow["id"], "reencode", 1, 1, 0.0, None))
    with db.write() as c:
        c.execute("DELETE FROM parts WHERE file_id=? AND status IN ('pending','failed')", (frow["id"],))
        c.executemany("INSERT OR IGNORE INTO parts(file_id, kind, part_index, part_count, start_s, duration_s) "
                      "VALUES (?,?,?,?,?,?)", rows)
    return len(rows)


def part_name(name: str, part: Any) -> str:
    stem, ext = os.path.splitext(name)
    if part["kind"] == "reencode":
        return f"{stem} (HEVC).mp4"
    out_ext = ext if ext.lower() in SPLIT_KEEP_EXTS else ".mkv"
    return f"{stem} (part {part['part_index']} of {part['part_count']}){out_ext}"


def _creation_time(frow: Any, offset_s: float) -> str | None:
    if not frow["capture_date"]:
        return None
    try:
        d = dt.datetime.fromisoformat(frow["capture_date"][:19]) + dt.timedelta(seconds=offset_s)
        return d.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    except ValueError:
        return None


def make_part(frow: Any, part: Any, src: str, settings: dict[str, Any],
              cancel: threading.Event | None = None) -> str:
    exe = ffmpeg_path()
    if not exe:
        raise FixError("ffmpeg is not installed (brew install ffmpeg)")
    dest_dir = work_dir(settings) / "video"
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = part_name(os.path.basename(frow["relpath"]), part)
    dest = dest_dir / f"{frow['id']}_{part['kind']}_{part['part_index']}{os.path.splitext(name)[1]}"
    dest.unlink(missing_ok=True)
    size = int(frow["size"])
    needed = size if part["kind"] == "reencode" else int(size / part["part_count"] * 1.15)
    reserve_space(settings, needed)
    try:
        ctime = _creation_time(frow, part["start_s"] or 0.0)
        meta = ["-map_metadata", "0"] + (["-metadata", f"creation_time={ctime}"] if ctime else [])
        if part["kind"] == "split":
            cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
            if part["start_s"]:
                cmd += ["-ss", f"{part['start_s']:.3f}"]
            cmd += ["-i", src]
            if part["duration_s"]:
                cmd += ["-t", f"{part['duration_s']:.3f}"]
            cmd += ["-map", "0:v?", "-map", "0:a?", "-c", "copy", "-avoid_negative_ts", "make_zero", *meta,
                    str(dest)]
        else:
            enc, extra = hevc_encoder()
            q = int(settings.get("reencode_quality", 60))
            vq = ["-q:v", str(q)] if enc == "hevc_videotoolbox" else ["-crf", str(max(18, min(40, 51 - q // 2)))]
            cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", src,
                   "-map", "0:v:0", "-map", "0:a?", "-c:v", enc, *vq, *extra, "-c:a", "aac", "-b:a", "192k",
                   *meta, "-movflags", "+faststart", str(dest)]
        timeout = max(600, size // (5 * 1024 * 1024)) if part["kind"] == "split" else 24 * 3600
        _run(cmd, timeout=timeout, cancel=cancel)
        if not dest.exists() or dest.stat().st_size == 0:
            raise FixError("ffmpeg produced no output")
        out_size = dest.stat().st_size
        if out_size > config.MAX_VIDEO_BYTES:
            raise FixError(f"the {'piece' if part['kind'] == 'split' else 're-encoded video'} is still over "
                           f"10 GB ({out_size / 1e9:.1f} GB); try the other fix or a lower quality")
        return str(dest)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    finally:
        release_space(needed)


# ---------------------------------------------------------------------------- process helper


def _run(cmd: list[str], timeout: float, cancel: threading.Event | None = None) -> None:
    log.info("Running %s (%d args)", os.path.basename(cmd[0]), len(cmd))
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except OSError as e:
        raise FixError(f"could not start {os.path.basename(cmd[0])}: {e}") from e
    t0 = time.monotonic()
    err = b""
    try:
        while True:
            try:
                _, err = p.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if cancel is not None and cancel.is_set():
                    p.kill()
                    p.communicate()
                    from .photos_api import Cancelled
                    raise Cancelled() from None
                if time.monotonic() - t0 > timeout:
                    p.kill()
                    p.communicate()
                    raise FixError(f"{os.path.basename(cmd[0])} took too long") from None
    finally:
        if p.poll() is None:
            p.kill()
    if p.returncode != 0:
        msg = err.decode("utf-8", "replace").strip().splitlines()
        raise FixError(f"{os.path.basename(cmd[0])} failed: {(msg[-1] if msg else 'exit ' + str(p.returncode))[:200]}")


def tools_status() -> dict[str, Any]:
    enc = hevc_encoder()[0] if ffmpeg_path() else None
    return {"ffmpeg": bool(ffmpeg_path()), "exiftool": bool(media.exiftool_path()), "hevc_encoder": enc,
            "checked_at": now_iso()}
