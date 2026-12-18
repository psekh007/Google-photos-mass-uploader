"""macOS integration: volume identity, permissions, keep-awake, folder picker.

Every function degrades gracefully off macOS (Linux CI / tests) so the rest of the
app can be exercised anywhere. External commands go through `run_cmd`, which tests
replace to simulate macOS output.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import plistlib
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("photomover.mac")

IS_MAC = sys.platform == "darwin"


class CmdRunner(Protocol):
    def __call__(self, args: list[str], timeout: float = 30) -> subprocess.CompletedProcess[bytes]: ...


def _default_run(args: list[str], timeout: float = 30) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, capture_output=True, timeout=timeout, check=False)


run_cmd: CmdRunner = _default_run


def is_wsl() -> bool:
    """Linux inside Windows (only used for testing on a Windows PC)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        return "microsoft" in Path("/proc/version").read_text(errors="replace").lower()
    except OSError:
        return False


def open_url(url: str) -> bool:
    """Open a link in the person's browser. True if a browser was started."""
    import webbrowser

    if is_wsl():
        # The Windows browser; Linux openers (xdg-open/gio) have no browser inside WSL. Run from a
        # Windows folder so cmd.exe does not complain about a Linux working directory.
        cwd = "/mnt/c" if os.path.isdir("/mnt/c") else None
        for args in (["cmd.exe", "/c", "start", "", url], ["wslview", url]):
            try:
                r = subprocess.run(args, capture_output=True, timeout=20, check=False, cwd=cwd)
                if r.returncode == 0:
                    return True
                log.warning("%s could not open the browser (exit %s)", args[0], r.returncode)
            except (OSError, subprocess.SubprocessError) as e:
                log.warning("%s could not open the browser: %s", args[0], e)
        return False
    try:
        if webbrowser.open(url):
            return True
    except Exception as e:
        log.warning("Could not open the browser automatically: %s", e)
    if sys.platform == "darwin":
        try:
            return subprocess.run(["open", url], capture_output=True, timeout=10, check=False).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return False


def volumes_root() -> Path:
    return Path(os.environ.get("PHOTOMOVER_VOLUMES_ROOT", "/Volumes"))


# --------------------------------------------------------------------------- volume identity


@dataclass
class VolumeInfo:
    uuid: str  # stable identifier (VolumeUUID, DiskUUID, or a documented fallback)
    name: str
    mount_point: str
    fs_type: str  # e.g. apfs, hfs, exfat, ntfs, msdos
    uuid_kind: str  # "volume_uuid" | "disk_uuid" | "fallback"
    read_only: bool = False
    total_bytes: int | None = None
    free_bytes: int | None = None
    internal: bool | None = None


def canonical_path(path: Path) -> Path:
    """The path with the exact letter case stored on disk.

    macOS volumes are usually case-insensitive, so '/Volumes/Drive/photos' opens the folder
    'Photos' but realpath() keeps the typed case. F_GETPATH asks the kernel for the real name.
    """
    import fcntl

    getpath = getattr(fcntl, "F_GETPATH", None)
    if getpath is None:
        return path
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return path
    try:
        raw = fcntl.fcntl(fd, getpath, bytes(1024))
        real = os.fsdecode(raw.split(b"\0", 1)[0])
        return Path(real) if real else path
    except OSError:
        return path
    finally:
        os.close(fd)


def find_mount_point(path: Path) -> Path:
    """Walk up from `path` to the mount point containing it."""
    p = Path(os.path.abspath(path))
    while not os.path.ismount(p):
        parent = p.parent
        if parent == p:
            break
        p = parent
    return p


def parse_diskutil_plist(data: bytes) -> dict[str, Any]:
    try:
        obj = plistlib.loads(data)
    except Exception as e:  # plistlib raises several exception types
        raise ValueError(f"diskutil returned unreadable output: {e}") from e
    if not isinstance(obj, dict):
        raise ValueError("diskutil returned unexpected output")
    return obj


