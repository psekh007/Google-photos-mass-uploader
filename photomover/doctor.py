"""Built-in troubleshooting: environment checks, self-test and diagnostic bundles.

Every check returns a plain-English result and, when something is wrong, exactly
what to do about it. Nothing here modifies the source drive.
"""

from __future__ import annotations

import datetime as dt
import importlib
import json
import logging
import platform
import shutil
import socket
import sqlite3
import sys
import time
import traceback
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import config, logsetup, mac, media

log = logging.getLogger("photomover.doctor")

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""


def _safe(name: str, fn: Any) -> Check:
    try:
        return fn()
    except Exception as e:  # a broken check must never crash the doctor
        log.exception("Doctor check %s crashed", name)
        return Check(name, FAIL, f"check crashed: {type(e).__name__}: {e}",
                     "Send the diagnostics bundle (see below) for help.")


def check_python() -> Check:
    v = sys.version_info
    detail = f"Python {platform.python_version()} ({platform.machine()}, {sys.platform})"
    if v < (3, 12):
        return Check("Python", FAIL, detail, "Start Photo Mover with the 'Photo Mover.command' launcher, "
                     "which installs the right Python automatically.")
    return Check("Python", OK, detail)


def check_platform() -> Check:
    if sys.platform != "darwin":
        return Check("macOS", WARN, f"Running on {platform.platform()}, not macOS",
                     "Fine for testing; Mac-specific features (drive UUIDs, keep-awake, picker) are simulated.")
    ver = platform.mac_ver()[0]
    arch = platform.machine()
    try:
        major = int(ver.split(".")[0])
    except ValueError:
        major = 0
    detail = f"macOS {ver} on {arch}"
    if major and major < 12:
        return Check("macOS", WARN, detail, "macOS 12 or newer is recommended.")
    return Check("macOS", OK, detail)


def check_dependencies() -> Check:
    missing, versions = [], []
    for mod, label in (("fastapi", "fastapi"), ("uvicorn", "uvicorn"), ("PIL", "Pillow"),
                       ("pillow_heif", "pillow-heif"), ("blake3", "blake3")):
        try:
            m = importlib.import_module(mod)
            versions.append(f"{label} {getattr(m, '__version__', '?')}")
        except Exception as e:
            missing.append(f"{label} ({type(e).__name__}: {e})")
    if missing:
        hard = [m for m in missing if not m.startswith(("pillow-heif", "blake3"))]
        return Check("Python packages", FAIL if hard else WARN,
                     "Missing: " + "; ".join(missing),
                     "Run the launcher again (it re-installs packages), or in Terminal: "
                     "cd to the Photo Mover folder and run: uv sync")
    return Check("Python packages", OK, ", ".join(versions))


def check_hash() -> Check:
    from .scanner import HASH_ALGO

    if HASH_ALGO == "blake3":
        return Check("Hashing", OK, "BLAKE3 (fast)")
    return Check("Hashing", WARN, "BLAKE3 unavailable, using SHA-256 (slower but correct)")


def check_heic() -> Check:
    try:
        import pillow_heif  # noqa: F401

        return Check("HEIC support", OK, "pillow-heif available")
    except Exception as e:
        return Check("HEIC support", WARN, f"pillow-heif not available ({e})",
                     "HEIC details will be read by exiftool instead; install exiftool (see below).")


