from __future__ import annotations

import datetime as dt
import stat
import struct
import sys
from pathlib import Path

import pytest

from photomover import fixtures, media
from photomover.media import ExifTool, ExifToolError, MetadataReader, meta_from_exiftool_record

HAS_EXIFTOOL = media.exiftool_path() is not None


def test_open_source_is_read_only(tmp_path):
    p = tmp_path / "x.bin"
    p.write_bytes(b"abc")
    with media.open_source(p) as f:
        assert f.read() == b"abc"
        with pytest.raises(OSError):
            f.write(b"zzz")
    assert p.read_bytes() == b"abc"


def test_probe_read_errors(tmp_path):
    with pytest.raises(OSError):
        media.probe_read(str(tmp_path / "missing.jpg"))


# ----- QuickTime parser --------------------------------------------------------

def test_qt_parser_basic(tmp_path):
    p = tmp_path / "a.mov"
    p.write_bytes(fixtures.make_quicktime(1920, 1080, 12.5, dt.datetime(2019, 7, 4, 12, 0, 0)))
    m = media.meta_from_quicktime(str(p))
    assert (m.width, m.height) == (1920, 1080)
    assert m.duration == pytest.approx(12.5)
    assert m.capture_date and m.capture_date.startswith("2019-07-0")
    assert m.error is None


def test_qt_parser_no_date(tmp_path):
    p = tmp_path / "a.mp4"
    p.write_bytes(fixtures.make_quicktime(640, 480, 1.0, None))
    m = media.meta_from_quicktime(str(p))
    assert m.capture_date is None and m.width == 640


def test_qt_parser_64bit_atom_and_v1_mvhd(tmp_path):
    scale, dur = 1000, 5000
    ctime = int((dt.datetime(2020, 1, 1) - dt.datetime(1904, 1, 1)).total_seconds())
    body = struct.pack(">B3xQQIQ", 1, ctime, ctime, scale, dur) + b"\x00" * 80
    mvhd = struct.pack(">I4sQ", 1, b"mvhd", 16 + len(body)) + body  # 64-bit size header
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    p = tmp_path / "v1.mov"
    p.write_bytes(struct.pack(">I4s4sI", 16, b"ftyp", b"qt  ", 0) + moov)
    m = media.meta_from_quicktime(str(p))
    assert m.duration == pytest.approx(5.0)
    assert m.capture_date and m.capture_date.startswith("20")


def test_qt_parser_moov_after_mdat_and_size_zero(tmp_path):
    good = fixtures.make_quicktime(320, 240, 2.0, dt.datetime(2015, 5, 5))
    ftyp, rest = good[:20], good[20:]
    moov_len = struct.unpack(">I", rest[:4])[0]
    moov = rest[:moov_len]
    mdat = struct.pack(">I4s", 8 + 5000, b"mdat") + b"\x00" * 5000
    p = tmp_path / "late.mov"
    p.write_bytes(ftyp + mdat + moov[:4].replace(moov[:4], struct.pack(">I", 0)) + moov[4:])
    m = media.meta_from_quicktime(str(p))
    assert (m.width, m.height) == (320, 240)


@pytest.mark.parametrize("data", [b"", b"\x00\x00", b"garbage" * 100, b"\x00\x00\x00\x04xxxx" * 3,
                                  struct.pack(">I4s", 0xFFFFFFFF, b"moov")])
def test_qt_parser_garbage_never_crashes(tmp_path, data):
    p = tmp_path / "bad.mov"
    p.write_bytes(data)
    m = media.meta_from_quicktime(str(p))
    assert not m.has_dims


def test_qt_parser_truncated(tmp_path):
    good = fixtures.make_quicktime(320, 240, 2.0)
    p = tmp_path / "t.mov"
    p.write_bytes(good[:60])
    media.meta_from_quicktime(str(p))  # must not raise


# ----- Pillow ----------------------------------------------------------------------

