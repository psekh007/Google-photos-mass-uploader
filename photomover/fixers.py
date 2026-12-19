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
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import config, mac, media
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


WORK_SUBDIR = "PhotoMover-work"
WORK_KINDS = ("datefix", "video", "motion")  # the only subfolders Photo Mover ever writes or cleans
_WORK_FILE = re.compile(r"^\d+_")


def work_dir_problem(path: Path) -> str | None:
    """Why `path` must not be used as the work folder, or None if it's fine.

    Derived files go on the Mac's internal disk only (spec rule 1). Compared case-insensitively
    because macOS volumes usually are ('/volumes/Drive' is '/Volumes/Drive')."""
    try:
        r = Path(os.path.realpath(path.expanduser()))
    except OSError as e:
        return f"can't use that folder: {e}"
    low = str(r).lower().rstrip("/") + "/"
    if not r.is_absolute():
        return "must be a full path like /Users/you/PhotoWork"
    if low.startswith("/volumes/") or low == "/volumes/":
        return "must be on this Mac's internal disk, not an external drive (/Volumes/...)"
    for bad in ("/", "/system/", "/library/", "/applications/", "/private/", "/usr/", "/bin/", "/sbin/",
                "/etc/", "/var/", "/tmp/"):
        if low == bad:
            return "pick a folder inside your home folder"
    if mac.IS_MAC and r.is_mount() and str(r) != "/":
        return "that is a separate disk; pick a folder on the Mac's internal disk"
    return None


def work_dir(settings: dict[str, Any]) -> Path:
    """The work folder. A custom choice always gets its own dedicated subfolder, so Photo Mover
    can never clean up anything it didn't create."""
    custom = str(settings.get("work_dir") or "").strip()
    p = config.work_dir_default()
    if custom:
        base = Path(custom).expanduser()
        why = work_dir_problem(base)
        if why:
            log.warning("Work folder %s can't be used (%s); using the default instead", custom, why)
        else:
            p = base / WORK_SUBDIR
    p.mkdir(parents=True, exist_ok=True)
    return p


def _in_work(path: Path, wd: Path) -> bool:
    """path is a regular Photo Mover file in <wd>/datefix or <wd>/video (case-insensitive check)."""
    try:
        rp = Path(os.path.realpath(path))
        rwd = Path(os.path.realpath(wd))
    except OSError:
        return False
    if work_dir_problem(rwd) is not None:
        return False
    return (rp.parent.name in WORK_KINDS and str(rp.parent.parent).lower() == str(rwd).lower()
            and bool(_WORK_FILE.match(rp.name)) and not str(rp).lower().startswith("/volumes/"))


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
    """Delete a derived file - but only if it really is one of ours inside the work folder."""
    if not path:
        return
    try:
        p = Path(path)
        # Also a copy made in a work folder used before the setting was changed.
        homes = [work_dir(settings), config.work_dir_default()]
        old = p.parent.parent
        if old.name == WORK_SUBDIR:
            homes.append(old)
        if any(_in_work(p, h) for h in homes) and not p.is_symlink():
            p.unlink(missing_ok=True)
        else:
            log.error("Refusing to delete %s: not a Photo Mover file in the work folder", path)
    except OSError:
        log.debug("could not remove %s", path, exc_info=True)


def clean_orphans(db: Database, settings: dict[str, Any]) -> int:
    """Delete work-folder files the ledger no longer needs (after done / crashes).

    Only looks at files directly inside <work>/datefix and <work>/video whose names Photo Mover
    made ('<id>_...'). Never recurses, never follows links, never touches anything else."""
    current = work_dir(settings)
    # Remember every work folder used, so changing the setting doesn't strand old copies there.
    used = [str(x) for x in (db.get_kv("work_dirs_used") or []) if isinstance(x, str)]
    if str(current) not in used:
        used.append(str(current))
        db.set_kv("work_dirs_used", used[-20:])
    keep = {os.path.realpath(r[0]) for r in db.query(
        "SELECT upload_path FROM files WHERE upload_path IS NOT NULL AND status IN ('uploading','queued')")}
    keep |= {os.path.realpath(r[0]) for r in db.query(
        "SELECT work_path FROM parts WHERE work_path IS NOT NULL AND status IN ('pending','uploading')")}
    n = 0
    for wd_s in used:
        wd = Path(wd_s)
        if wd != current and not (wd == config.work_dir_default() or wd.name == WORK_SUBDIR):
            continue
        n += _clean_dir(wd, keep)
    return n