def check_exiftool() -> Check:
    exe = media.exiftool_path()
    if not exe:
        return Check("exiftool", WARN, "Not installed. Photo dates still work for JPEG/HEIC/PNG and MOV/MP4, "
                     "but RAW files and some videos will lack dimensions/dates.",
                     "Quit Photo Mover and start it again with 'Photo Mover.command' while the Mac is online: it installs this automatically (details in ~/PhotoMover/logs/launcher.log).")
    et = media.ExifTool(exe)
    ver = et.version()
    if not ver:
        return Check("exiftool", FAIL, f"Found at {exe} but it would not run.",
                     "Delete the folder ~/PhotoMover/tools and start Photo Mover again to reinstall it.")
    # Real round trip on a generated JPEG in our own folder (never the drive).
    from .fixtures import make_jpeg

    tmp = config.home_dir() / "doctor-probe.jpg"
    try:
        tmp.write_bytes(make_jpeg(320, 240, exif_date="2020:01:02 03:04:05"))
        rec = et.read([str(tmp)])[0]
        m = media.meta_from_exiftool_record(rec)
        if (m.width, m.height) != (320, 240) or not m.capture_date:
            return Check("exiftool", FAIL, f"exiftool {ver} returned unexpected data: {rec}",
                         "Delete the folder ~/PhotoMover/tools and start Photo Mover again to reinstall it.")
    finally:
        et.close()
        tmp.unlink(missing_ok=True)
    return Check("exiftool", OK, f"exiftool {ver} at {exe} (tested OK)")


def check_ffmpeg() -> Check:
    ff = media.ffprobe_path()
    mpeg = media.find_tool("ffmpeg")
    if not ff or not mpeg:
        return Check("ffmpeg / ffprobe", WARN,
                     "Not installed. Needed only to split videos over 10 GB.",
                     "Quit Photo Mover and start it again with 'Photo Mover.command' while the Mac is online: it installs this automatically (details in ~/PhotoMover/logs/launcher.log).")
    return Check("ffmpeg / ffprobe", OK, f"{mpeg}, {ff}")


def check_data_dir() -> Check:
    home = config.home_dir()
    try:
        config.ensure_dirs()
        probe = home / ".write-test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as e:
        return Check("Data folder", FAIL, f"Cannot write to {home}: {e}",
                     "Make sure your home folder is writable, or set PHOTOMOVER_HOME to another folder.")
    usage = shutil.disk_usage(home)
    free_gb = usage.free / 1e9
    detail = f"{home} ({free_gb:.0f} GB free on the Mac's disk)"
    if free_gb < 5:
        return Check("Data folder", FAIL, detail, "Free up space on the Mac: at least 5 GB is needed.")
    if free_gb < 25:
        return Check("Data folder", WARN, detail,
                     "Under 25 GB free: fine for scanning, but splitting big videos later needs more room.")
    return Check("Data folder", OK, detail)


def check_sqlite() -> Check:
    tmp = config.home_dir() / "doctor-wal-test.sqlite3"
    try:
        c = sqlite3.connect(tmp)
        mode = c.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES (1)")
        c.commit()
        c.close()
    finally:
        for suf in ("", "-wal", "-shm"):
            Path(str(tmp) + suf).unlink(missing_ok=True)
    if mode.lower() != "wal":
        return Check("Database engine", FAIL, f"SQLite {sqlite3.sqlite_version} refused WAL mode ({mode})",
                     "The data folder may be on a network or synced drive; keep it on the Mac's own disk.")
    return Check("Database engine", OK, f"SQLite {sqlite3.sqlite_version}, WAL mode OK")


def check_ledger() -> Check:
    p = config.db_path()
    if not p.exists():
        return Check("Progress ledger", OK, "No ledger yet (it is created on first use)")
    try:
        c = sqlite3.connect(p, timeout=30)
        res = c.execute("PRAGMA quick_check").fetchone()[0]
        n = c.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        c.close()
    except sqlite3.DatabaseError as e:
        return Check("Progress ledger", FAIL, f"{p} could not be read: {e}",
                     "Restart Photo Mover: it restores the newest backup automatically.")
    if res != "ok":
        return Check("Progress ledger", FAIL, f"Integrity problem: {res[:200]}",
                     "Restart Photo Mover: it restores the newest backup automatically.")
    from .db import list_backups

    return Check("Progress ledger", OK, f"{n:,} files recorded; {len(list_backups())} backups kept")


