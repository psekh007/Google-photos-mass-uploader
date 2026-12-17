"""Generate a small fake "test drive" with known expected outcomes.

Used by the unit tests AND by the built-in self-test (`selftest`) that runs on the
user's Mac, so the real pipeline is exercised with the real tools installed there.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import shutil
import struct
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("photomover.fixtures")

HUGE_VIDEO_SIZE = 11_000_000_000  # sparse "11 GB" video


@dataclass
class Expect:
    status: str
    reason: str | None = None
    flags: set[str] = field(default_factory=set)
    absent_flags: set[str] = field(default_factory=set)
    optional: bool = False  # depends on optional tooling (e.g. HEIC writer)


# --------------------------------------------------------------------------- builders


def make_jpeg(w: int, h: int, color: tuple[int, int, int] = (120, 160, 200),
              exif_date: str | None = None) -> bytes:
    from PIL import Image

    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    if exif_date:
        exif = Image.Exif()
        exif[0x0110] = "PhotoMover Test Camera"  # Model
        ifd = exif.get_ifd(0x8769)
        ifd[36867] = exif_date  # DateTimeOriginal
        ifd[36868] = exif_date  # DateTimeDigitized
        im.save(buf, "JPEG", quality=70, exif=exif)
    else:
        im.save(buf, "JPEG", quality=70)
    return buf.getvalue()


def make_png(w: int, h: int, color: tuple[int, int, int] = (10, 200, 90)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def make_tiff(w: int, h: int) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 50, 50)).save(buf, "TIFF")
    return buf.getvalue()


def make_heic(w: int, h: int, exif_date: str | None = None) -> bytes | None:
    try:
        import pillow_heif
        from PIL import Image

        pillow_heif.register_heif_opener()
        im = Image.new("RGB", (w, h), (90, 90, 200))
        buf = io.BytesIO()
        kw = {}
        if exif_date:
            exif = Image.Exif()
            exif.get_ifd(0x8769)[36867] = exif_date
            kw["exif"] = exif.tobytes()
        im.save(buf, "HEIF", quality=50, **kw)
        return buf.getvalue()
    except Exception as e:  # pragma: no cover - depends on libheif encoder availability
        log.info("HEIC fixture unavailable: %s", e)
        return None


def _atom(typ: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), typ) + body


def make_quicktime(width: int, height: int, duration_s: float = 3.0,
                   created: dt.datetime | None = None, brand: bytes = b"qt  ") -> bytes:
    """Minimal but well-formed QuickTime/MP4: ftyp + moov(mvhd, trak(tkhd)) + mdat."""
    qt_epoch = dt.datetime(1904, 1, 1)
    ctime = int((created - qt_epoch).total_seconds()) if created else 0
    scale = 600
    mvhd = struct.pack(">B3xIIII", 0, ctime, ctime, scale, int(duration_s * scale))
    mvhd += struct.pack(">IH10x", 0x00010000, 0x0100)  # rate, volume, reserved
    mvhd += struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)  # matrix
    mvhd += b"\x00" * 24 + struct.pack(">I", 2)  # pre-defined, next track id
    tkhd = struct.pack(">B3BIIII", 0, 0, 0, 3, ctime, ctime, 1, 0)  # version/flags, times, track id, reserved
    tkhd += struct.pack(">I", int(duration_s * scale)) + b"\x00" * 8  # duration, reserved
    tkhd += struct.pack(">hhhH", 0, 0, 0, 0)  # layer, alt group, volume, reserved
    tkhd += struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
    tkhd += struct.pack(">II", width << 16, height << 16)
    trak = _atom(b"trak", _atom(b"tkhd", tkhd))
    moov = _atom(b"moov", _atom(b"mvhd", mvhd) + trak)
    ftyp = _atom(b"ftyp", brand + struct.pack(">I", 0x200) + brand)
    mdat = _atom(b"mdat", b"\x00" * 1024)
    return ftyp + moov + mdat


# --------------------------------------------------------------------------- the test drive


def build_test_drive(root: Path, include_huge: bool = True) -> dict[str, Expect]:
    """Create fixtures under root. Returns {relpath: Expect}."""
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    exp: dict[str, Expect] = {}

    def put(rel: str, data: bytes, expect: Expect | None) -> Path:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        if expect is not None:
            exp[rel] = expect
        return p

    jpg1 = make_jpeg(400, 300, (200, 100, 50), "2019:07:04 12:34:56")
    put("2019 Iceland/IMG_0001.JPG", jpg1, Expect("ready", absent_flags={"no_date"}))
    put("2019 Iceland/IMG_0001 copy.JPG", jpg1, Expect("duplicate", "duplicate"))
    put("2019 Iceland/IMG_0002.JPG", make_jpeg(640, 480, (10, 20, 30), "2019:07:05 08:00:00"),
        Expect("ready", flags={"has_sidecar"}))
    put("2019 Iceland/IMG_0002.AAE", b"<?xml version='1.0'?><plist></plist>", Expect("skipped", "sidecar"))
    heic = make_heic(512, 384, "2019:07:06 09:10:11")
    if heic:
        put("2019 Iceland/IMG_0003.HEIC", heic, Expect("ready", flags={"live_photo"}, optional=True))
        put("2019 Iceland/IMG_0003.MOV",
            make_quicktime(1920, 1080, 2.5, dt.datetime(2019, 7, 6, 9, 10, 11)),
            Expect("ready", flags={"live_photo"}))
    else:
        put("2019 Iceland/IMG_0003.JPG", make_jpeg(512, 384, (1, 2, 3), "2019:07:06 09:10:11"),
            Expect("ready", flags={"live_photo"}))
        put("2019 Iceland/IMG_0003.MOV",
            make_quicktime(1920, 1080, 2.5, dt.datetime(2019, 7, 6, 9, 10, 11)),
            Expect("ready", flags={"live_photo"}))

    put("Family/2012 Christmas/scan001.jpg", make_jpeg(500, 500, (90, 0, 0)),
        Expect("ready", flags={"date_from_folder"}))
    put("Family/2012/07/scan002.jpg", make_jpeg(500, 500, (0, 90, 0)),
        Expect("ready", flags={"date_from_folder"}))
    put("Undated/random.png", make_png(300, 300), Expect("ready", flags={"no_date"}))
    put("Undated/IMG_20190704_123456.jpg", make_jpeg(300, 300, (5, 5, 5)),
        Expect("ready", flags={"date_from_filename"}))
    put("Été 2020/café ☕.jpg", make_jpeg(300, 300, (7, 70, 170), "2020:08:01 10:00:00"), Expect("ready"))

    put("Misc/tiny.png", make_png(100, 100), Expect("skipped", "too_small"))
    put("Misc/notes.txt", b"hello", Expect("skipped", "not_media"))
    put("Misc/empty.jpg", b"", Expect("skipped", "zero_bytes"))
    put("Misc/design.psd", b"8BPS" + b"\x00" * 100, Expect("skipped", "unsupported_type"))
    put("Misc/scan.tif", make_tiff(300, 300), Expect("ready", flags={"may_fail_type"}))
    put("Misc/photo.xmp", b"<x:xmpmeta/>", Expect("skipped", "sidecar"))

    clip = make_quicktime(640, 480, 4.0, dt.datetime(2018, 5, 1, 15, 0, 0), brand=b"isom")
    put("Videos/clip.mp4", clip, Expect("ready", absent_flags={"no_date"}))
    put("Videos/dup_clip.mp4", clip, Expect("duplicate", "duplicate"))

    # Same size, identical head and tail, different middle: must NOT be duplicates.
    base = make_jpeg(300, 300, (33, 66, 99), "2017:01:01 00:00:00")
    pad = 5 * 1024 * 1024
    a = bytearray(base + b"\x00" * pad)
    b = bytearray(a)
    b[len(base) + pad // 2] = 1
    put("SameSize/a.jpg", bytes(a), Expect("ready"))
    put("SameSize/b.jpg", bytes(b), Expect("ready"))

    # Hidden/system files: never recorded.
    put(".DS_Store", b"\x00\x00\x00\x01Bud1", None)
    put("2019 Iceland/._IMG_0001.JPG", b"\x00\x05\x16\x07", None)
    put(".hidden/secret.jpg", jpg1, None)
    put(".Spotlight-V100/store.db", b"x", None)

    if include_huge:
        p = put("Videos/huge.mov", make_quicktime(3840, 2160, 3600.0, dt.datetime(2016, 1, 1, 12, 0, 0)),
                Expect("needs_fix", "too_big_video"))
        with p.open("r+b") as f:
            f.truncate(HUGE_VIDEO_SIZE)
    return exp


HIDDEN_RELPATHS = {".DS_Store", "2019 Iceland/._IMG_0001.JPG", ".hidden/secret.jpg", ".Spotlight-V100/store.db"}


def snapshot_tree(root: Path) -> dict[str, tuple[int, float, str]]:
    """(size, mtime, sha256-of-first-and-last-MB) for every file: proves nothing was modified."""
    import hashlib
    import os

    out: dict[str, tuple[int, float, str]] = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = Path(dirpath) / name
            st = p.stat()
            h = hashlib.sha256()
            with p.open("rb") as f:
                h.update(f.read(1 << 20))
                if st.st_size > 2 << 20:
                    f.seek(st.st_size - (1 << 20))
                    h.update(f.read())
            out[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime, h.hexdigest())
    return out
