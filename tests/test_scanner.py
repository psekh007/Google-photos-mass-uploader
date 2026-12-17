from __future__ import annotations

import errno
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from photomover import config, fixtures, media, scanner
from photomover.scanner import add_source, run_pipeline

from .conftest import file_rows, flags_of

HAS_EXIFTOOL = media.exiftool_path() is not None


def _check_expectations(rows, exp):
    problems = []
    for rel, e in exp.items():
        r = rows.get(rel)
        if r is None:
            problems.append(f"{rel}: missing")
            continue
        fl = flags_of(r)
        if r["status"] != e.status:
            problems.append(f"{rel}: status {r['status']} != {e.status} ({r['last_error']})")
        if e.reason and r["reason"] != e.reason:
            problems.append(f"{rel}: reason {r['reason']} != {e.reason}")
        if not e.flags <= fl:
            problems.append(f"{rel}: missing flags {e.flags - fl}")
        if e.absent_flags & fl:
            problems.append(f"{rel}: unexpected flags {e.absent_flags & fl}")
    assert not problems, "\n".join(problems)


def _scan(db, root, **kw):
    r = add_source(db, str(root))
    assert r.ok, r.message
    summary = run_pipeline(db, [r.source_id], keep_awake=False, **kw)
    return r.source_id, summary


@pytest.mark.parametrize("use_exiftool", [
    pytest.param(True, marks=pytest.mark.skipif(not HAS_EXIFTOOL, reason="exiftool missing")), False])
def test_full_pipeline_expectations(db, drive, use_exiftool):
    root, exp = drive
    before = fixtures.snapshot_tree(root)
    sid, summary = _scan(db, root, use_exiftool=use_exiftool)
    assert not summary["errors"] and not summary["not_connected"]
    rows = file_rows(db, sid)
    _check_expectations(rows, exp)
    for hidden in fixtures.HIDDEN_RELPATHS:
        assert hidden not in rows
    assert fixtures.snapshot_tree(root) == before, "SAFETY: source files were modified"
    # duplicate points at its keeper
    dup = rows["2019 Iceland/IMG_0001 copy.JPG"]
    assert dup["duplicate_of"] == rows["2019 Iceland/IMG_0001.JPG"]["id"]
    # big video was analysed but never hashed (no size twin)
    assert rows["Videos/huge.mov"]["hash"] is None
    # same-size, same head/tail but different content: fingerprinted, distinct
    a, b = rows["SameSize/a.jpg"], rows["SameSize/b.jpg"]
    assert a["partial_hash"] == b["partial_hash"] and a["hash"] != b["hash"]
    # dates and dims recorded
    assert rows["2019 Iceland/IMG_0001.JPG"]["capture_date"] == "2019-07-04T12:34:56"
    assert (rows["2019 Iceland/IMG_0001.JPG"]["width"], rows["2019 Iceland/IMG_0001.JPG"]["height"]) == (400, 300)
    assert rows["Videos/clip.mp4"]["duration"] == pytest.approx(4.0, abs=0.1)
    assert rows["Family/2012/07/scan002.jpg"]["capture_date"] == "2012-07-01T00:00:00"


def test_rescan_is_incremental_and_stable(db, drive):
    root, exp = drive
    sid, _ = _scan(db, root)
    snap1 = {k: (v["status"], v["reason"], v["flags"], v["hash"]) for k, v in file_rows(db, sid).items()}
    s2 = run_pipeline(db, [sid], keep_awake=False)
    st = s2["sources"][sid]["scan"]
    assert st["new"] == 0 and st["changed"] == 0 and st["missing"] == 0
    assert s2["sources"][sid]["analyze"]["analyzed"] == 0
    snap2 = {k: (v["status"], v["reason"], v["flags"], v["hash"]) for k, v in file_rows(db, sid).items()}
    assert snap1 == snap2