def check_localhost() -> Check:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    except OSError as e:
        return Check("Local web server", FAIL, f"Cannot open a local port: {e}",
                     "Check that no firewall/security software blocks local connections, then retry.")
    finally:
        s.close()
    return Check("Local web server", OK, f"Can listen on 127.0.0.1 (tested port {port})")


def check_mac_tools() -> Check:
    if sys.platform != "darwin":
        return Check("macOS tools", WARN, "Not on macOS: diskutil/caffeinate/osascript unavailable (simulated)")
    missing = [t for t in ("diskutil", "caffeinate", "osascript", "pmset") if not shutil.which(t)]
    if missing:
        return Check("macOS tools", FAIL, "Missing: " + ", ".join(missing),
                     "These are part of macOS; your PATH may be broken. Start from the launcher.")
    return Check("macOS tools", OK, "diskutil, caffeinate, osascript, pmset found")


def check_power() -> Check:
    p = mac.power_status()
    if p["on_battery"] is None:
        return Check("Power", OK, "Not checked (not on macOS)")
    notes = []
    if p["on_battery"]:
        notes.append("running on battery - plug in the charger for long runs")
    if p["low_power_mode"]:
        notes.append("Low Power Mode is on - it slows uploads; turn it off in System Settings > Battery")
    if notes:
        return Check("Power", WARN, "; ".join(notes))
    return Check("Power", OK, "On charger, Low Power Mode off")


def check_sources() -> list[Check]:
    p = config.db_path()
    if not p.exists():
        return []
    from .db import Database
    from .scanner import source_root

    out = []
    db = Database(p)
    try:
        for s in db.query("SELECT * FROM sources WHERE enabled=1"):
            label = f"Source: {s['volume_name_at_add']}/{s['root_relpath']}".rstrip("/")
            root = source_root(db, s)
            if root is None:
                out.append(Check(label, WARN, "Drive not connected (or folder renamed/moved)",
                                 "Plug in the drive. It is recognized by its Volume UUID, so renaming it is fine."))
                continue
            ok, msg = mac.check_readable(root)
            out.append(Check(label, OK if ok else FAIL, f"{root}" if ok else msg,
                             "" if ok else mac.PERMISSION_HELP))
    finally:
        db.close()
    return out


def check_google() -> list[Check]:
    from .auth import AuthError, AuthManager, SecretStore, load_client_config

    out: list[Check] = []
    try:
        load_client_config()
        out.append(Check("Google client file", OK, str(config.client_secret_path())))
    except AuthError as e:
        out.append(Check("Google client file", WARN, str(e), "Follow How to set up Google (on the Connect Google Photos screen), then add the file on the "
                         "Google account screen (or: python -m photomover setup-client FILE.json)."))
        return out
    try:
        SecretStore()._keyring()
        out.append(Check("Keychain", OK, keychain_name()))
    except AuthError as e:
        out.append(Check("Keychain", FAIL, str(e), "Log in to the Mac normally (not via SSH) and try again."))
        return out
    p = config.db_path()
    if not p.exists():
        return out
    from .db import Database

    db = Database(p)
    try:
        st = AuthManager(db).status()
    finally:
        db.close()
    if not st["signed_in"]:
        out.append(Check("Google sign-in", WARN, st.get("error") or "Not signed in yet",
                         "Google account screen > Sign in with Google."))
    elif not st["confirmed"]:
        out.append(Check("Google sign-in", WARN, f"Signed in as {st['email']} but not confirmed",
                         "Google account screen > tick the box and Confirm."))
    else:
        warn = not st["domain_ok"] or st["missing_scopes"]
        out.append(Check("Google sign-in", WARN if warn else OK, f"{st['email']}"
                         + (" (not the expected domain)" if not st["domain_ok"] else "")
                         + (" (missing permissions)" if st["missing_scopes"] else ""),
                         "Sign out and sign in again with the right account, allowing everything." if warn else ""))
    return out


def keychain_name() -> str:
    from .auth import keychain_backend_name

    return keychain_backend_name()