def test_pillow_jpeg_with_exif(tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(fixtures.make_jpeg(400, 300, exif_date="2018:02:03 04:05:06"))
    m = media.meta_from_pillow(str(p))
    assert (m.width, m.height) == (400, 300)
    assert m.capture_date == "2018-02-03T04:05:06"


def test_pillow_png_no_date(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(fixtures.make_png(300, 200))
    m = media.meta_from_pillow(str(p))
    assert (m.width, m.height) == (300, 200) and m.capture_date is None


def test_pillow_heic(tmp_path):
    data = fixtures.make_heic(320, 240, "2019:01:01 10:00:00")
    if data is None:
        pytest.skip("HEIC encoder unavailable")
    p = tmp_path / "a.heic"
    p.write_bytes(data)
    m = media.meta_from_pillow(str(p))
    assert (m.width, m.height) == (320, 240)


def test_pillow_corrupt(tmp_path):
    p = tmp_path / "bad.jpg"
    p.write_bytes(b"\xff\xd8\xff garbage")
    m = media.meta_from_pillow(str(p))
    assert m.error and not m.has_dims


def test_pillow_huge_dimension_header_does_not_bomb(tmp_path):
    from PIL import Image

    p = tmp_path / "big.png"
    Image.new("1", (20000, 12000)).save(p)  # 240 MP, tiny file
    m = media.meta_from_pillow(str(p))
    assert (m.width, m.height) == (20000, 12000)


# ----- exiftool record parsing (no exiftool needed) --------------------------------

def test_exiftool_record_parsing():
    m = meta_from_exiftool_record({"ImageSize": "4032 3024", "DateTimeOriginal": "2019:07:04 12:34:56"})
    assert (m.width, m.height, m.capture_date) == (4032, 3024, "2019-07-04T12:34:56")
    m = meta_from_exiftool_record({"ImageWidth": 1920, "ImageHeight": 1080, "Duration": 12.3,
                                   "CreateDate": "0000:00:00 00:00:00", "MediaCreateDate": "2020:01:01 00:00:01"})
    assert (m.width, m.height, m.duration) == (1920, 1080, 12.3)
    assert m.capture_date == "2020-01-01T00:00:01"
    m = meta_from_exiftool_record({"ImageSize": "640x480", "Error": "File format error"})
    assert (m.width, m.height) == (640, 480) and m.error == "File format error"
    m = meta_from_exiftool_record({"ExifImageWidth": "0", "ImageWidth": "abc"})
    assert not m.has_dims


# ----- real exiftool ---------------------------------------------------------------

@pytest.mark.skipif(not HAS_EXIFTOOL, reason="exiftool not installed")
def test_exiftool_batch(tmp_path):
    a = tmp_path / "a.jpg"
    a.write_bytes(fixtures.make_jpeg(400, 300, exif_date="2018:02:03 04:05:06"))
    b = tmp_path / "ü ñ ☕ b.mov"
    b.write_bytes(fixtures.make_quicktime(1280, 720, 3.0, dt.datetime(2017, 1, 2, 3, 4, 5)))
    c = tmp_path / "missing.jpg"
    et = ExifTool(media.exiftool_path())
    try:
        recs = et.read([str(a), str(b), str(c)])
        assert len(recs) == 3
        ma, mb, mc = (meta_from_exiftool_record(r) for r in recs)
        assert (ma.width, ma.height, ma.capture_date) == (400, 300, "2018-02-03T04:05:06")
        assert (mb.width, mb.height) == (1280, 720) and mb.capture_date
        assert not mc.has_dims
        # process survives and can be reused
        assert et.read([str(a)])[0]
    finally:
        et.close()


def _fake_exe(tmp_path: Path, body: str) -> str:
    p = tmp_path / "fake_exiftool.py"
    p.write_text(f"#!{sys.executable}\n{body}\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


@pytest.mark.skipif(sys.platform == "win32", reason="posix only")
def test_exiftool_timeout_and_fallback(tmp_path):
    hang = _fake_exe(tmp_path, "import time\nwhile True: time.sleep(1)")
    et = ExifTool(hang, timeout=0.5)
    with pytest.raises(ExifToolError):
        et.read([str(tmp_path / "x.jpg")])
    et.close()
    # MetadataReader falls back to Pillow per file when exiftool misbehaves
    img = tmp_path / "a.jpg"
    img.write_bytes(fixtures.make_jpeg(300, 300, exif_date="2010:10:10 10:10:10"))
    r = MetadataReader(use_exiftool=False)
    r.exiftool = ExifTool(hang, timeout=0.3)
    metas = r.read_many([(str(img), ".jpg", "photo"), (str(img), ".jpg", "photo")])
    assert all(m.width == 300 and m.capture_date for m in metas)
    r.close()


@pytest.mark.skipif(sys.platform == "win32", reason="posix only")
def test_exiftool_crash_detected(tmp_path):
    die = _fake_exe(tmp_path, "import sys\nsys.exit(3)")
    et = ExifTool(die, timeout=5)
    with pytest.raises(ExifToolError):
        et.read([str(tmp_path / "x.jpg")])
    et.close()


@pytest.mark.skipif(sys.platform == "win32", reason="posix only")
def test_exiftool_invalid_json(tmp_path):
    bad = _fake_exe(tmp_path, (
        "import sys\n"
        "for line in sys.stdin:\n"
        "    if line.startswith('-execute'):\n"
        "        n=line.strip()[8:]\n"
        "        print('not json'); print('{ready'+n+'}'); sys.stdout.flush()\n"))
    et = ExifTool(bad, timeout=5)
    with pytest.raises(ExifToolError):
        et.read([str(tmp_path / "x.jpg")])
    et.close()


def test_exiftool_rejects_newline_path(tmp_path):
    et = ExifTool("/bin/true")
    with pytest.raises(ExifToolError):
        et.read(["a\nb.jpg"])


def test_reader_without_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "ffprobe_path", lambda: None)
    r = MetadataReader(use_exiftool=False)
    mov = tmp_path / "a.mov"
    mov.write_bytes(fixtures.make_quicktime(800, 600, 2.0, dt.datetime(2014, 4, 4)))
    avi = tmp_path / "a.avi"
    avi.write_bytes(b"RIFF....AVI ")
    raw = tmp_path / "a.cr2"
    raw.write_bytes(b"II*\x00")
    m_mov, m_avi, m_raw = r.read_many([(str(mov), ".mov", "video"), (str(avi), ".avi", "video"),
                                       (str(raw), ".cr2", "photo")])
    assert m_mov.width == 800 and m_mov.tool == "qtparse"
    assert m_avi.error and "ffmpeg" in m_avi.error
    assert m_raw.error and "exiftool" in m_raw.error


@pytest.mark.skipif(media.ffprobe_path() is None, reason="ffprobe not installed")
def test_ffprobe_garbage(tmp_path):
    p = tmp_path / "x.avi"
    p.write_bytes(b"garbage")
    m = media.meta_from_ffprobe(str(p), media.ffprobe_path())
    assert not m.has_dims


def test_describe_tools():
    d = media.describe_tools()
    assert set(d) >= {"exiftool", "ffprobe", "ffmpeg"}


def test_no_write_flags_in_exiftool_args():
    """Safety: exiftool is never asked to write."""
    for arg in ExifTool.ARGS:
        assert not (arg.startswith("-") and "=" in arg), arg  # "-TAG=value" would be a write
        assert arg.lower() not in ("-overwrite_original", "-o", "-tagsfromfile", "-delete_original",
                                   "-overwrite_original_in_place", "-geotag")


@pytest.mark.skipif(sys.platform == "win32", reason="posix only")
def test_exiftool_restart_does_not_mix_outputs(tmp_path):
    """After a timeout kill, output from the dead process must never reach the new one."""
    counter = tmp_path / "runs"
    body = (
        "import sys, time, pathlib\n"
        f"c = pathlib.Path({str(counter)!r})\n"
        "n = int(c.read_text()) if c.exists() else 0\n"
        "c.write_text(str(n + 1))\n"
        "if n == 0:\n"
        "    print('[{\"SourceFile\": \"stale\"}]'); sys.stdout.flush(); time.sleep(30)\n"
        "for line in sys.stdin:\n"
        "    if line.startswith('-execute'):\n"
        "        k = line.strip()[8:]\n"
        "        print('[{\"ImageSize\": \"640 480\"}]'); print('{ready' + k + '}'); sys.stdout.flush()\n"
    )
    exe = _fake_exe(tmp_path, body)
    et = ExifTool(exe, timeout=0.5)
    with pytest.raises(ExifToolError):
        et.read(["/x/a.jpg"])
    recs = et.read(["/x/a.jpg"])
    assert recs[0].get("ImageSize") == "640 480"
    et.close()


def test_exiftool_args_request_utc_conversion():
    assert "QuickTimeUTC=1" in ExifTool.ARGS