def test_changed_new_and_missing_files(db, drive):
    root, _ = drive
    sid, _ = _scan(db, root)
    # modify: becomes too small now
    (root / "Undated/random.png").write_bytes(fixtures.make_png(50, 50))
    os.utime(root / "Undated/random.png", (time.time() + 10, time.time() + 10))
    (root / "New").mkdir()
    (root / "New/new.jpg").write_bytes(fixtures.make_jpeg(300, 300, exif_date="2021:01:01 00:00:00"))
    (root / "Misc/notes.txt").unlink()
    s = run_pipeline(db, [sid], keep_awake=False)["sources"][sid]["scan"]
    assert (s["new"], s["changed"], s["missing"]) == (1, 1, 1)
    rows = file_rows(db, sid)
    assert rows["Undated/random.png"]["reason"] == "too_small"
    assert rows["New/new.jpg"]["status"] == "ready"
    assert rows["Misc/notes.txt"]["missing"] == 1
    # file comes back
    (root / "Misc/notes.txt").write_bytes(b"hello")
    run_pipeline(db, [sid], keep_awake=False)
    assert file_rows(db, sid)["Misc/notes.txt"]["missing"] == 0


def test_changed_after_upload_is_flagged_not_reset(db, drive):
    root, _ = drive
    sid, _ = _scan(db, root)
    with db.write() as c:
        c.execute("UPDATE files SET status='done', media_item_id='m' WHERE relpath='Videos/clip.mp4'")
    p = root / "Videos/clip.mp4"
    p.write_bytes(p.read_bytes() + b"x")
    run_pipeline(db, [sid], keep_awake=False)
    r = file_rows(db, sid)["Videos/clip.mp4"]
    assert r["status"] == "done" and "changed_since_upload" in flags_of(r)
    run_pipeline(db, [sid], keep_awake=False)  # idempotent flag
    assert file_rows(db, sid)["Videos/clip.mp4"]["flags"].count("changed_since_upload") == 1
    assert any(e["kind"] == "changed_after_upload" for e in db.recent_events())


def test_uploaded_copy_becomes_duplicate_keeper(db, drive):
    root, _ = drive
    sid, _ = _scan(db, root)
    with db.write() as c:
        c.execute("UPDATE files SET status='done' WHERE relpath='Videos/dup_clip.mp4'")
    scanner.finalize(db, [sid])
    rows = file_rows(db, sid)
    assert rows["Videos/clip.mp4"]["status"] == "duplicate"
    assert rows["Videos/clip.mp4"]["duplicate_of"] == rows["Videos/dup_clip.mp4"]["id"]


def test_unreadable_files_and_retry(db, drive, monkeypatch):
    root, _ = drive
    real = media.probe_read

    def flaky(path, nbytes=65536):
        if "IMG_0002.JPG" in path:
            raise OSError(errno.EIO, "Input/output error")
        return real(path, nbytes)

    monkeypatch.setattr(media, "probe_read", flaky)
    sid, _ = _scan(db, root)
    r = file_rows(db, sid)["2019 Iceland/IMG_0002.JPG"]
    assert (r["status"], r["reason"]) == ("skipped", "unreadable") and "Input/output" in r["last_error"]
    monkeypatch.setattr(media, "probe_read", real)
    run_pipeline(db, [sid], keep_awake=False)  # unreadable files are retried on every scan
    assert file_rows(db, sid)["2019 Iceland/IMG_0002.JPG"]["status"] == "ready"


def test_hash_read_error_marks_unreadable(db, drive, monkeypatch):
    root, _ = drive
    real = scanner.partial_hash

    def bad(path, size):
        if path.endswith("a.jpg"):
            raise OSError(errno.EIO, "Input/output error")
        return real(path, size)

    monkeypatch.setattr(scanner, "partial_hash", bad)
    sid, _ = _scan(db, root)
    assert file_rows(db, sid)["SameSize/a.jpg"]["reason"] == "unreadable"


def test_drive_health_warning_for_scattered_errors(db, tmp_path, monkeypatch):
    root = tmp_path / "bad"
    root.mkdir()
    n = config.UNREADABLE_WARNING_THRESHOLD + 2
    for i in range(2 * n):
        (root / f"p{i:03d}.jpg").write_bytes(fixtures.make_jpeg(300, 300, (i % 255, 1, 1)))
    real = media.probe_read

    def every_other(path, nbytes=65536):
        if int(Path(path).stem[1:]) % 2:
            raise OSError(errno.EIO, "Input/output error")
        return real(path, nbytes)

    monkeypatch.setattr(media, "probe_read", every_other)
    sid, summary = _scan(db, root)
    assert db.scalar("SELECT COUNT(*) FROM files WHERE reason='unreadable'") == n
    assert summary["finalize"].get("health_warnings") == [sid]
    assert any(e["kind"] == "drive_health" for e in db.recent_events())