def run_checks(include_slow: bool = True) -> list[Check]:
    checks: list[Check] = []
    for name, fn in [
        ("Python", check_python), ("macOS", check_platform), ("Python packages", check_dependencies),
        ("Hashing", check_hash), ("HEIC support", check_heic), ("Data folder", check_data_dir),
        ("Database engine", check_sqlite), ("Progress ledger", check_ledger),
        ("Local web server", check_localhost), ("macOS tools", check_mac_tools), ("Power", check_power),
        ("ffmpeg / ffprobe", check_ffmpeg),
    ]:
        checks.append(_safe(name, fn))
    if include_slow:
        checks.append(_safe("exiftool", check_exiftool))
    try:
        checks.extend(check_google())
    except Exception as e:
        checks.append(Check("Google account", WARN, f"could not check: {e}"))
    try:
        checks.extend(check_sources())
    except Exception as e:
        checks.append(Check("Sources", FAIL, f"could not check sources: {e}"))
    return checks


def format_checks(checks: list[Check]) -> str:
    icon = {OK: "[ OK ]", WARN: "[WARN]", FAIL: "[FAIL]"}
    lines = []
    for c in checks:
        lines.append(f"{icon[c.status]} {c.name}: {c.detail}")
        if c.fix and c.status != OK:
            lines.append(f"        -> {c.fix}")
    fails = sum(c.status == FAIL for c in checks)
    warns = sum(c.status == WARN for c in checks)
    lines.append("")
    lines.append("All checks passed." if not fails and not warns else f"{fails} problem(s), {warns} warning(s).")
    return "\n".join(lines)


# --------------------------------------------------------------------------- self-test


@dataclass
class SelfTestResult:
    ok: bool
    lines: list[str]
    seconds: float


