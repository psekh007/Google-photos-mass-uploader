"""Live Photo pairs -> one Google motion photo (owner request, 2026-12-19)."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import time

import pytest
from PIL import Image

from photomover import auth as authm
from photomover import fixers, fixtures, motion, uploader
from photomover.fakeapi import sign_in_with_fake
from photomover.photos_api import PhotosClient
from photomover.quota import QuotaCounter
from photomover.scanner import add_source, run_pipeline

FFMPEG = shutil.which("ffmpeg")
EXIFTOOL = shutil.which("exiftool")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")


def make_clip(path, codec="libx264", seconds=2):
    """A short iPhone-like .MOV (QuickTime container, AAC audio)."""
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=15:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=d={seconds}", "-c:v", codec, "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", "-f", "mov", str(path)], check=True)


def make_pair(folder, stem="IMG_0001", still="heic"):
    folder.mkdir(parents=True, exist_ok=True)
    if still == "heic":
        data = fixtures.make_heic(640, 480, "2021:05:04 10:11:12")
        if data is None:
            pytest.skip("no HEIC encoder")
        (folder / f"{stem}.HEIC").write_bytes(data)
    else:
        (folder / f"{stem}.JPG").write_bytes(fixtures.make_jpeg(640, 480, exif_date="2021:05:04 10:11:12"))
    make_clip(folder / f"{stem}.MOV")


def split(data: bytes):
    xmp = re.search(rb'MicroVideoOffset="(\d+)"', data)
    assert xmp, "no motion-photo XMP"
    n = int(xmp.group(1))
    return data[:-n], data[-n:]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


@needs_ffmpeg
def test_heic_live_photo_becomes_a_motion_photo(tmp_path):
    src = tmp_path / "drive"
    make_pair(src)
    before = {p.name: sha(p) for p in src.iterdir()}
    settings = {"work_dir": str(tmp_path / "work"), "work_dir_max_gb": 5, "min_free_gb": 0}
    row = {"id": 7, "relpath": "IMG_0001.HEIC"}
    out = motion.make(row, str(src / "IMG_0001.HEIC"), str(src / "IMG_0001.MOV"), settings)
    assert out.endswith("7_IMG_0001.MP.jpg") and "/motion/" in out
    data = open(out, "rb").read()
    jpeg, clip = split(data)
    assert data[:2] == b"\xff\xd8" and jpeg.endswith(b"\xff\xd9")
    assert clip[4:8] == b"ftyp" and clip[8:12] != b"qt  "  # real MP4, not QuickTime
    assert b'GCamera:MotionPhoto="1"' in data and b'Item:Semantic="MotionPhoto"' in data
    im = Image.open(io.BytesIO(jpeg))
    assert im.size == (640, 480) and im.format == "JPEG"
    exif = im.getexif()
    assert exif.get(0x0112) == 1
    assert exif.get_ifd(0x8769).get(36867) == "2021:05:04 10:11:12"  # capture date kept
    # the clip plays: ffprobe sees the picture and the sound, picture not re-encoded (h264 kept)
    probe = tmp_path / "clip.mp4"
    probe.write_bytes(clip)
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(probe)],
                                     capture_output=True).stdout)
    kinds = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
    assert kinds.get("video") == "h264" and kinds.get("audio") == "aac"
    if EXIFTOOL:
        r = subprocess.run([EXIFTOOL, "-j", "-G1", "-MotionPhoto", "-Warning", out], capture_output=True)
        d = json.loads(r.stdout)[0]
        assert d.get("XMP-GCamera:MotionPhoto") == 1 and "ExifTool:Warning" not in d, d
    assert {p.name: sha(p) for p in src.iterdir()} == before  # originals untouched


@needs_ffmpeg
def test_jpeg_still_keeps_its_picture_and_existing_motion_photos_are_left_alone(tmp_path):
    src = tmp_path / "drive"
    make_pair(src, still="jpg")
    settings = {"work_dir": str(tmp_path / "work"), "work_dir_max_gb": 5, "min_free_gb": 0}
    row = {"id": 3, "relpath": "IMG_0001.JPG"}
    out = motion.make(row, str(src / "IMG_0001.JPG"), str(src / "IMG_0001.MOV"), settings)
    jpeg, _ = split(open(out, "rb").read())
    orig = (src / "IMG_0001.JPG").read_bytes()
    # only the header changed: the compressed picture is byte-for-byte the original's
    assert jpeg.endswith(orig[motion._segments(orig)[1]:])
    # a photo that already is a motion photo is never merged again
    already = src / "PXL_1.JPG"
    already.write_bytes(open(out, "rb").read())
    with pytest.raises(fixers.FixError, match="already"):
        motion.make({"id": 4, "relpath": "PXL_1.JPG"}, str(already), str(src / "IMG_0001.MOV"), settings)


# ---------------------------------------------------------------------------- end to end


class Env:
    def __init__(self, db, fake, root):
        self.db, self.fake, self.root = db, fake, root
        self.auth = authm.AuthManager(db)
        sign_in_with_fake(self.auth, fake)
        r = add_source(db, str(root))
        assert r.ok, r.message
        run_pipeline(db, [r.source_id], keep_awake=False)

    def run(self):
        c = PhotosClient(self.auth.token_provider(), QuotaCounter(self.db), timeout_read=5)
        up = uploader.Uploader(self.db, c, self.auth, keep_awake=False, account=self.auth.email)
        up.start()
        up.join(90)
        c.close()
        assert not up.running, up.message
        return up

    def row(self, name):
        return self.db.one("SELECT * FROM files WHERE relpath LIKE ?", (f"%{name}",))


@pytest.fixture
def drive(tmp_path, db, monkeypatch):
    root = tmp_path / "Volumes" / "Phone" / "Photos"
    make_pair(root / "2021 Trip")
    (root / "2021 Trip" / "beach.jpg").write_bytes(fixtures.make_jpeg(640, 480, exif_date="2021:05:05 10:00:00"))
    db.set_setting("work_dir", str(tmp_path / "work"))
    return root


@needs_ffmpeg
def test_live_photo_pair_uploads_as_one_motion_photo(db, fake, drive, tmp_path):
    env = Env(db, fake, drive)
    up = env.run()
    assert up.phase == "done", up.message
    names = sorted(i.filename for i in fake.items.values())
    assert names == ["IMG_0001.MP.jpg", "beach.jpg"]
    still, video = env.row("IMG_0001.HEIC"), env.row("IMG_0001.MOV")
    assert still["status"] == "done" and "motion_photo" in still["flags"] and not still["upload_path"]
    assert video["status"] == "skipped" and video["reason"] == "in_motion_photo"
    assert video["duplicate_of"] == still["id"]
    assert not list((tmp_path / "work" / "motion").glob("*"))  # the merged file is gone after upload
    from photomover import reports
    summ = reports.summary(db)
    assert summ["in_motion_photo"]["count"] == 1 and summ["wont_upload"]["count"] == 0
    assert reports.list_files(db, "wont")[1] == 0
    # running again uploads nothing more (the video never goes up on its own)
    env.run()
    assert len(fake.items) == 2


@needs_ffmpeg
def test_switch_off_uploads_photo_and_video_separately(db, fake, drive):
    db.set_setting("motion_photos", False)
    env = Env(db, fake, drive)
    env.run()
    assert sorted(i.filename for i in fake.items.values()) == ["IMG_0001.HEIC", "IMG_0001.MOV", "beach.jpg"]


@needs_ffmpeg
def test_pair_that_cannot_be_merged_goes_up_as_two_files(db, fake, drive):
    # a "video" without a picture track (not a real Live Photo clip)
    (drive / "2021 Trip" / "IMG_0001.MOV").write_bytes(fixtures.make_quicktime(320, 240, 2.0))
    env = Env(db, fake, drive)
    up = env.run()
    deadline = time.monotonic() + 30
    while len(fake.items) < 3 and time.monotonic() < deadline:  # the video is picked up in the same run
        time.sleep(0.2)
    assert up.phase == "done", up.message
    assert sorted(i.filename for i in fake.items.values()) == ["IMG_0001.HEIC", "IMG_0001.MOV", "beach.jpg"]
    assert "motion_failed" in env.row("IMG_0001.HEIC")["flags"]
