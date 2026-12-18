from __future__ import annotations

import errno
import plistlib
import subprocess
from pathlib import Path

import pytest

from photomover import mac

# Shapes taken from real `diskutil info -plist` output on macOS 14/15.
APFS = {
    "VolumeName": "Archive", "MountPoint": "/Volumes/Archive", "FilesystemType": "apfs",
    "FilesystemName": "APFS", "VolumeUUID": "3c1e9f2a-0000-4b5c-8d9e-112233445566",
    "DiskUUID": "AAAA0000-1111-2222-3333-444455556666", "WritableVolume": True, "Internal": False,
    "TotalSize": 2000398934016, "APFSContainerFree": 1000000000000, "RemovableMedia": False,
}
EXFAT = {
    "VolumeName": "PHOTOS", "MountPoint": "/Volumes/PHOTOS", "FilesystemType": "exfat",
    "FilesystemName": "ExFAT", "VolumeUUID": "0E239BC6-F960-3107-89CF-1C97F78BB46B",
    "WritableVolume": True, "Internal": False, "TotalSize": 2000398934016, "FreeSpace": 12345,
}
NTFS_NO_UUID = {
    "VolumeName": "WinDrive", "MountPoint": "/Volumes/WinDrive", "FilesystemType": "ntfs",
    "FilesystemName": "Windows NT Filesystem (NTFS)", "WritableVolume": False, "Internal": False,
    "TotalSize": 1000204886016,
}


def test_parse_plist_roundtrip():
    assert mac.parse_diskutil_plist(plistlib.dumps(APFS))["VolumeName"] == "Archive"
    with pytest.raises(ValueError):
        mac.parse_diskutil_plist(b"not a plist")
    with pytest.raises(ValueError):
        mac.parse_diskutil_plist(plistlib.dumps(["list"]))


def test_volume_info_apfs():
    v = mac.volume_info_from_diskutil(APFS, "/Volumes/Archive")
    assert v.uuid == APFS["VolumeUUID"].upper() and v.uuid_kind == "volume_uuid"
    assert v.fs_type == "apfs" and not v.read_only and v.internal is False


def test_volume_info_exfat():
    v = mac.volume_info_from_diskutil(EXFAT, "/Volumes/PHOTOS")
    assert v.uuid_kind == "volume_uuid" and v.fs_type == "exfat"


def test_volume_info_ntfs_fallback_is_stable():
    v1 = mac.volume_info_from_diskutil(NTFS_NO_UUID, "/Volumes/WinDrive")
    v2 = mac.volume_info_from_diskutil(dict(NTFS_NO_UUID, MountPoint="/Volumes/WinDrive 1"), "/Volumes/WinDrive 1")
    assert v1.uuid == v2.uuid and v1.uuid.startswith("FALLBACK-") and v1.uuid_kind == "fallback"
    assert v1.read_only


def test_volume_info_disk_uuid_only():
    info = dict(NTFS_NO_UUID, DiskUUID="abcd-ef")
    assert mac.volume_info_from_diskutil(info, "/x").uuid == "ABCD-EF"


def _fake_run(responses):
    def run(args, timeout=30):
        key = tuple(args[:3])
        if args[0] == "diskutil":
            info = responses.get(args[-1])
            if info is None:
                return subprocess.CompletedProcess(args, 1, b"", b"Could not find disk")
            return subprocess.CompletedProcess(args, 0, plistlib.dumps(info), b"")
        raise AssertionError(f"unexpected command {key}")
    return run


def test_diskutil_info_via_runner(monkeypatch):
    monkeypatch.setattr(mac.shutil, "which", lambda n: "/usr/sbin/" + n)
    monkeypatch.setattr(mac, "run_cmd", _fake_run({"/Volumes/Archive": APFS}))
    assert mac.diskutil_info("/Volumes/Archive")["VolumeName"] == "Archive"
    assert mac.diskutil_info("/Volumes/Nope") is None


def test_diskutil_timeout_handled(monkeypatch):
    monkeypatch.setattr(mac.shutil, "which", lambda n: "/usr/sbin/" + n)

    def boom(args, timeout=30):
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(mac, "run_cmd", boom)
    assert mac.diskutil_info("/Volumes/X") is None


def test_locate_volume_after_rename(tmp_path, monkeypatch):
    """Drive renamed from Archive to Archive2: still found by UUID."""
    vols = tmp_path / "Volumes"
    (vols / "Archive2").mkdir(parents=True)
    (vols / "Other").mkdir()
    infos = {
        str(vols / "Archive2"): dict(APFS, VolumeName="Archive2", MountPoint=str(vols / "Archive2")),
        str(vols / "Other"): dict(EXFAT, MountPoint=str(vols / "Other")),
    }
    monkeypatch.setattr(mac, "IS_MAC", True)
    monkeypatch.setattr(mac, "find_mount_point", lambda p: Path(p))
    monkeypatch.setattr(mac, "diskutil_info", lambda m: infos.get(str(m)))
    v = mac.locate_volume(APFS["VolumeUUID"].upper(), last_mount_point=str(vols / "Archive"))
    assert v is not None and v.mount_point.endswith("Archive2")
    assert mac.locate_volume("NOT-THERE", None) is None