def run_selftest(use_exiftool: bool = True) -> SelfTestResult:
    """Build a fake drive in ~/PhotoMover/selftest, run the full pipeline against a throwaway
    ledger, and check every expected outcome. Never touches the real ledger or any drive."""
    from . import fixtures, scanner
    from .db import Database

    t0 = time.time()
    lines: list[str] = []
    ok = True
    base = config.selftest_dir()
    drive = base / "drive"
    dbfile = base / "selftest.sqlite3"
    try:
        base.mkdir(parents=True, exist_ok=True)
        for suf in ("", "-wal", "-shm"):
            Path(str(dbfile) + suf).unlink(missing_ok=True)
        free = shutil.disk_usage(base).free
        include_huge = free > 15e9
        exp = fixtures.build_test_drive(drive, include_huge=include_huge)
        if include_huge:
            st = (drive / "Videos/huge.mov").stat()
            alloc = getattr(st, "st_blocks", 0) * 512
            lines.append(f"Created sparse 11 GB test video (uses {alloc / 1e6:.1f} MB on disk)")
        else:
            lines.append("Skipped the 11 GB sparse test video (less than 15 GB free)")
        before = fixtures.snapshot_tree(drive)
        db = Database(dbfile)
        try:
            res = scanner.add_source(db, str(drive), allow_inside_home=True)
            if not res.ok or res.source_id is None:
                return SelfTestResult(False, [f"FAIL could not add test source: {res.message}"], time.time() - t0)
            summary = scanner.run_pipeline(db, [res.source_id], use_exiftool=use_exiftool, keep_awake=False)
            if summary["errors"] or summary["not_connected"]:
                ok = False
                lines.append(f"FAIL pipeline errors: {summary['errors'] or summary['not_connected']}")
            rows = {r["relpath"]: r for r in db.query("SELECT * FROM files WHERE source_id=?", (res.source_id,))}
            for rel in fixtures.HIDDEN_RELPATHS:
                if rel in rows:
                    ok = False
                    lines.append(f"FAIL hidden file was recorded: {rel}")
            for rel, e in sorted(exp.items()):
                r = rows.get(rel)
                if r is None:
                    ok = False
                    lines.append(f"FAIL {rel}: not found by the scan")
                    continue
                flags = {f for f in (r["flags"] or "").split(",") if f}
                problems = []
                if r["status"] != e.status:
                    problems.append(f"status {r['status']} (expected {e.status})")
                if e.reason and r["reason"] != e.reason:
                    problems.append(f"reason {r['reason']} (expected {e.reason})")
                if not e.flags <= flags:
                    problems.append(f"missing flags {sorted(e.flags - flags)}")
                if e.absent_flags & flags:
                    problems.append(f"unexpected flags {sorted(e.absent_flags & flags)}")
                if problems:
                    if e.optional:
                        lines.append(f"WARN {rel}: {'; '.join(problems)} (optional feature)")
                    else:
                        ok = False
                        lines.append(f"FAIL {rel}: {'; '.join(problems)} [last_error={r['last_error']}]")
                else:
                    lines.append(f"ok   {rel}: {r['status']}{' / ' + r['reason'] if r['reason'] else ''}")
            # Rescan must be incremental and stable.
            summary2 = scanner.run_pipeline(db, [res.source_id], use_exiftool=use_exiftool, keep_awake=False)
            st2 = summary2["sources"][res.source_id]["scan"]
            if st2["new"] or st2["changed"]:
                ok = False
                lines.append(f"FAIL rescan was not incremental: {st2}")
            else:
                lines.append("ok   rescan is incremental (nothing new/changed)")
            from . import reports

            csv_p = reports.export_csv(db, base / "selftest-report.csv")
            html_p = reports.export_html(db, base / "selftest-report.html")
            lines.append(f"ok   reports written ({csv_p.stat().st_size} + {html_p.stat().st_size} bytes)")
            upload_ok, upload_lines = _selftest_upload(db, base)
            ok = ok and upload_ok
            lines.extend(upload_lines)
        finally:
            db.close()
        after = fixtures.snapshot_tree(drive)
        if before != after:
            ok = False
            changed = [k for k in set(before) | set(after) if before.get(k) != after.get(k)]
            lines.append(f"FAIL SAFETY: source files changed: {changed[:10]}")
        else:
            lines.append(f"ok   SAFETY: all {len(before)} source files byte-for-byte unchanged")
    except Exception as e:
        ok = False
        lines.append(f"FAIL self-test crashed: {type(e).__name__}: {e}")
        lines.extend(traceback.format_exc().splitlines()[-8:])
        log.exception("Self-test crashed")
    finally:
        shutil.rmtree(drive, ignore_errors=True)
    lines.append("SELF-TEST PASSED" if ok else "SELF-TEST FAILED")
    log.info("Self-test %s in %.1fs", "passed" if ok else "FAILED", time.time() - t0)
    for line in lines:
        log.info("selftest: %s", line)
    return SelfTestResult(ok, lines, time.time() - t0)