def test_error_streak_stops_scan_without_damage(db, tmp_path, monkeypatch):
    """A drive that drops off the bus (but /Volumes/X still exists) must not get every file
    marked unreadable: the scan stops and a rescan later continues normally."""
    root = tmp_path / "flaky"
    root.mkdir()
    for i in range(40):
        (root / f"p{i:03d}.jpg").write_bytes(fixtures.make_jpeg(300, 300, (i, 2, 2)))

    def eio(path, nbytes=65536):
        raise OSError(errno.EIO, "Input/output error")

    r = add_source(db, str(root))
    real = media.probe_read
    monkeypatch.setattr(media, "probe_read", eio)
    with pytest.raises(scanner.DriveDisconnected, match="in a row"):
        run_pipeline(db, [r.source_id], keep_awake=False)
    assert db.scalar("SELECT COUNT(*) FROM files WHERE reason='unreadable'") == 0
    monkeypatch.setattr(media, "probe_read", real)
    run_pipeline(db, [r.source_id], keep_awake=False)
    assert db.scalar("SELECT COUNT(*) FROM files WHERE status IN ('ready','duplicate')") == 40
    assert db.scalar("SELECT COUNT(*) FROM files WHERE reason='unreadable'") == 0


def test_failed_folder_listing_does_not_mark_missing(db, drive, monkeypatch):
    root, _ = drive
    sid, _ = _scan(db, root)
    real = os.scandir

    def scandir(path):
        if str(path).endswith("Family"):
            raise OSError(errno.EIO, "Input/output error")
        return real(path)

    monkeypatch.setattr(scanner.os, "scandir", scandir)
    s = run_pipeline(db, [sid], keep_awake=False)
    assert s["sources"][sid]["scan"]["missing"] == 0
    assert db.scalar("SELECT COUNT(*) FROM files WHERE missing=1") == 0


def test_fat_dst_shift_is_not_a_change(db, tmp_path):
    root = tmp_path / "fat"
    root.mkdir()
    p = root / "a.jpg"
    p.write_bytes(fixtures.make_jpeg(300, 300, exif_date="2019:01:01 00:00:00"))
    r = add_source(db, str(root))
    with db.write() as c:
        c.execute("UPDATE sources SET fs_type='msdos'")
    run_pipeline(db, [r.source_id], keep_awake=False)
    st = p.stat()
    os.utime(p, (st.st_atime, st.st_mtime + 3600))
    s = run_pipeline(db, [r.source_id], keep_awake=False)["sources"][r.source_id]["scan"]
    assert s["changed"] == 0 and s["unchanged"] == 1
    with db.write() as c:
        c.execute("UPDATE sources SET fs_type='apfs'")
    os.utime(p, (st.st_atime, st.st_mtime + 7200))
    s = run_pipeline(db, [r.source_id], keep_awake=False)["sources"][r.source_id]["scan"]
    assert s["changed"] == 1


def test_cross_drive_duplicate_with_other_drive_unplugged(db, tmp_path):
    """Drive A scanned, then unplugged; drive B has a copy of one of A's files."""
    img = fixtures.make_jpeg(300, 300, exif_date="2019:01:01 00:00:00")
    other = fixtures.make_jpeg(320, 320, exif_date="2019:01:02 00:00:00")
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir()
    b.mkdir()
    (a / "x.jpg").write_bytes(img)
    (a / "y.jpg").write_bytes(other)  # makes a's sizes non-unique? no: different size
    (b / "copy.jpg").write_bytes(img)
    ra = add_source(db, str(a))
    run_pipeline(db, [ra.source_id], keep_awake=False)
    a.rename(tmp_path / "A-unplugged")
    rb = add_source(db, str(b))
    run_pipeline(db, [rb.source_id], keep_awake=False)
    # B's file now has a partial hash; when A returns, A's file is fingerprinted too.
    (tmp_path / "A-unplugged").rename(a)
    run_pipeline(db, None, keep_awake=False)
    rows = {r["relpath"]: r["status"] for r in db.query("SELECT relpath, status FROM files")}
    assert sorted([rows["x.jpg"], rows["copy.jpg"]]) == ["duplicate", "ready"]


