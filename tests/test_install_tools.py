"""The launcher's helper-tool installer must never block Photo Mover."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from photomover import fixers, media

SCRIPT = Path(__file__).resolve().parent.parent / "photomover" / "scripts" / "install_tools.sh"


def test_script_syntax():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_version_matches_app_lookup():
    text = SCRIPT.read_text()
    ver = re.search(r'EXIF_VER="([^"]+)"', text).group(1)
    assert media.EXIFTOOL_DIR == f"Image-ExifTool-{ver}"
    launcher = (SCRIPT.parent.parent.parent / "Photo Mover.command").read_text()
    assert f"$TOOLS_DIR/{media.EXIFTOOL_DIR}" in launcher
    assert "install_tools.sh" in launcher
    for sha in re.findall(r'_SHA="([^"]*)"', text):
        assert re.fullmatch(r"[0-9a-f]{64}", sha)


def test_offline_install_fails_softly(tmp_path):
    env = dict(os.environ, PM_TOOLS_FORCE="1", PM_TOOLS_ANY_OS="1",
               HTTPS_PROXY="http://127.0.0.1:9", https_proxy="http://127.0.0.1:9",
               HTTP_PROXY="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9")
    r = subprocess.run(["bash", str(SCRIPT), str(tmp_path / "tools"), str(tmp_path / "log")],
                       env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0
    assert "no internet" in r.stdout
    assert r.stdout.count("\n") <= 2  # one short note, not one per download
    assert not (tmp_path / "tools" / media.EXIFTOOL_DIR).exists()
    assert list((tmp_path / "tools" / "bin").iterdir()) == []
    assert not list((tmp_path / "tools").glob(".install*"))   # temp folder and lock cleaned up


def test_second_installer_waits_its_turn(tmp_path):
    lock = tmp_path / "tools" / ".install.lock"
    lock.mkdir(parents=True)
    env = dict(os.environ, PM_TOOLS_FORCE="1", PM_TOOLS_ANY_OS="1", HTTPS_PROXY="http://127.0.0.1:9")
    r = subprocess.run(["bash", str(SCRIPT), str(tmp_path / "tools"), str(tmp_path / "log")],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout == ""
    assert lock.exists()  # not ours to remove
    assert "another install is running" in (tmp_path / "log").read_text()


def test_app_finds_tools_in_own_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOTOMOVER_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(media.shutil, "which", lambda name: None)
    monkeypatch.setattr(media.os, "access",
                        lambda p, m: str(p).startswith(str(tmp_path)) and os.path.exists(p))
    assert media.exiftool_path() is None and fixers.ffmpeg_path() is None
    (tmp_path / "tools" / "bin").mkdir(parents=True)
    (tmp_path / "tools" / media.EXIFTOOL_DIR).mkdir()
    for p in (tmp_path / "tools" / "bin" / "ffmpeg", tmp_path / "tools" / "bin" / "ffprobe",
              tmp_path / "tools" / media.EXIFTOOL_DIR / "exiftool"):
        p.write_text("#!/bin/sh\n")
        p.chmod(0o755)
    assert media.exiftool_path() == str(tmp_path / "tools" / media.EXIFTOOL_DIR / "exiftool")
    assert fixers.ffmpeg_path() == str(tmp_path / "tools" / "bin" / "ffmpeg")
    assert media.ffprobe_path() == str(tmp_path / "tools" / "bin" / "ffprobe")


def test_memory_keyring_only_when_asked(monkeypatch):
    from photomover import auth
    store = auth.SecretStore("photomover-test")
    monkeypatch.setenv("PHOTOMOVER_MEMORY_KEYRING", "1")
    monkeypatch.setattr(auth.sys, "platform", "linux")
    store.set("cid", "tok")
    assert store.get("cid") == "tok" and "memory only" in auth.keychain_backend_name()
    store.delete("cid")
    assert store.get("cid") is None
    monkeypatch.setattr(auth.sys, "platform", "darwin")   # never on a Mac
    assert not auth.memory_keyring_enabled()


def test_open_url_uses_windows_browser_in_wsl(monkeypatch):
    from photomover import mac
    calls = []

    class R:
        returncode = 0

    monkeypatch.setattr(mac, "is_wsl", lambda: True)
    monkeypatch.setattr(mac.subprocess, "run", lambda args, **kw: calls.append(args) or R())
    assert mac.open_url("http://127.0.0.1:1/?t=abc_-1")
    assert calls[0][:4] == ["cmd.exe", "/c", "start", ""] and calls[0][4].endswith("?t=abc_-1")


def test_windows_paths_convert_for_wsl():
    from photomover import mac
    assert mac.windows_to_wsl_path(r'"C:\Users\me\Pictures\photo test"') == "/mnt/c/Users/me/Pictures/photo test"
    assert mac.windows_to_wsl_path("D:\\") == "/mnt/d/"
    assert mac.windows_to_wsl_path("/mnt/c/x") == "/mnt/c/x"


def test_video_without_status_counts_as_present():
    from photomover import photos_api

    class C(photos_api.PhotosClient):
        def __init__(self):
            self.ep = {"photos": "x"}

        def _json(self, *a, **k):
            return {"mediaItemResults": [
                {"mediaItem": {"id": "a", "mediaMetadata": {"video": {"fps": 30}}}},
                {"mediaItem": {"id": "b", "mediaMetadata": {"video": {"status": "PROCESSING"}}}},
                {"mediaItem": {"id": "c", "mediaMetadata": {"video": {"status": "READY"}}}}]}

    r = C().batch_get(["a", "b", "c"])
    assert [(x.processed, x.state) for x in r] == [(True, "READY"), (False, "PROCESSING"), (True, "READY")]


def test_mac_test_kit_is_built_and_refuses_to_run_off_a_mac(tmp_path):
    import zipfile

    from photomover import mactest

    import subprocess
    import sys

    if sys.platform != "darwin":
        assert mactest.main(str(tmp_path / "out"), None) == 2  # only on a Mac
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, str(root / "macapp" / "build_app.py")], check=True, capture_output=True)
    names = zipfile.ZipFile(root / "dist" / "Photo-Mover-Mac-test-kit.zip").namelist()
    assert "Photo Mover Mac test/Run Mac Test.command" in names
    assert "Photo Mover Mac test/READ ME - Mac test.txt" in names
    assert any(n.endswith("Photo Mover.app/Contents/MacOS/PhotoMover") for n in names)