def _selftest_upload(db: Any, base: Path) -> tuple[bool, list[str]]:
    """Upload the self-test files to Photo Mover's built-in *fake* Google Photos server (runs on
    this Mac only; the real Google account is never contacted), with a few injected failures,
    then verify. Exercises the real upload engine, retries, albums, date copies and journal."""
    from . import verify
    from .fakeapi import FakeGoogle
    from .photos_api import PhotosClient
    from .quota import QuotaCounter
    from .uploader import Uploader

    lines: list[str] = []
    ok = True
    fake = FakeGoogle(email="selftest@example.org").start()
    try:
        fake.access_tokens.add("selftest-token")
        db.set_setting("work_dir", str(base / "work"))
        db.set_setting("big_video_action", "skip")  # the sparse 11 GB test video isn't a real video
        # A few realistic problems: a server error, a rate limit and a lost reply.
        fake.inject("upload", "500", None, "429")
        fake.inject("batchCreate", "lost_reply")
        client = PhotosClient(lambda force=False: "selftest-token", QuotaCounter(db),
                              endpoints=config.fake_endpoints(fake.url), timeout_read=20)
        want = int(db.scalar("SELECT COUNT(*) FROM files WHERE status IN ('ready','needs_fix')") or 0)
        up = Uploader(db, client, None, keep_awake=False, account="selftest",
                      journal_path=base / "selftest-journal.jsonl")
        up.start()
        up.join(240)
        if up.running:
            up.stop(wait=30)
            ok = False
            lines.append("FAIL upload self-test did not finish within 4 minutes")
        done = int(db.scalar("SELECT COUNT(*) FROM files WHERE status IN ('done','verified')") or 0)
        failed = [dict(r) for r in db.query("SELECT relpath, reason, last_error FROM files WHERE status='failed'")]
        if failed:
            ok = False
            for f in failed[:10]:
                lines.append(f"FAIL upload {f['relpath']}: {f['reason']} {f['last_error']}")
        if done == 0:
            ok = False
            lines.append(f"FAIL upload self-test uploaded nothing (expected about {want} files)")
        else:
            lines.append(f"ok   upload engine: {done} files uploaded to the built-in test server "
                         f"(despite injected errors), {len(fake.albums)} albums")
        vr = verify.verify(db, client)["counts"]
        if vr.get("missing") or vr.get("failed_processing") or vr.get("verified", 0) < done:
            ok = False
            lines.append(f"FAIL verify: {vr}")
        else:
            lines.append(f"ok   verify: {vr.get('verified', 0)} items confirmed in the test server")
        client.close()
    except Exception as e:
        ok = False
        lines.append(f"FAIL upload self-test crashed: {type(e).__name__}: {e}")
        log.exception("Upload self-test crashed")
    finally:
        fake.stop()
        shutil.rmtree(base / "work", ignore_errors=True)
    return ok, lines


# --------------------------------------------------------------------------- diagnostics bundle


def diagnostics_bundle(db: Any | None = None, include_names: bool = False) -> Path:
    """Zip of logs + checks + ledger statistics. Never tokens or file contents. File, folder and
    album names are replaced by codes unless include_names (see privacy.py)."""
    config.diagnostics_dir().mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = config.diagnostics_dir() / f"photomover-diagnostics-{stamp}.zip"
    checks = run_checks(include_slow=False)
    info: dict[str, Any] = {
        "app_version": config.APP_VERSION,
        "python": sys.version,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "mac_ver": platform.mac_ver()[0],
        "tools": media.describe_tools(),
        "checks": [asdict(c) for c in checks],
    }
    if db is not None:
        try:
            from . import reports

            info["summary"] = reports.summary(db)
            info["settings"] = db.get_settings()
            info["sources"] = [dict(r) for r in db.query("SELECT * FROM sources")]
            info["events"] = db.recent_events(500)
            info["status_counts"] = [dict(r) for r in db.query(
                "SELECT status, reason, COUNT(*) n FROM files GROUP BY status, reason")]
        except Exception as e:
            info["summary_error"] = repr(e)
    def keep(t: str) -> str:
        return t

    hide: Any = keep
    if db is not None and not include_names:
        try:
            from .privacy import NameRedactor

            hide = NameRedactor(db).redact
        except Exception as e:  # never send names because hiding them failed
            log.warning("Could not prepare name hiding (%s); leaving the log out", e)
            hide = None
    info["names_hidden"] = not include_names
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        info_text = json.dumps(info, indent=2, default=str)
        z.writestr("info.json", hide(info_text) if hide else "{}")
        z.writestr("checks.txt", hide(format_checks(checks)) if hide else format_checks(checks))
        for p in sorted(config.logs_dir().glob("photomover.log*")):
            if hide is None:
                break
            try:
                z.writestr(f"logs/{p.name}", hide(logsetup.redact(p.read_text("utf-8", "replace"))))
            except OSError:
                pass
    log.info("Diagnostics bundle written to %s", dest)
    return dest