def test_folder_date_ignores_whole_drive_name(db, tmp_path, monkeypatch):
    """A drive named 'Backup 2019' must not date every undated file 2019."""
    from photomover import scanner as sc

    root = tmp_path / "Backup 2019"
    (root / "misc").mkdir(parents=True)
    (root / "misc/a.png").write_bytes(fixtures.make_png(300, 300))
    r = add_source(db, str(root))
    with db.write() as c:  # simulate: the source is the whole volume
        c.execute("UPDATE sources SET root_relpath='' WHERE id=?", (r.source_id,))
    assert sc._root_name(db, r.source_id) == ""
    with db.write() as c:
        c.execute("UPDATE sources SET root_relpath='Photos/2012 Trip' WHERE id=?", (r.source_id,))
    assert sc._root_name(db, r.source_id) == "2012 Trip"


def test_reclassify_after_settings_change(db, drive):
    root, _ = drive
    sid, _ = _scan(db, root)
    analyzed_before = db.scalar("SELECT COUNT(*) FROM files WHERE analyzed_at IS NOT NULL")
    db.set_setting("min_dimension", 0)
    db.set_setting("use_mtime_fallback", True)
    res = scanner.reclassify(db)
    rows = file_rows(db, sid)
    assert rows["Misc/tiny.png"]["status"] == "ready"
    assert rows["Undated/random.png"]["date_source"] == "mtime"
    assert rows["2019 Iceland/IMG_0001 copy.JPG"]["status"] == "duplicate"
    assert "has_sidecar" in flags_of(rows["2019 Iceland/IMG_0002.JPG"])
    assert res["changed"] >= 2
    # nothing was queued for re-reading from the drive
    assert db.scalar("SELECT COUNT(*) FROM files WHERE analyzed_at IS NOT NULL") == analyzed_before
    db.set_setting("min_dimension", 256)
    db.set_setting("use_mtime_fallback", False)
    scanner.reclassify(db)
    rows = file_rows(db, sid)
    assert rows["Misc/tiny.png"]["reason"] == "too_small"
    assert "no_date" in flags_of(rows["Undated/random.png"])


def test_tcc_denial_reported(db, drive, monkeypatch):
    root, _ = drive

    def eperm(path, nbytes=65536):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(media, "probe_read", eperm)
    sid, summary = _scan(db, root)
    assert summary["errors"] and "Privacy & Security" in summary["errors"][0]


def test_exclusions(db, drive):
    root, _ = drive
    sid, _ = _scan(db, root)
    scanner.set_exclusions(db, sid, ["Misc", "Videos/", ""])
    rows = file_rows(db, sid)
    assert rows["Misc/tiny.png"]["is_excluded"] == 1
    assert rows["Videos/clip.mp4"]["is_excluded"] == 1
    assert rows["Undated/random.png"]["is_excluded"] == 0
    # Prefix-safe: "Misc" must not exclude "Miscellaneous"
    (root / "Miscellaneous").mkdir()
    (root / "Miscellaneous/x.jpg").write_bytes(fixtures.make_jpeg(300, 300, (1, 1, 1)))
    run_pipeline(db, [sid], keep_awake=False)
    rows = file_rows(db, sid)
    assert rows["Miscellaneous/x.jpg"]["is_excluded"] == 0
    assert rows["Misc/tiny.png"]["is_excluded"] == 1  # still excluded after rescan
    scanner.set_exclusions(db, sid, [])
    assert file_rows(db, sid)["Misc/tiny.png"]["is_excluded"] == 0


