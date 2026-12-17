"""Second review: scale, messy data and UI-state findings."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from photomover import scanner
from photomover.fixtures import make_jpeg

ROOT = Path(__file__).resolve().parent.parent


def test_folder_deleted_during_scan_does_not_abort(db, tmp_path):
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    (root / "A").mkdir(parents=True)
    (root / "B").mkdir()
    for i in range(15):
        (root / "A" / f"a{i}.jpg").write_bytes(make_jpeg(300, 300, color=(i, 2, 3)))
    for i in range(5):
        (root / "B" / f"b{i}.jpg").write_bytes(make_jpeg(300, 300, color=(i, 9, 3)))
    r = scanner.add_source(db, str(root))
    scanner.fast_scan(db, r.source_id, root)
    shutil.rmtree(root / "A")  # user tidies up while the scan runs
    scanner.analyze(db, r.source_id, root)  # used to raise DriveDisconnected
    rows = {x["relpath"]: x for x in db.query("SELECT relpath, status, reason, missing FROM files")}
    assert all(rows[f"B/b{i}.jpg"]["status"] == "ready" for i in range(5))
    assert all(rows[f"A/a{i}.jpg"]["missing"] == 1 for i in range(15))
    assert not any(x["reason"] == "unreadable" for x in rows.values())


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_quit_by_signal_shuts_down_cleanly(tmp_path, sig):
    """Closing the Terminal window (SIGHUP) or `kill` (SIGTERM) used to skip the clean shutdown."""
    home = tmp_path / "home"
    env = dict(os.environ, PHOTOMOVER_HOME=str(home),
               PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    p = subprocess.Popen([sys.executable, "-m", "photomover", "ui", "--no-browser"], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=str(ROOT))
    try:
        end = time.monotonic() + 60
        while time.monotonic() < end and not (home / "running.flag").exists():
            time.sleep(0.2)
        assert (home / "running.flag").exists()
        time.sleep(1.5)
        p.send_signal(getattr(signal, sig))
        out, _ = p.communicate(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
    text = out.decode(errors="replace")
    assert not (home / "running.flag").exists(), text
    assert list((home / "backups").glob("*exit*")), text
    assert "Progress is saved" in text


def test_old_backups_are_compressed_and_restorable(db, pm_home):
    from photomover import config
    from photomover import db as dbm
    db.set_setting("min_dimension", 77)
    for i in range(4):
        db.backup(f"t{i}")
        time.sleep(0.01)
    files = dbm.list_backups()
    assert len(files) == 4
    assert files[-1].suffix == ".sqlite3"
    assert all(f.suffix == ".gz" for f in files[:-1])
    # Corrupt the ledger and lose the plain backup: restore from a compressed one.
    db.close()
    files[-1].unlink()
    config.db_path().write_bytes(b"garbage" * 1000)
    for sfx in ("-wal", "-shm"):
        Path(str(config.db_path()) + sfx).unlink(missing_ok=True)
    new, msg = dbm.open_or_recover()
    assert msg and "Restored" in msg
    assert new.get_settings()["min_dimension"] == 77
    new.close()


def test_unopenable_folder_keeps_result_from_going_green(db, tmp_path, monkeypatch):
    from photomover import verify
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    (root / "Good").mkdir(parents=True)
    (root / "Locked").mkdir()
    (root / "Good" / "a.jpg").write_bytes(make_jpeg(300, 300))
    (root / "Locked" / "b.jpg").write_bytes(make_jpeg(300, 300, color=(1, 2, 3)))
    real = os.scandir

    def scandir(p):
        if str(p).endswith("Locked"):
            raise PermissionError(13, "Permission denied")
        return real(p)

    monkeypatch.setattr(scanner.os, "scandir", scandir)
    r = scanner.add_source(db, str(root))
    scanner.run_pipeline(db, [r.source_id], keep_awake=False)
    with db.write() as c:
        c.execute("UPDATE files SET status='verified', media_item_id='m' WHERE status='ready'")
    s = verify.final_summary(db)
    assert s["state"] == "red" and "Locked" in s["message"], s
    monkeypatch.setattr(scanner.os, "scandir", real)
    scanner.run_pipeline(db, [r.source_id], keep_awake=False)
    assert verify.final_summary(db)["unlisted_folders"] == []


def test_messy_names_and_photo_library(db, tmp_path):
    root = tmp_path / "Volumes" / "Archive" / "Photos"
    lib = root / "Old Mac.photoslibrary"
    for sub in ("originals/0", "resources/derivatives/0", "resources/renders/0"):
        (lib / sub).mkdir(parents=True)
        (lib / sub / "ABCD.jpeg").write_bytes(make_jpeg(400, 300, color=(len(sub) * 10, 1, 1)))
    (root / "LR Catalog Previews.lrdata" / "0").mkdir(parents=True)
    (root / "LR Catalog Previews.lrdata" / "0" / "p.jpg").write_bytes(make_jpeg(400, 300, color=(9, 9, 9)))
    (root / "trailing space.jpg ").write_bytes(make_jpeg(400, 300, color=(50, 120, 5)))
    (root / "line\nbreak.jpg").write_bytes(make_jpeg(400, 300, color=(200, 5, 90)))
    (root / ".hidden.jpg").write_bytes(make_jpeg(400, 300, color=(7, 5, 5)))
    r = scanner.add_source(db, str(root))
    scanner.run_pipeline(db, [r.source_id], keep_awake=False)
    rows = {x["relpath"]: x for x in db.query("SELECT relpath, status, reason FROM files")}
    assert set(rows) == {"Old Mac.photoslibrary/originals/0/ABCD.jpeg", "trailing space.jpg ",
                         "line\nbreak.jpg"}, set(rows)
    assert all(x["status"] == "ready" for x in rows.values()), {k: tuple(v) for k, v in rows.items()}
    ev = " ".join(e["message"] for e in db.query("SELECT message FROM events"))
    assert ".hidden.jpg" in ev and "photo library" in ev


def test_newline_names_do_not_disable_exiftool():
    from photomover import media

    class Broken(media.MetadataReader):
        pass

    calls = []

    class FakeET:
        def read(self, paths):
            calls.append(list(paths))
            assert not any("\n" in p for p in paths)
            return [{"ImageWidth": 300, "ImageHeight": 300} for _ in paths]

        def close(self):
            pass

    r = media.MetadataReader(use_exiftool=False)
    r.exiftool = FakeET()
    items = [(f"/x/{i}{chr(10) if i % 7 == 0 else ''}.jpg", ".jpg", "photo") for i in range(64)]
    out = r.read_many(items)
    assert len(out) == 64 and r.exiftool_failures == 0 and len(calls) == 1
