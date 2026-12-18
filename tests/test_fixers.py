"""Milestone 4: fixers with the real ffmpeg / exiftool (skipped when they're missing)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from photomover import config, fixers, fixtures
from photomover.db import now_iso

HAS_FFMPEG = bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe"))
HAS_EXIFTOOL = bool(shutil.which("exiftool"))
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg missing")
needs_exiftool = pytest.mark.skipif(not HAS_EXIFTOOL, reason="exiftool missing")


def make_video(path: Path, seconds: int = 6, ext_args=()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc=duration={seconds}:size=320x240:rate=25", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", *ext_args, str(path)], check=True)
    return path


def probe(path: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                       capture_output=True, check=True)
    return json.loads(r.stdout)


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def frow(path: Path, fid=1, capture="2016-01-01T12:00:00", precision="second", flags="", ext=None):
    return {"id": fid, "relpath": f"Videos/{path.name}", "size": path.stat().st_size, "duration": None,
            "capture_date": capture, "date_precision": precision, "flags": flags,
            "ext": ext or path.suffix.lower()}


SETTINGS = {"work_dir": "", "work_dir_max_gb": 40, "min_free_gb": 1, "reencode_quality": 50,
            "date_fix": "fix", "write_year_only_dates": True}


# ---------------------------------------------------------------- dates


def test_exif_datetime_precision():
    assert fixers.exif_datetime("2012-07-04T15:16:17", "second") == "2012:07:04 15:16:17"
    assert fixers.exif_datetime("2012-01-01T00:00:00", "year") == "2012:01:01 12:00:00"
    assert fixers.exif_datetime("2012-07-01T00:00:00", "month") == "2012:07:01 12:00:00"


def test_needs_date_fix_rules():
    r = {"capture_date": "2012-01-01T00:00:00", "flags": "date_from_folder", "date_precision": "year",
         "ext": ".jpg"}
    assert fixers.needs_date_fix(r, SETTINGS)
    assert not fixers.needs_date_fix(r, {**SETTINGS, "write_year_only_dates": False})
    assert not fixers.needs_date_fix(r, {**SETTINGS, "date_fix": "as_is"})
    assert not fixers.needs_date_fix({**r, "ext": ".gif"}, SETTINGS)
    assert not fixers.needs_date_fix({**r, "flags": "no_date", "capture_date": None}, SETTINGS)
    assert not fixers.needs_date_fix({**r, "flags": ""}, SETTINGS)  # exif date: nothing to fix


@needs_exiftool
def test_date_copy_photo_leaves_source_untouched(tmp_path):
    from PIL import Image

    src = tmp_path / "drive" / "scan.jpg"
    src.parent.mkdir()
    src.write_bytes(fixtures.make_jpeg(300, 300, (1, 2, 3)))
    before = (sha(src), src.stat().st_mtime)
    row = {"id": 7, "relpath": "x/scan.jpg", "size": src.stat().st_size, "capture_date": "2012-01-01T00:00:00",
           "date_precision": "year", "flags": "date_from_folder", "ext": ".jpg"}
    copy = Path(fixers.make_date_copy(row, str(src), SETTINGS))
    assert copy.exists() and config.work_dir_default() in copy.parents
    exif = Image.open(copy).getexif()
    assert exif.get(306) == "2012:01:01 12:00:00"
    assert exif.get_ifd(0x8769).get(36867) == "2012:01:01 12:00:00"  # DateTimeOriginal
    assert (sha(src), src.stat().st_mtime) == before


@needs_exiftool
@needs_ffmpeg
def test_date_copy_video(tmp_path):
    src = make_video(tmp_path / "drive" / "old.mov", 2)
    before = sha(src)
    row = {**frow(src), "flags": "date_from_folder", "capture_date": "2009-06-01T00:00:00",
           "date_precision": "month"}
    copy = Path(fixers.make_date_copy(row, str(src), SETTINGS))
    tags = json.loads(subprocess.run(["exiftool", "-j", "-api", "QuickTimeUTC=1", "-QuickTime:CreateDate",
                                      str(copy)], capture_output=True).stdout)[0]
    assert tags["CreateDate"].startswith("2009:06:01")
    assert sha(src) == before


def test_date_copy_needs_exiftool(tmp_path, monkeypatch):
    from photomover import media
    monkeypatch.setattr(media, "exiftool_path", lambda: None)
    src = tmp_path / "a.jpg"
    src.write_bytes(b"x")
    with pytest.raises(fixers.FixError, match="exiftool"):
        fixers.make_date_copy({"id": 1, "relpath": "a.jpg", "size": 1, "capture_date": "2010-01-01T00:00:00",
                               "date_precision": "day", "flags": "date_from_filename", "ext": ".jpg"},
                              str(src), SETTINGS)


# ---------------------------------------------------------------- big videos


@needs_ffmpeg
def test_split_plan_and_pieces(db, tmp_path, monkeypatch):
    src = make_video(tmp_path / "drive" / "Videos" / "long.mp4", 8)
    size = src.stat().st_size
    monkeypatch.setattr(fixers, "SPLIT_PLAN_BYTES", size // 3 + 1)
    monkeypatch.setattr(config, "MAX_VIDEO_BYTES", int(size * 0.6))
    with db.write() as c:
        sid = c.execute("INSERT INTO sources(volume_uuid, volume_name_at_add, root_relpath, added_at) "
                        "VALUES ('U','V','',?)", (now_iso(),)).lastrowid
        fid = c.execute("INSERT INTO files(source_id, relpath, dir_relpath, size, mtime, media_kind, ext, "
                        "status, reason, first_seen_at, capture_date) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (sid, "Videos/long.mp4", "Videos", size, 0, "video", ".mp4", "needs_fix",
                         "too_big_video", now_iso(), "2016-01-01T12:00:00")).lastrowid
    row = db.one("SELECT * FROM files WHERE id=?", (fid,))
    n = fixers.plan_parts(db, row, str(src), "split")
    assert n == 3
    parts = db.query("SELECT * FROM parts WHERE file_id=? ORDER BY part_index", (fid,))
    assert [p["part_index"] for p in parts] == [1, 2, 3] and parts[-1]["duration_s"] is None
    before = sha(src)
    total = 0.0
    for p in parts:
        out = Path(fixers.make_part(row, p, str(src), SETTINGS))
        info = probe(out)
        assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}
        assert out.stat().st_size <= config.MAX_VIDEO_BYTES
        total += float(info["format"]["duration"])
        ct = info["format"].get("tags", {}).get("creation_time", "")
        assert ct.startswith("2016-01-01"), ct
        fixers.remove_work_file(str(out), SETTINGS)
        assert not out.exists()
    assert total >= 7.5  # nothing lost (keyframe cuts may overlap slightly)
    assert sha(src) == before
    assert fixers.part_name("long.mp4", parts[1]) == "long (part 2 of 3).mp4"


@needs_ffmpeg
def test_piece_still_too_big_is_reported(db, tmp_path, monkeypatch):
    src = make_video(tmp_path / "v.mov", 4)
    monkeypatch.setattr(config, "MAX_VIDEO_BYTES", 1000)
    part = {"kind": "split", "part_index": 1, "part_count": 2, "start_s": 0.0, "duration_s": 2.0}
    with pytest.raises(fixers.FixError, match="still over"):
        fixers.make_part(frow(src), part, str(src), SETTINGS)
    assert not any(config.work_dir_default().rglob("*.mov"))  # failed output removed


@needs_ffmpeg
def test_reencode(tmp_path):
    src = make_video(tmp_path / "v.mov", 3)
    part = {"kind": "reencode", "part_index": 1, "part_count": 1, "start_s": 0.0, "duration_s": None}
    out = Path(fixers.make_part(frow(src), part, str(src), SETTINGS))
    info = probe(out)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v["codec_name"] in ("hevc", "h264")
    assert out.suffix == ".mp4" and fixers.part_name("v.mov", part) == "v (HEVC).mp4"


def test_plan_parts_without_ffmpeg(db, monkeypatch, tmp_path):
    monkeypatch.setattr(fixers, "ffmpeg_path", lambda: None)
    with pytest.raises(fixers.FixError, match="ffmpeg"):
        fixers.plan_parts(db, {"id": 1, "duration": 10, "size": 10}, str(tmp_path / "x.mov"), "split")


# ---------------------------------------------------------------- space guard & safety


def test_space_guard(tmp_path):
    s = {**SETTINGS, "work_dir_max_gb": 2}
    fixers.reserve_space(s, 10**9)
    with pytest.raises(fixers.NeedSpace, match="work folder"):
        fixers.reserve_space(s, int(1.5 * 10**9))  # 1 GB already reserved
    fixers.release_space(10**9)
    fixers.reserve_space(s, int(1.5 * 10**9))
    fixers.release_space(int(1.5 * 10**9))
    free = shutil.disk_usage(config.home_dir()).free
    with pytest.raises(fixers.NeedSpace, match="disk"):
        fixers.reserve_space({**SETTINGS, "work_dir_max_gb": 10**6, "min_free_gb": free // 10**9 + 10}, 1)


def test_remove_work_file_refuses_outside_work_dir(tmp_path):
    outside = tmp_path / "precious.jpg"
    outside.write_bytes(b"keep me")
    fixers.remove_work_file(str(outside), SETTINGS)
    assert outside.exists()
    (fixers.work_dir(SETTINGS) / "datefix").mkdir(exist_ok=True)
    inside = fixers.work_dir(SETTINGS) / "datefix" / "12_x.jpg"
    inside.write_bytes(b"x")
    fixers.remove_work_file(str(inside), SETTINGS)
    assert not inside.exists()
    # Something in the work folder that Photo Mover didn't name is left alone.
    other = fixers.work_dir(SETTINGS) / "notes.txt"
    other.write_bytes(b"x")
    fixers.remove_work_file(str(other), SETTINGS)
    assert other.exists()


@pytest.mark.parametrize("bad", ["/Volumes/Archive/work", "/volumes/Archive/work", "/VOLUMES", "/Volumes", "/"])
def test_work_dir_never_on_external_volume(bad):
    assert fixers.work_dir_problem(Path(bad)) is not None
    assert fixers.work_dir({"work_dir": bad}) == config.work_dir_default()


def test_custom_work_dir_gets_dedicated_subfolder(tmp_path):
    wd = fixers.work_dir({"work_dir": str(tmp_path / "mine")})
    assert wd == tmp_path / "mine" / fixers.WORK_SUBDIR


@pytest.mark.parametrize("choice", ["HOME", "PMHOME", "SRC_PARENT"])
def test_dangerous_work_dir_choices_never_delete_user_files(db, tmp_path, pm_home, choice):
    """Review finding: work_dir=~/PhotoMover or a folder holding photos used to be wiped by cleanup."""
    base = {"HOME": tmp_path, "PMHOME": pm_home, "SRC_PARENT": tmp_path / "photos"}[choice]
    precious = [base / "IMG_1.JPG", base / "datefix" / "IMG_2.JPG", base / "video" / "clip.mov",
                base / "sub" / "deep" / "1_old.jpg", pm_home / "client_secret.json"]
    for p in precious:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"precious")
    s = {**SETTINGS, "work_dir": str(base)}
    fixers.clean_orphans(db, s)
    for p in precious:
        fixers.remove_work_file(str(p), s)
    assert all(p.exists() for p in precious)
    assert fixers.work_dir(s).name == fixers.WORK_SUBDIR


def test_clean_orphans_skips_symlinks(db, tmp_path):
    wd = fixers.work_dir(SETTINGS)
    (wd / "video").mkdir(parents=True, exist_ok=True)
    target = tmp_path / "precious.mov"
    target.write_bytes(b"x")
    (wd / "video" / "5_split_1.mov").symlink_to(target)
    fixers.clean_orphans(db, SETTINGS)
    assert target.exists()


def test_clean_orphans(db):
    wd = fixers.work_dir(SETTINGS)
    (wd / "datefix").mkdir(parents=True, exist_ok=True)
    stray = wd / "datefix" / "77_old_copy.jpg"
    stray.write_bytes(b"x")
    assert fixers.clean_orphans(db, SETTINGS) == 1 and not stray.exists()


# ---------------------------------------------------------------- end to end: big video gets split & uploaded


@needs_ffmpeg
def test_uploader_splits_big_video_end_to_end(db, fake, tmp_path, monkeypatch):
    from photomover import auth as authm
    from photomover import uploader
    from photomover.fakeapi import sign_in_with_fake
    from photomover.photos_api import PhotosClient
    from photomover.quota import QuotaCounter
    from photomover.scanner import add_source, run_pipeline

    root = tmp_path / "Volumes" / "Archive" / "Photos"
    src = make_video(root / "Videos" / "wedding.mp4", 8)
    (root / "Videos" / "small.jpg").write_bytes(fixtures.make_jpeg(400, 400, (1, 1, 1), "2016:01:01 10:00:00"))
    size = src.stat().st_size
    monkeypatch.setattr(config, "MAX_VIDEO_BYTES", int(size * 0.6))
    monkeypatch.setattr(fixers, "SPLIT_PLAN_BYTES", size // 3 + 1)
    before = fixtures.snapshot_tree(root)
    r = add_source(db, str(root))
    run_pipeline(db, [r.source_id], keep_awake=False)
    f = db.one("SELECT * FROM files WHERE relpath='Videos/wedding.mp4'")
    assert (f["status"], f["reason"]) == ("needs_fix", "too_big_video")
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    client = PhotosClient(a.token_provider(), QuotaCounter(db))
    up = uploader.Uploader(db, client, a, keep_awake=False)
    up.start()
    up.join(120)
    assert up.phase == "done", up.message
    f = db.one("SELECT * FROM files WHERE relpath='Videos/wedding.mp4'")
    assert f["status"] == "done" and "fixed_via_derivatives" in f["flags"]
    parts = db.query("SELECT * FROM parts WHERE file_id=?", (f["id"],))
    assert len(parts) == 3 and all(p["status"] == "done" and p["media_item_id"] for p in parts)
    names = sorted(i.filename for i in fake.items.values())
    assert names == ["small.jpg", "wedding (part 1 of 3).mp4", "wedding (part 2 of 3).mp4",
                     "wedding (part 3 of 3).mp4"]
    # pieces landed in the folder's album, work folder emptied, drive untouched
    alb = {k: v["title"] for k, v in fake.albums.items()}
    assert {alb[i.album_id] for i in fake.items.values()} == {"Videos"}
    assert not any(p.is_file() for p in config.work_dir_default().rglob("*"))
    assert fixtures.snapshot_tree(root) == before
    client.close()


@needs_ffmpeg
def test_big_video_skip_setting(db, fake, tmp_path, monkeypatch):
    from photomover import auth as authm
    from photomover import uploader
    from photomover.fakeapi import sign_in_with_fake
    from photomover.photos_api import PhotosClient
    from photomover.quota import QuotaCounter
    from photomover.scanner import add_source, run_pipeline

    root = tmp_path / "Volumes" / "Archive" / "P"
    src = make_video(root / "big.mp4", 3)
    monkeypatch.setattr(config, "MAX_VIDEO_BYTES", src.stat().st_size // 2)
    r = add_source(db, str(root))
    run_pipeline(db, [r.source_id], keep_awake=False)
    db.set_setting("big_video_action", "skip")
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    up = uploader.Uploader(db, PhotosClient(a.token_provider(), QuotaCounter(db)), a, keep_awake=False)
    up.start()
    up.join(60)
    assert up.phase == "done" and fake.items == {}
    assert db.scalar("SELECT status FROM files") == "needs_fix"


@needs_ffmpeg
def test_big_video_pieces_are_prepared_ahead_and_reused(db, fake, tmp_path, monkeypatch):
    from photomover import auth as authm
    from photomover import uploader
    from photomover.fakeapi import sign_in_with_fake
    from photomover.photos_api import PhotosClient
    from photomover.quota import QuotaCounter
    from photomover.scanner import add_source, run_pipeline

    root = tmp_path / "Volumes" / "Archive" / "Photos"
    src = make_video(root / "Videos" / "wedding.mp4", 8)
    for i in range(3):
        (root / "Pics" / f"p{i}.jpg").parent.mkdir(parents=True, exist_ok=True)
        (root / "Pics" / f"p{i}.jpg").write_bytes(fixtures.make_jpeg(640, 480, (i, 1, 1), "2016:01:01 10:00:00"))
    size = src.stat().st_size
    monkeypatch.setattr(config, "MAX_VIDEO_BYTES", int(size * 0.6))
    monkeypatch.setattr(fixers, "SPLIT_PLAN_BYTES", size // 3 + 1)
    before = fixtures.snapshot_tree(root)
    r = add_source(db, str(root))
    run_pipeline(db, [r.source_id], keep_awake=False)
    calls = []
    real = fixers.make_part
    monkeypatch.setattr(fixers, "make_part", lambda *a, **k: calls.append(a[1]["part_index"]) or real(*a, **k))
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    client = PhotosClient(a.token_provider(), QuotaCounter(db))

    # Ahead of its turn: at most 2 pieces wait on disk, and the video itself isn't started yet.
    up = uploader.Uploader(db, client, a, keep_awake=False)
    up.settings = db.get_settings()
    assert up._prepare_one() and up._prepare_one()
    assert up.preparing and (up.preparing["video"], up.preparing["videos"]) == (1, 1)
    assert not up._prepare_one()
    f = db.one("SELECT * FROM files WHERE relpath='Videos/wedding.mp4'")
    assert f["status"] == "needs_fix"
    ready = db.query("SELECT * FROM parts WHERE file_id=? AND work_path IS NOT NULL", (f["id"],))
    assert [p["part_index"] for p in ready] == [1, 2] and calls == [1, 2]

    # A new run (as after a restart) reuses those pieces: each piece is made exactly once.
    up = uploader.Uploader(db, client, a, keep_awake=False)
    up.start()
    up.join(120)
    assert up.phase == "done", up.message
    assert sorted(calls) == [1, 2, 3]
    f = db.one("SELECT * FROM files WHERE relpath='Videos/wedding.mp4'")
    assert f["status"] == "done"
    assert sorted(i.filename for i in fake.items.values() if "wedding" in i.filename) == [
        "wedding (part 1 of 3).mp4", "wedding (part 2 of 3).mp4", "wedding (part 3 of 3).mp4"]
    assert not any(p.is_file() for p in config.work_dir_default().rglob("*"))
    assert fixtures.snapshot_tree(root) == before
    client.close()