def diskutil_info(mount: str) -> dict[str, Any] | None:
    if not shutil.which("diskutil"):
        return None
    try:
        r = run_cmd(["diskutil", "info", "-plist", mount], timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("diskutil failed for %s: %s", mount, e)
        return None
    if r.returncode != 0:
        log.warning("diskutil info %s exited %s: %s", mount, r.returncode, r.stderr[:300])
        return None
    try:
        return parse_diskutil_plist(r.stdout)
    except ValueError as e:
        log.warning("%s", e)
        return None


def volume_info_from_diskutil(info: dict[str, Any], mount: str) -> VolumeInfo:
    name = str(info.get("VolumeName") or Path(mount).name or "Untitled")
    fs = str(info.get("FilesystemType") or info.get("FilesystemName") or "unknown").lower()
    vu = info.get("VolumeUUID")
    du = info.get("DiskUUID")
    if vu:
        uuid, kind = str(vu).upper(), "volume_uuid"
    elif du:
        uuid, kind = str(du).upper(), "disk_uuid"
    else:
        # Some exFAT/FAT/NTFS volumes have no UUID. Build a stable fingerprint from
        # properties that survive remounts (name + size + filesystem).
        basis = f"{name}|{info.get('TotalSize') or info.get('Size')}|{fs}"
        uuid, kind = "FALLBACK-" + hashlib.sha256(basis.encode()).hexdigest()[:24].upper(), "fallback"
    writable = info.get("WritableVolume")
    return VolumeInfo(
        uuid=uuid,
        name=name,
        mount_point=str(info.get("MountPoint") or mount),
        fs_type=fs,
        uuid_kind=kind,
        read_only=(writable is False),
        total_bytes=_int_or_none(info.get("TotalSize") or info.get("Size")),
        free_bytes=_int_or_none(info.get("APFSContainerFree") or info.get("FreeSpace")),
        internal=info.get("Internal") if isinstance(info.get("Internal"), bool) else None,
    )


def _int_or_none(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _fallback_volume_info(mount: Path) -> VolumeInfo:
    """Non-macOS (or diskutil failure): identify by device id + path. Used in tests/Linux."""
    try:
        st = os.stat(mount)
        dev = st.st_dev
    except OSError:
        dev = 0
    basis = f"{mount}|{dev}"
    try:
        usage = shutil.disk_usage(mount)
        total, free = usage.total, usage.free
    except OSError:
        total = free = None
    return VolumeInfo(
        uuid="PATH-" + hashlib.sha256(basis.encode()).hexdigest()[:24].upper(),
        name=mount.name or str(mount),
        mount_point=str(mount),
        fs_type="unknown",
        uuid_kind="fallback",
        total_bytes=total,
        free_bytes=free,
    )


def volume_for_path(path: Path) -> VolumeInfo:
    mount = find_mount_point(path)
    info = diskutil_info(str(mount)) if IS_MAC or os.environ.get("PHOTOMOVER_FAKE_MAC") else None
    if info:
        return volume_info_from_diskutil(info, str(mount))
    return _fallback_volume_info(mount)


def candidate_mounts() -> list[Path]:
    root = volumes_root()
    out: list[Path] = []
    try:
        for e in os.scandir(root):
            if e.name.startswith("."):
                continue
            try:
                if e.is_dir(follow_symlinks=False) or e.is_symlink():
                    out.append(Path(e.path))
            except OSError:
                continue
    except OSError:
        pass
    return out


def locate_volume(uuid: str, last_mount_point: str | None = None) -> VolumeInfo | None:
    """Find the currently mounted volume with this UUID (handles renames/remounts)."""
    tried: set[str] = set()
    candidates: list[Path] = []
    if last_mount_point:
        candidates.append(Path(last_mount_point))
    candidates.extend(candidate_mounts())
    for m in candidates:
        key = str(m)
        if key in tried:
            continue
        tried.add(key)
        try:
            if not m.exists():
                continue
        except OSError:
            continue
        try:
            vi = volume_for_path(m)
        except Exception:
            log.exception("Could not identify volume at %s", m)
            continue
        if vi.uuid == uuid:
            return vi
    # Non-mac fallback identifiers (Linux / WSL test mode) hash the path and its device number.
    # The device number changes when the system restarts its mounts (a WSL update restarted the
    # VM and /mnt/c, /mnt/d came back with new numbers), so the same folder at the same path is
    # the same drive here. Each file is still checked (size and date) before it is uploaded.
    if uuid.startswith("PATH-") and last_mount_point and Path(last_mount_point).exists():
        vi = _fallback_volume_info(Path(last_mount_point))
        if vi.uuid != uuid:
            log.info("Drive at %s: device number changed since it was added; same path, same drive",
                     last_mount_point)
            vi.uuid = uuid
        return vi
    return None


# --------------------------------------------------------------------------- permissions

PERMISSION_HELP = (
    "macOS is blocking access to this drive. Open System Settings > Privacy & Security > "
    "Files and Folders, find the app you launched Photo Mover from (usually Terminal), and turn on "
    "'Removable Volumes'. If it is not listed, add Terminal under Privacy & Security > Full Disk "
    "Access. Then quit Terminal completely (Cmd+Q) and start Photo Mover again."
)


def is_tcc_denial(exc: BaseException) -> bool:
    """macOS privacy (TCC) denials surface as EPERM 'Operation not permitted'."""
    return isinstance(exc, OSError) and exc.errno == errno.EPERM


def check_readable(path: Path) -> tuple[bool, str]:
    """Can we list this folder? Returns (ok, human message)."""
    try:
        with os.scandir(path) as it:
            next(it, None)
        return True, "ok"
    except FileNotFoundError:
        return False, f"Folder not found: {path}. Is the drive connected?"
    except PermissionError as e:
        if is_tcc_denial(e):
            return False, PERMISSION_HELP
        return False, f"Permission denied reading {path}: {e.strerror}. " + PERMISSION_HELP
    except OSError as e:
        return False, f"Could not read {path}: {e.strerror or e}. The drive may be failing or disconnected."


# --------------------------------------------------------------------------- keep awake


class KeepAwake:
    """Runs `caffeinate -dims -w <pid>` while active. No permanent changes; dies with us."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None

    @property
    def active(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> bool:
        if self.active:
            return True
        exe = shutil.which("caffeinate")
        if not exe:
            return False
        try:
            self._proc = subprocess.Popen(
                [exe, "-dims", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            log.info("caffeinate started (pid %s)", self._proc.pid)
            return True
        except OSError as e:
            log.warning("Could not start caffeinate: %s", e)
            return False

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            log.info("caffeinate stopped")
        self._proc = None


# --------------------------------------------------------------------------- folder picker


def choose_folders() -> tuple[list[str], str | None]:
    """Native multi-select folder picker via osascript. Returns (paths, error)."""
    if is_wsl():
        return _choose_folder_windows()
    if not shutil.which("osascript"):
        return [], "The native folder picker is only available on macOS. Type the folder path instead."
    script = (
        # Bring the dialog to the front; otherwise it often opens hidden behind the browser.
        "activate\n"
        'set theFolders to choose folder with prompt "Choose photo folders on your external drive" '
        'default location (POSIX file "/Volumes") with multiple selections allowed\n'
        'set out to ""\n'
        "repeat with f in theFolders\n"
        "set out to out & POSIX path of f & linefeed\n"
        "end repeat\n"
        "return out"
    )
    try:
        r = run_cmd(["osascript", "-e", script], timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], f"Folder picker failed: {e}"
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace")
        if "-128" in err:  # user cancelled
            return [], None
        return [], f"Folder picker failed: {err.strip()[:300]}"
    paths = [p for p in r.stdout.decode("utf-8", "replace").splitlines() if p.strip()]
    return paths, None


def _choose_folder_windows() -> tuple[list[str], str | None]:
    """Test mode on a Windows PC: the Windows folder window, converted to a /mnt/... path."""
    ps = ("Add-Type -AssemblyName System.Windows.Forms; "
          "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
          "$d.Description = 'Choose the folder with your photos'; "
          "$w = New-Object System.Windows.Forms.Form -Property @{TopMost=$true}; "
          "if ($d.ShowDialog($w) -eq 'OK') { [Console]::Out.Write($d.SelectedPath) }")
    try:
        r = run_cmd(["powershell.exe", "-NoProfile", "-STA", "-Command", ps], timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], f"Folder window failed: {e}. Type the folder path instead."
    win = r.stdout.decode("utf-8", "replace").strip()
    if r.returncode != 0:
        return [], "Folder window failed: " + r.stderr.decode("utf-8", "replace").strip()[:300]
    if not win:
        return [], None  # cancelled
    return [windows_to_wsl_path(win)], None


def windows_to_wsl_path(p: str) -> str:
    """'C:\\Users\\me\\Pictures' (or with quotes, as Explorer's 'Copy as path' gives) -> '/mnt/c/Users/me/Pictures'."""
    p = p.strip().strip('"').strip()
    if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        rest = p[2:].replace("\\", "/").lstrip("/")
        return f"/mnt/{p[0].lower()}/" + rest
    return p


def notify(title: str, message: str) -> None:
    """macOS notification (best effort)."""
    if not shutil.which("osascript"):
        return
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')
    try:
        run_cmd(["osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}"'], timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def power_status() -> dict[str, Any]:
    """Battery / Low Power Mode (best effort, macOS only)."""
    out: dict[str, Any] = {"on_battery": None, "low_power_mode": None}
    if not shutil.which("pmset"):
        return out
    try:
        r = run_cmd(["pmset", "-g", "batt"], timeout=10)
        txt = r.stdout.decode("utf-8", "replace")
        out["on_battery"] = "Battery Power" in txt
        r2 = run_cmd(["pmset", "-g"], timeout=10)
        for line in r2.stdout.decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "lowpowermode":
                out["low_power_mode"] = parts[1] == "1"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return out


def parse_wifi_signal(text: str) -> int | None:
    """dBm of the current Wi-Fi network from `system_profiler SPAirPortDataType` output."""
    cur = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Current Network Information:"):
            cur = True
            continue
        if cur and s.startswith("Signal / Noise:"):
            try:
                return int(s.split(":", 1)[1].split("dBm")[0].strip())
            except ValueError:
                return None
    return None


def wifi_status() -> dict[str, Any]:
    """Wi-Fi signal (best effort; system_profiler is slow, so callers should cache)."""
    out: dict[str, Any] = {"signal_dbm": None, "connected": None}
    if not shutil.which("system_profiler"):
        return out
    try:
        r = run_cmd(["system_profiler", "SPAirPortDataType"], timeout=20)
        txt = r.stdout.decode("utf-8", "replace")
        out["connected"] = "Current Network Information:" in txt
        out["signal_dbm"] = parse_wifi_signal(txt)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return out


def lid_closed() -> bool | None:
    """True if the MacBook lid is closed (clamshell), None if unknown."""
    if not shutil.which("ioreg"):
        return None
    try:
        r = run_cmd(["ioreg", "-r", "-k", "AppleClamshellState", "-d", "1"], timeout=10)
        txt = r.stdout.decode("utf-8", "replace")
        if '"AppleClamshellState" = Yes' in txt:
            return True
        if '"AppleClamshellState" = No' in txt:
            return False
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def pmset_value(key: str) -> str | None:
    """Current value of a pmset setting for the active power source (e.g. disksleep)."""
    if not shutil.which("pmset"):
        return None
    try:
        r = run_cmd(["pmset", "-g"], timeout=10)
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == key:
                return parts[1]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def pmset_admin(key: str, value: str) -> tuple[bool, str]:
    """Change a pmset setting with the standard macOS admin-password prompt (optional feature)."""
    if not (key.isalnum() and value.isdigit()):
        return False, "invalid pmset arguments"
    if not shutil.which("osascript"):
        return False, "not on macOS"
    script = f'do shell script "/usr/bin/pmset -a {key} {value}" with administrator privileges'
    try:
        r = run_cmd(["osascript", "-e", script], timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or b"").decode("utf-8", "replace").strip()[:200] or "cancelled"
    return True, ""


# ---------------------------------------------------------------- start at login (Photo Mover.app)
LOGIN_AGENT_LABEL = "app.photomover.resume"


def login_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LOGIN_AGENT_LABEL}.plist"


def sync_login_agent(enabled: bool, app_path: str | None) -> str:
    """Make "continue after a restart" work: at login, start Photo Mover in the background, but
    only if an upload was interrupted (the app then continues by itself). Returns a status line.

    Only for the real app in a stable place: an app run from a disk image, Downloads quarantine
    ("App Translocation") or a USB drive would leave a login item pointing nowhere."""
    import plistlib

    p = login_agent_path()
    exe = Path(app_path or "") / "Contents" / "MacOS" / "PhotoMover"
    stable = bool(app_path) and "/AppTranslocation/" not in str(app_path) and not str(app_path).startswith("/Volumes/")
    if not enabled or not stable or not exe.exists():
        if p.exists():
            p.unlink(missing_ok=True)
            log.info("Removed the login item")
        if enabled and app_path and not stable:
            return "Move Photo Mover into the Applications folder so it can continue after a restart."
        return "off"
    plist = {
        "Label": LOGIN_AGENT_LABEL,
        "ProgramArguments": [str(exe), "--login"],
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    }
    data = plistlib.dumps(plist)
    try:
        if not p.exists() or p.read_bytes() != data:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(p)
            log.info("Login item installed: Photo Mover continues after a restart if it was moving photos")
    except OSError as e:
        log.warning("Could not install the login item: %s", e)
        return f"could not install the login item: {e}"
    return "on"
