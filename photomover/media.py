"""Read-only media inspection: dimensions, duration, capture date.

Strategy (first that works wins, per file):
  1. exiftool in -stay_open batch mode (fast, understands RAW/HEIC/video)
  2. Pillow (+pillow-heif) for images
  3. Built-in QuickTime/MP4 atom parser for .mov/.mp4/.m4v/.3gp
  4. ffprobe for other videos

No tool ever receives write arguments. Files are opened only through `open_source`.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import logging
import os
import queue
import shutil
import struct
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from . import config
from .dates import parse_exif_datetime

log = logging.getLogger("photomover.media")


# --------------------------------------------------------------------------- read-only access


def open_source(path: str | os.PathLike[str]) -> IO[bytes]:
    """The ONLY way the app opens a file on the source drive: binary, read-only."""
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.fdopen(fd, "rb", buffering=0)
    except Exception:
        os.close(fd)
        raise


def probe_read(path: str, nbytes: int = 65536) -> None:
    """Read the first bytes to prove the file is readable. Raises OSError otherwise."""
    with open_source(path) as f:
        f.read(nbytes)


# --------------------------------------------------------------------------- result


@dataclass
class Meta:
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    capture_date: str | None = None
    date_precision: str | None = None
    tool: str = ""
    error: str | None = None

    @property
    def has_dims(self) -> bool:
        return bool(self.width and self.height)


# --------------------------------------------------------------------------- exiftool

_EXIF_DATE_TAGS = (
    "DateTimeOriginal",
    "SubSecDateTimeOriginal",
    "CreationDate",  # QuickTime Keys (iPhone), includes timezone
    "CreateDate",
    "MediaCreateDate",
    "TrackCreateDate",
    "DateCreated",  # XMP/IPTC
)


EXIFTOOL_DIR = "Image-ExifTool-13.69"   # must match photomover/scripts/install_tools.sh


def tool_dirs() -> list[Path]:
    """Folders the launcher installs helper tools into (checked after Homebrew's)."""
    out: list[Path] = []
    for base in (config.home_dir() / "tools", Path.home() / "PhotoMover" / "tools"):
        for d in (base / "bin", base / EXIFTOOL_DIR):
            if d not in out:
                out.append(d)
    return out


def find_tool(name: str) -> str | None:
    """Find a helper program: PATH, then Homebrew, then Photo Mover's own tools folder."""
    p = shutil.which(name)
    if p:
        return p
    cands = [Path("/opt/homebrew/bin") / name, Path("/usr/local/bin") / name]
    cands += [d / name for d in tool_dirs()]
    for cand in cands:
        if os.access(cand, os.X_OK) and cand.is_file():
            return str(cand)
    return None


def exiftool_path() -> str | None:
    return find_tool("exiftool")


def ffprobe_path() -> str | None:
    return find_tool("ffprobe")


def meta_from_exiftool_record(rec: dict[str, Any]) -> Meta:
    m = Meta(tool="exiftool")
    size = rec.get("ImageSize")
    w = h = None
    if isinstance(size, str) and " " in size:
        a, _, b = size.partition(" ")
        w, h = _to_int(a), _to_int(b)
    elif isinstance(size, str) and "x" in size:
        a, _, b = size.partition("x")
        w, h = _to_int(a), _to_int(b)
    if not (w and h):
        w = _to_int(rec.get("ExifImageWidth")) or _to_int(rec.get("ImageWidth"))
        h = _to_int(rec.get("ExifImageHeight")) or _to_int(rec.get("ImageHeight"))
    m.width, m.height = w, h
    dur = rec.get("Duration")
    if isinstance(dur, (int, float)) and dur > 0:
        m.duration = float(dur)
    for tag in _EXIF_DATE_TAGS:
        got = parse_exif_datetime(rec.get(tag))
        if got:
            m.capture_date, m.date_precision = got
            break
    if rec.get("Error"):
        m.error = str(rec["Error"])[:300]
    return m


def _to_int(v: Any) -> int | None:
    try:
        i = int(float(v))
        return i if i > 0 else None
    except (TypeError, ValueError):
        return None


class ExifToolError(RuntimeError):
    pass


class ExifTool:
    """A persistent exiftool process (-stay_open). Thread-safe; restarts itself if it dies."""

    ARGS = [
        "-json", "-n", "-fast", "-q", "-q", "-m",
        "-charset", "filename=utf8",
        "-api", "largefilesupport=1",
        "-api", "QuickTimeUTC=1",  # QuickTime dates are UTC by spec: show them in Mac local time
        "-ImageSize", "-ImageWidth", "-ImageHeight", "-ExifImageWidth", "-ExifImageHeight",
        "-Duration", *[f"-{t}" for t in _EXIF_DATE_TAGS],
    ]

    def __init__(self, exe: str, timeout: float = config.EXIFTOOL_TIMEOUT_S) -> None:
        self.exe = exe
        self.timeout = timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._lock = threading.Lock()
        self._counter = 0

    def _start(self) -> None:
        self._proc = subprocess.Popen(
            [self.exe, "-stay_open", "True", "-@", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        q: queue.Queue[bytes | None] = queue.Queue()
        self._lines = q  # each process gets its own queue: a dead process can't leak into a new one
        proc = self._proc

        def pump_out() -> None:
            assert proc.stdout
            for line in iter(proc.stdout.readline, b""):
                q.put(line)
            q.put(None)

        def pump_err() -> None:
            assert proc.stderr
            for line in iter(proc.stderr.readline, b""):
                txt = line.decode("utf-8", "replace").strip()
                if txt:
                    log.debug("exiftool: %s", txt[:300])

        threading.Thread(target=pump_out, name="exiftool-out", daemon=True).start()
        threading.Thread(target=pump_err, name="exiftool-err", daemon=True).start()
        log.info("exiftool started (pid %s)", self._proc.pid)

    def close(self) -> None:
        with self._lock:
            self._kill()

    def _kill(self, graceful: bool = True) -> None:
        p = self._proc
        self._proc = None
        if p is None:
            return
        if not graceful:
            with contextlib.suppress(Exception):
                p.kill()
                p.wait(timeout=5)
            return
        with contextlib.suppress(Exception):
            assert p.stdin
            p.stdin.write(b"-stay_open\nFalse\n")
            p.stdin.flush()
            p.stdin.close()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            with contextlib.suppress(Exception):
                p.wait(timeout=5)

    def read(self, paths: list[str]) -> list[dict[str, Any]]:
        """Return one record per path (same order). Raises ExifToolError on timeout/crash."""
        if not paths:
            return []
        if any("\n" in p or "\r" in p for p in paths):
            raise ExifToolError("path contains a newline")
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            assert self._proc and self._proc.stdin
            self._counter += 1
            n = self._counter
            payload = "\n".join([*self.ARGS, *paths, f"-execute{n}", ""]).encode("utf-8")
            try:
                self._proc.stdin.write(payload)
                self._proc.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                self._kill(graceful=False)
                raise ExifToolError(f"exiftool pipe broke: {e}") from e
            marker = f"{{ready{n}}}".encode()
            buf = io.BytesIO()
            while True:
                try:
                    line = self._lines.get(timeout=self.timeout)
                except queue.Empty:
                    self._kill(graceful=False)
                    raise ExifToolError(f"exiftool timed out after {self.timeout}s") from None
                if line is None:
                    self._kill(graceful=False)
                    raise ExifToolError("exiftool exited unexpectedly")
                if line.strip() == marker:
                    break
                buf.write(line)
        raw = buf.getvalue().strip()
        recs: list[dict[str, Any]] = []
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(parsed, list):
                    recs = [r for r in parsed if isinstance(r, dict)]
            except ValueError as e:
                raise ExifToolError(f"exiftool returned invalid JSON: {e}") from e
        by_src = {os.path.normpath(str(r.get("SourceFile", ""))): r for r in recs}
        out: list[dict[str, Any]] = []
        for i, p in enumerate(paths):
            r = by_src.get(os.path.normpath(p))
            if r is None and len(recs) == len(paths):
                r = recs[i]
            out.append(r or {"Error": "no output from exiftool"})
        return out

    def version(self) -> str | None:
        try:
            r = subprocess.run([self.exe, "-ver"], capture_output=True, timeout=30, check=False)
            return r.stdout.decode().strip() or None
        except (OSError, subprocess.TimeoutExpired):
            return None


# --------------------------------------------------------------------------- Pillow

_pillow_ready = False


def _init_pillow() -> bool:
    global _pillow_ready
    if _pillow_ready:
        return True
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = None  # we only read headers; never decode
        try:
            import pillow_heif

            pillow_heif.register_heif_opener()
            with contextlib.suppress(Exception):
                pillow_heif.register_avif_opener()  # type: ignore[attr-defined]
        except Exception as e:  # pragma: no cover - depends on install
            log.warning("pillow-heif unavailable (%s); HEIC dimensions need exiftool", e)
        _pillow_ready = True
    except Exception as e:  # pragma: no cover
        log.error("Pillow unavailable: %s", e)
        return False
    return True


def meta_from_pillow(path: str) -> Meta:
    m = Meta(tool="pillow")
    if not _init_pillow():
        m.error = "Pillow not installed"
        return m
    from PIL import Image

    try:
        with open_source(path) as fh, Image.open(fh) as im:
            m.width, m.height = im.size
            try:
                exif = im.getexif()
                cands = []
                with contextlib.suppress(Exception):
                    sub = exif.get_ifd(0x8769)
                    cands += [sub.get(36867), sub.get(36868)]  # DateTimeOriginal, DateTimeDigitized
                for c in cands:
                    got = parse_exif_datetime(c.decode() if isinstance(c, bytes) else c)
                    if got:
                        m.capture_date, m.date_precision = got
                        break
            except Exception as e:
                log.debug("EXIF read failed for %s: %s", path, e)
    except OSError as e:
        m.error = f"{type(e).__name__}: {e}"[:300]
    except Exception as e:  # corrupt/unsupported image: Pillow raises many types
        m.error = f"{type(e).__name__}: {e}"[:300]
    return m


# --------------------------------------------------------------------------- QuickTime parser

_QT_EPOCH_OFFSET = 2082844800  # seconds between 1904-01-01 and 1970-01-01
_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"udta"}


def _iter_atoms(f: IO[bytes], start: int, end: int, depth: int = 0):  # type: ignore[no-untyped-def]
    pos = start
    count = 0
    while pos + 8 <= end and count < 10000:
        count += 1
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            return
        size, typ = struct.unpack(">I4s", hdr)
        hdr_len = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                return
            size = struct.unpack(">Q", ext)[0]
            hdr_len = 16
        elif size == 0:
            size = end - pos
        if size < hdr_len:
            return
        yield typ, pos + hdr_len, min(pos + size, end)
        pos += size


def meta_from_quicktime(path: str) -> Meta:
    m = Meta(tool="qtparse")
    try:
        with open_source(path) as raw:
            f = io.BufferedReader(raw, buffer_size=65536)  # type: ignore[arg-type]
            end = os.fstat(raw.fileno()).st_size
            dims: list[tuple[float, float]] = []
            found_moov = False

            def walk(s: int, e: int, depth: int) -> None:
                nonlocal found_moov
                if depth > 8:
                    return
                for typ, body, stop in _iter_atoms(f, s, e, depth):
                    if typ == b"moov":
                        found_moov = True
                    if typ == b"mvhd":
                        f.seek(body)
                        data = f.read(32)
                        if len(data) < 20:
                            continue
                        ver = data[0]
                        if ver == 1 and len(data) >= 32:
                            ctime, _mt, scale, dur = struct.unpack(">QQIQ", data[4:32])
                        else:
                            ctime, _mt, scale, dur = struct.unpack(">IIII", data[4:20])
                        if scale:
                            m.duration = dur / scale
                        if ctime > _QT_EPOCH_OFFSET:
                            try:
                                when = dt.datetime.fromtimestamp(ctime - _QT_EPOCH_OFFSET)
                                got = parse_exif_datetime(when.strftime("%Y:%m:%d %H:%M:%S"))
                                if got:
                                    m.capture_date, m.date_precision = got
                            except (OverflowError, OSError, ValueError):
                                pass
                    elif typ == b"tkhd":
                        if stop - body >= 84:
                            f.seek(stop - 8)
                            w, h = struct.unpack(">II", f.read(8))
                            if w and h:
                                dims.append((w / 65536.0, h / 65536.0))
                    elif typ in _CONTAINERS:
                        walk(body, stop, depth + 1)

            walk(0, end, 0)
            if not found_moov:
                m.error = "no moov atom (not a QuickTime/MP4 file, or truncated)"
            if dims:
                w, h = max(dims, key=lambda d: d[0] * d[1])
                m.width, m.height = int(round(w)), int(round(h))
    except (OSError, struct.error) as e:
        m.error = f"{type(e).__name__}: {e}"[:300]
    return m


# --------------------------------------------------------------------------- ffprobe


def meta_from_ffprobe(path: str, exe: str) -> Meta:
    m = Meta(tool="ffprobe")
    try:
        r = subprocess.run(
            [exe, "-v", "error", "-print_format", "json", "-show_entries",
             "format=duration:format_tags=creation_time:stream=width,height,codec_type", path],
            capture_output=True, timeout=60, check=False,
        )
        data = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        m.error = str(e)[:300]
        return m
    fmt = data.get("format") or {}
    with contextlib.suppress(TypeError, ValueError):
        m.duration = float(fmt.get("duration"))
    got = parse_exif_datetime((fmt.get("tags") or {}).get("creation_time"))
    if got:
        m.capture_date, m.date_precision = got
    for s in data.get("streams") or []:
        if s.get("codec_type") == "video" and s.get("width"):
            m.width, m.height = int(s["width"]), int(s.get("height") or 0) or None
            break
    if r.returncode != 0 and not m.has_dims:
        m.error = r.stderr.decode("utf-8", "replace").strip()[:300] or "ffprobe failed"
    return m


# --------------------------------------------------------------------------- facade

QT_EXTS = {".mov", ".mp4", ".m4v", ".3gp", ".3g2"}
PILLOW_EXTS = {".jpg", ".jpeg", ".jpe", ".png", ".gif", ".webp", ".heic", ".heif", ".avif",
               ".tif", ".tiff", ".bmp", ".ico"}


class MetadataReader:
    """Batch metadata reader with automatic fallbacks. Use as a context manager."""

    def __init__(self, use_exiftool: bool = True) -> None:
        exe = exiftool_path() if use_exiftool else None
        self.exiftool: ExifTool | None = ExifTool(exe) if exe else None
        self.ffprobe = ffprobe_path()
        self.exiftool_failures = 0

    def __enter__(self) -> MetadataReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.exiftool:
            self.exiftool.close()

    def read_many(self, items: list[tuple[str, str, str]], _depth: int = 0) -> list[Meta]:
        """items: (abs_path, ext, media_kind). Returns Meta per item, same order."""
        results: list[Meta | None] = [None] * len(items)
        # exiftool reads one path per line, so a name with a line break can't be sent to it: those
        # go straight to the fallback readers instead of spoiling the whole batch.
        ok_idx = [i for i, (p, _, _) in enumerate(items) if "\n" not in p and "\r" not in p]
        if self.exiftool and self.exiftool_failures < 8 and ok_idx:
            batch = [items[i] for i in ok_idx]
            try:
                recs = self.exiftool.read([p for p, _, _ in batch])
                self.exiftool_failures = 0
                for i, rec in zip(ok_idx, recs, strict=True):
                    meta = meta_from_exiftool_record(rec)
                    if meta.has_dims or meta.capture_date or meta.duration:
                        results[i] = meta
            except ExifToolError as e:
                if _depth == 0:  # one bad file costs one failure, not one per halving step
                    self.exiftool_failures += 1
                log.warning("exiftool batch failed (%s); falling back per file", e)
                if len(batch) > 1:  # isolate a poison file by retrying halves
                    mid = len(batch) // 2
                    for part_idx in (ok_idx[:mid], ok_idx[mid:]):
                        metas = self.read_many([items[i] for i in part_idx], _depth + 1)
                        for i, m in zip(part_idx, metas, strict=True):
                            results[i] = m
        for i, (path, ext, kind) in enumerate(items):
            if results[i] is None:
                results[i] = self.read_one_fallback(path, ext, kind)
        return [r if r is not None else Meta(error="no reader") for r in results]

    def read_one_fallback(self, path: str, ext: str, kind: str) -> Meta:
        if kind == "photo" and ext in PILLOW_EXTS:
            return meta_from_pillow(path)
        if kind == "video":
            if ext in QT_EXTS:
                m = meta_from_quicktime(path)
                if m.has_dims or m.duration:
                    return m
            if self.ffprobe:
                return meta_from_ffprobe(path, self.ffprobe)
            return Meta(tool="none", error="install exiftool or ffmpeg to read this video's details")
        return Meta(tool="none", error="install exiftool to read this file's details (RAW)")


def describe_tools() -> dict[str, Any]:
    et = exiftool_path()
    ff = ffprobe_path()
    return {
        "exiftool": et,
        "exiftool_version": ExifTool(et).version() if et else None,
        "ffprobe": ff,
        "ffmpeg": find_tool("ffmpeg"),
    }