def test_excluding_keeper_promotes_duplicate(db, tmp_path):
    root = tmp_path / "d"
    (root / "A").mkdir(parents=True)
    (root / "B").mkdir()
    img = fixtures.make_jpeg(300, 300, exif_date="2019:01:01 00:00:00")
    (root / "A/x.jpg").write_bytes(img)
    (root / "B/x.jpg").write_bytes(img)
    sid, _ = _scan(db, root)
    rows = file_rows(db, sid)
    assert rows["A/x.jpg"]["status"] == "ready" and rows["B/x.jpg"]["status"] == "duplicate"
    scanner.set_exclusions(db, sid, ["A"])
    scanner.finalize(db, [sid])
    assert file_rows(db, sid)["B/x.jpg"]["status"] == "ready"


def test_duplicates_across_sources(db, tmp_path):
    img = fixtures.make_jpeg(300, 300, exif_date="2019:01:01 00:00:00")
    a, b = tmp_path / "one", tmp_path / "two"
    a.mkdir()
    b.mkdir()
    (a / "x.jpg").write_bytes(img)
    (b / "x.jpg").write_bytes(img)
    assert add_source(db, str(a)).ok and add_source(db, str(b)).ok
    run_pipeline(db, None, keep_awake=False)
    statuses = sorted(r["status"] for r in db.query("SELECT status FROM files"))
    assert statuses == ["duplicate", "ready"]


def test_hash_all_setting(db, drive):
    root, _ = drive
    db.set_setting("hash_all_files", True)
    sid, _ = _scan(db, root)
    unhashed = db.scalar("SELECT COUNT(*) FROM files WHERE status='ready' AND hash IS NULL")
    assert unhashed == 0


def test_mtime_setting(db, tmp_path):
    root = tmp_path / "m"
    root.mkdir()
    (root / "x.png").write_bytes(fixtures.make_png(300, 300))
    db.set_setting("use_mtime_fallback", True)
    sid, _ = _scan(db, root)
    r = file_rows(db, sid)["x.png"]
    assert r["date_source"] == "mtime" and "date_from_mtime" in flags_of(r)


class CountingCancel(threading.Event):
    """Cancels after N checks: deterministic mid-run stop."""

    def __init__(self, after: int) -> None:
        super().__init__()
        self.after = after
        self.calls = 0

    def is_set(self) -> bool:
        self.calls += 1
        return self.calls > self.after


@pytest.mark.parametrize("after", [1, 3, 8, 15, 30])
def test_cancel_then_resume_gives_same_result(db, drive, tmp_path, after):
    root, exp = drive
    r = add_source(db, str(root))
    with pytest.raises(scanner.Cancelled):
        run_pipeline(db, [r.source_id], cancel=CountingCancel(after), keep_awake=False)
    run_pipeline(db, [r.source_id], keep_awake=False)
    _check_expectations(file_rows(db, r.source_id), exp)


def test_cancelled_walk_never_marks_missing(db, drive):
    root, _ = drive
    sid, _ = _scan(db, root)
    with pytest.raises(scanner.Cancelled):
        run_pipeline(db, [sid], cancel=CountingCancel(2), keep_awake=False)
    assert db.scalar("SELECT COUNT(*) FROM files WHERE missing=1") == 0


def test_drive_disconnect_mid_scan(db, drive, monkeypatch):
    root, _ = drive
    sid, _ = _scan(db, root)
    real = os.scandir
    calls = {"n": 0}
    moved = root.with_name("drive-unplugged")

    def scandir(path):
        calls["n"] += 1
        if calls["n"] == 3:
            root.rename(moved)  # the drive disappears
        return real(path)

    monkeypatch.setattr(scanner.os, "scandir", scandir)
    with pytest.raises(scanner.DriveDisconnected):
        scanner.fast_scan(db, sid, root)
    monkeypatch.setattr(scanner.os, "scandir", real)
    assert db.scalar("SELECT COUNT(*) FROM files WHERE missing=1") == 0
    # drive returns -> scan continues normally
    moved.rename(root)
    s = run_pipeline(db, [sid], keep_awake=False)
    assert s["sources"][sid]["scan"]["missing"] == 0