def test_candidate_mounts_skips_hidden(tmp_path):
    vols = tmp_path / "Volumes"
    (vols / ".timemachine").mkdir(parents=True)
    (vols / "Data").mkdir()
    assert [p.name for p in mac.candidate_mounts()] == ["Data"]


def test_fallback_identity_on_linux(tmp_path):
    v = mac.volume_for_path(tmp_path)
    assert v.uuid_kind in ("fallback", "volume_uuid")
    assert mac.find_mount_point(tmp_path).exists()


def test_check_readable_variants(tmp_path, monkeypatch):
    assert mac.check_readable(tmp_path)[0]
    ok, msg = mac.check_readable(tmp_path / "missing")
    assert not ok and "not found" in msg

    def eperm(path):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(mac.os, "scandir", eperm)
    ok, msg = mac.check_readable(tmp_path)
    assert not ok and "Privacy & Security" in msg

    def eio(path):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(mac.os, "scandir", eio)
    ok, msg = mac.check_readable(tmp_path)
    assert not ok and "failing or disconnected" in msg


def test_is_tcc_denial():
    assert mac.is_tcc_denial(PermissionError(errno.EPERM, "x"))
    assert not mac.is_tcc_denial(PermissionError(errno.EACCES, "x"))
    assert not mac.is_tcc_denial(ValueError())


def test_choose_folders(monkeypatch):
    monkeypatch.setattr(mac.shutil, "which", lambda n: "/usr/bin/osascript")
    monkeypatch.setattr(mac, "run_cmd", lambda a, timeout=30: subprocess.CompletedProcess(
        a, 0, b"/Volumes/A/Photos/\n/Volumes/A/Video clips/\n", b""))
    assert mac.choose_folders() == (["/Volumes/A/Photos/", "/Volumes/A/Video clips/"], None)
    monkeypatch.setattr(mac, "run_cmd", lambda a, timeout=30: subprocess.CompletedProcess(
        a, 1, b"", b"execution error: User canceled. (-128)"))
    assert mac.choose_folders() == ([], None)
    monkeypatch.setattr(mac, "run_cmd", lambda a, timeout=30: subprocess.CompletedProcess(
        a, 1, b"", b"some other failure"))
    paths, err = mac.choose_folders()
    assert paths == [] and "failed" in err


def test_choose_folders_off_mac(monkeypatch):
    monkeypatch.setattr(mac.shutil, "which", lambda n: None)
    paths, err = mac.choose_folders()
    assert paths == [] and "only available on macOS" in err


def test_keep_awake_noop_without_caffeinate(monkeypatch):
    monkeypatch.setattr(mac.shutil, "which", lambda n: None)
    k = mac.KeepAwake()
    assert k.start() is False and not k.active
    k.stop()


def test_keep_awake_runs_process(monkeypatch, tmp_path):
    script = tmp_path / "caffeinate"
    script.write_text("#!/bin/sh\nsleep 30\n")
    script.chmod(0o755)
    monkeypatch.setattr(mac.shutil, "which", lambda n: str(script))
    k = mac.KeepAwake()
    assert k.start() and k.active
    k.stop()
    assert not k.active


def test_notify_escapes(monkeypatch):
    seen = []
    monkeypatch.setattr(mac.shutil, "which", lambda n: "/usr/bin/osascript")
    monkeypatch.setattr(mac, "run_cmd", lambda a, timeout=30: seen.append(a) or subprocess.CompletedProcess(a, 0, b"", b""))
    mac.notify('Title "x"', 'He said "hi" \\ bye')
    assert '\\"hi\\"' in seen[0][2]


def test_power_status(monkeypatch):
    monkeypatch.setattr(mac.shutil, "which", lambda n: "/usr/bin/pmset")

    def run(a, timeout=30):
        if a == ["pmset", "-g", "batt"]:
            return subprocess.CompletedProcess(a, 0, b"Now drawing from 'Battery Power'\n", b"")
        return subprocess.CompletedProcess(a, 0, b" lowpowermode         1\n disksleep 10\n", b"")

    monkeypatch.setattr(mac, "run_cmd", run)
    assert mac.power_status() == {"on_battery": True, "low_power_mode": True}


def test_fallback_drive_id_survives_a_changed_device_number(tmp_path, monkeypatch):
    """WSL test: after a WSL update restarted the VM, /mnt/c and /mnt/d got new device numbers,
    the path-based drive id changed and both folders showed as 'Plug in your drive'."""
    from photomover import mac

    old = mac._fallback_volume_info(tmp_path).uuid
    real_stat = mac.os.stat

    class St:
        def __init__(self, st):
            self.st_dev = st.st_dev + 1000
            self.st_mode = st.st_mode

    monkeypatch.setattr(mac.os, "stat", lambda p, *a, **k: St(real_stat(p, *a, **k)))
    assert mac._fallback_volume_info(tmp_path).uuid != old  # the hash really changed
    vi = mac.locate_volume(old, str(tmp_path))
    assert vi is not None and vi.uuid == old
    assert mac.locate_volume("REAL-MAC-UUID", str(tmp_path / "gone")) is None