def _clean_dir(wd: Path, keep: set[str]) -> int:
    n = 0
    for kind in WORK_KINDS:
        d = wd / kind
        if d.is_symlink() or not d.is_dir():
            continue
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            p = Path(e.path)
            try:
                if not e.is_file(follow_symlinks=False) or os.path.realpath(p) in keep or not _in_work(p, wd):
                    continue
                os.unlink(p)
                n += 1
            except OSError:
                pass
    return n


# ---------------------------------------------------------------------------- date fixes


def flags_of(row: Any) -> set[str]:
    return {f for f in (row["flags"] or "").split(",") if f}


def needs_date_fix(row: Any, settings: dict[str, Any]) -> bool:
    if settings.get("date_fix", "as_is") != "fix" or not row["capture_date"]:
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


def _tmp_name(dest_dir: Path, fid: Any, name: str) -> Path:
    """'<id>_tmp<random>_<name>': keeps the extension (the tools need it) and the '<id>_' prefix
    (so a leftover is cleaned up like any other work file)."""
    return dest_dir / f"{int(fid)}_tmp{secrets.token_hex(4)}_{name}"


def make_date_copy(row: Any, src: str, settings: dict[str, Any], cancel: threading.Event | None = None) -> str:
    """Copy src into the work folder with the inferred date written in. Returns the copy's path."""
    exe = media.exiftool_path()
    if not exe:
        raise FixError("exiftool is not installed (start Photo Mover with 'Photo Mover.command' while online and it installs itself)")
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
        tmp = _tmp_name(dest_dir, row["id"], name)
        cmd = [exe, "-q", "-q", "-m", "-P", *tags, "-o", str(tmp), src]
        try:
            _run(cmd, timeout=max(120, size // (20 * 1024 * 1024)), cancel=cancel)
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise FixError("exiftool did not produce the copy")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        return str(dest)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    finally:
        release_space(size + 10**6)


# ---------------------------------------------------------------------------- videos over 10 GB


def ffmpeg_path() -> str | None:
    return media.find_tool("ffmpeg")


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
        raise FixError("ffmpeg is not installed (start Photo Mover with 'Photo Mover.command' while online and it installs itself)")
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
        raise FixError("ffmpeg is not installed (start Photo Mover with 'Photo Mover.command' while online and it installs itself)")
    dest_dir = work_dir(settings) / "video"
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = part_name(os.path.basename(frow["relpath"]), part)
    dest = dest_dir / f"{frow['id']}_{part['kind']}_{part['part_index']}{os.path.splitext(name)[1]}"
    dest.unlink(missing_ok=True)
    size = int(frow["size"])
    needed = size if part["kind"] == "reencode" else int(size / part["part_count"] * 1.15)
    reserve_space(settings, needed)
    # Written under a unique name, then renamed: a tool still running from a crashed earlier
    # run can't collide with this one or leave a half-written piece under the real name.
    tmp = _tmp_name(dest_dir, frow["id"], dest.name.split("_", 1)[1])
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
                    str(tmp)]
        else:
            enc, extra = hevc_encoder()
            q = int(settings.get("reencode_quality", 60))
            vq = ["-q:v", str(q)] if enc == "hevc_videotoolbox" else ["-crf", str(max(18, min(40, 51 - q // 2)))]
            cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", src,
                   "-map", "0:v:0", "-map", "0:a?", "-c:v", enc, *vq, *extra, "-c:a", "aac", "-b:a", "192k",
                   *meta, "-movflags", "+faststart", str(tmp)]
        timeout = max(600, size // (5 * 1024 * 1024)) if part["kind"] == "split" else 24 * 3600
        try:
            _run(cmd, timeout=timeout, cancel=cancel)
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise FixError("ffmpeg produced no output")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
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