def test_drive_not_connected(db, drive):
    root, _ = drive
    sid, _ = _scan(db, root)
    shutil.move(str(root), str(root) + "-away")
    s = run_pipeline(db, [sid], keep_awake=False)
    assert s["not_connected"] and not s["sources"]
    assert db.scalar("SELECT COUNT(*) FROM files WHERE missing=1") == 0
    st = scanner.source_status(db)[0]
    assert st["connected"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="posix")
def test_symlinks_and_bad_names(db, tmp_path):
    root = tmp_path / "s"
    root.mkdir()
    (root / "real.jpg").write_bytes(fixtures.make_jpeg(300, 300))
    os.symlink(root / "real.jpg", root / "link.jpg")
    os.symlink(root, root / "loop")
    bad = os.fsencode(str(root)) + b"/bad\xff\xfename.jpg"
    try:
        with open(bad, "wb") as fh:
            fh.write(b"x" * 10)
    except OSError:
        pytest.skip("filesystem rejects non-UTF-8 names (like macOS APFS)")
    sid, summary = _scan(db, root)
    rows = file_rows(db, sid)
    assert "link.jpg" not in rows and not any(k.startswith("loop") for k in rows)
    badrows = [r for k, r in rows.items() if k.startswith("bad")]
    assert len(badrows) == 1 and badrows[0]["reason"] == "unreadable"
    assert rows["real.jpg"]["status"] == "ready"


def test_unreadable_subfolder_is_reported_not_fatal(db, drive, monkeypatch):
    root, _ = drive
    real = os.scandir

    def scandir(path):
        if str(path).endswith("Misc"):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(path)

    monkeypatch.setattr(scanner.os, "scandir", scandir)
    sid, summary = _scan(db, root)
    assert summary["sources"][sid]["scan"]["dir_errors"] == 1
    assert any(e["kind"] == "scan_dir_error" for e in db.recent_events())


# ----- add_source -------------------------------------------------------------

def test_add_source_validation(db, tmp_path, pm_home):
    d = tmp_path / "Photos Folder"
    (d / "sub").mkdir(parents=True)
    assert not add_source(db, "relative/path").ok
    assert not add_source(db, str(tmp_path / "nope")).ok
    f = tmp_path / "file.txt"
    f.write_text("x")
    assert not add_source(db, str(f)).ok
    r1 = add_source(db, f"'{d}'")  # pasted with quotes
    assert r1.ok
    r2 = add_source(db, str(d).replace(" ", "\\ "))  # pasted from Terminal
    assert r2.ok and r2.source_id == r1.source_id and "Already" in r2.message
    assert not add_source(db, str(d / "sub")).ok  # nested inside existing source
    assert not add_source(db, str(tmp_path)).ok  # contains existing source
    assert not add_source(db, str(pm_home)).ok  # our own data folder
    scanner.remove_source(db, r1.source_id)
    assert add_source(db, str(d / "sub")).ok  # allowed once the parent was removed


def test_progress_snapshot_fields(db, drive):
    root, _ = drive
    p = scanner.Progress()
    r = add_source(db, str(root))
    run_pipeline(db, [r.source_id], progress=p, keep_awake=False)
    snap = p.snapshot()
    assert snap["phase"] == "idle" and isinstance(snap["errors"], list)


def test_scale_many_files(db, tmp_path):
    """5,000 files across 50 folders: batching keeps it fast and correct."""
    root = tmp_path / "many"
    img = fixtures.make_jpeg(300, 300, exif_date="2019:01:01 00:00:00")
    for d in range(50):
        sub = root / f"folder {d:02d}"
        sub.mkdir(parents=True)
        for i in range(100):
            (sub / f"IMG_{i:04d}.jpg").write_bytes(img[:-2] + bytes([d, i]) + img[-2:])
    t0 = time.time()
    sid, _ = _scan(db, root, use_exiftool=False)
    elapsed = time.time() - t0
    assert db.scalar("SELECT COUNT(*) FROM files WHERE status='ready'") == 5000
    assert elapsed < 120
    t0 = time.time()
    run_pipeline(db, [sid], keep_awake=False)
    assert time.time() - t0 < 30  # rescan of unchanged files is quick
