"""One-click test run on a real Mac, for a helper with no photos, no drive and no Google account.

`python -m photomover mactest` (started by "Run Mac Test.command" in the Mac test kit) runs every
check that GitHub's scripted Mac can't do, against the built-in *fake* Google:

  1. the normal health checks and the self-test (generated photos, fake Google);
  2. a pretend USB drive (a disk image the Mac mounts like a real external drive): scan it,
     "unplug" it before uploading, plug it back in, and check the upload finishes and no file on
     it changed;
  3. the Keychain, notifications and keep-awake;
  4. the app window plus sign-in through the Mac's own web browser, to the fake Google
     (the refresh token goes to the real Keychain and is removed afterwards);
  5. Photo Mover.app itself, opened the normal way (Gatekeeper, first start, login item, Quit).

Everything is written to a results folder, which the kit's script zips onto the Desktop. Nothing
is uploaded anywhere and no real Google account is used. The script cleans up after itself.
"""

from __future__ import annotations

import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import config

Result = dict[str, Any]


class Run:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.results: list[Result] = []
        out.mkdir(parents=True, exist_ok=True)
        self._log = (out / "steps.log").open("a", encoding="utf-8")

    def note(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        self._log.write(line + "\n")
        self._log.flush()

    def step(self, name: str, fn: Callable[[], tuple[str, str]]) -> None:
        """fn returns (status, detail) with status ok | warn | fail."""
        self.note(f"--- {name} ...")
        t0 = time.time()
        try:
            status, detail = fn()
        except Exception as e:  # noqa: BLE001 - one broken step must not stop the rest
            status, detail = "fail", f"{type(e).__name__}: {e}\n" + "".join(traceback.format_exc()[-3000:])
        secs = round(time.time() - t0, 1)
        self.results.append({"step": name, "status": status, "detail": detail, "seconds": secs})
        self.note(f"    {status.upper()} ({secs}s): {detail.splitlines()[0] if detail else ''}")
        self.save()

    def save(self) -> None:
        (self.out / "results.json").write_text(json.dumps(self.results, indent=2))


def sh(cmd: list[str], timeout: float = 120, **kw: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)


def _wait(cond: Callable[[], Any], timeout: float, every: float = 1.0) -> Any:
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(every)
    return None


# --------------------------------------------------------------------------- steps


def system_info(run: Run, app: Path | None) -> tuple[str, str]:
    info: dict[str, Any] = {"python": sys.version.split()[0], "machine": platform.machine(),
                            "photomover": config.APP_VERSION}
    for k, cmd in {"macos": ["sw_vers"], "gatekeeper": ["spctl", "--status"],
                   "disk": ["df", "-h", str(Path.home())], "perl": ["perl", "-e", "print $^V"],
                   "curl": ["curl", "--version"], "browser": ["defaults", "read",
                   "com.apple.LaunchServices/com.apple.launchservices.secure", "LSHandlers"]}.items():
        try:
            r = sh(cmd, timeout=20)
            text = (r.stdout or r.stderr).strip()
            if k == "browser":  # only the default https handler, not the whole list
                text = "\n".join(line for line in text.splitlines() if "LSHandlerRoleAll" in line)[:600]
            info[k] = text[:1500]
        except Exception as e:  # noqa: BLE001
            info[k] = f"n/a ({e})"
    if app:
        try:
            info["app_quarantine"] = sh(["xattr", "-p", "com.apple.quarantine", str(app)]).stdout.strip() or "none"
        except Exception:  # noqa: BLE001
            info["app_quarantine"] = "n/a"
    (run.out / "system.json").write_text(json.dumps(info, indent=2))
    first = info.get("macos", "").replace("\n", " ")
    return "ok", f"{first} · {info['machine']} · Python {info['python']}"


def health_checks(run: Run) -> tuple[str, str]:
    from . import doctor

    checks = doctor.run_checks()
    (run.out / "doctor.txt").write_text(doctor.format_checks(checks))
    bad = [c for c in checks if c.status == doctor.FAIL]
    warn = [c for c in checks if c.status == doctor.WARN]
    if bad:
        return "fail", "; ".join(f"{c.name}: {c.detail}" for c in bad)
    return ("warn" if warn else "ok"), f"{len(checks)} checks, {len(warn)} warnings: " + \
        "; ".join(f"{c.name}: {c.detail}" for c in warn)


def self_test(run: Run) -> tuple[str, str]:
    from . import doctor

    r = doctor.run_selftest()
    (run.out / "selftest.txt").write_text("\n".join(r.lines))
    fails = [x for x in r.lines if x.startswith("FAIL")]
    return ("ok" if r.ok else "fail"), (f"passed in {r.seconds:.0f}s" if r.ok else "; ".join(fails[:5]))


def pretend_drive(run: Run, work: Path) -> tuple[str, str]:
    """A disk image the Mac mounts like an external drive: scan, unplug, replug, upload, verify."""
    from . import fixtures, scanner
    from .db import Database
    from .fakeapi import FakeGoogle
    from .photos_api import PhotosClient
    from .quota import QuotaCounter
    from .uploader import Uploader

    dmg = work / "pm-test-drive.dmg"
    errors = []
    for fs in ("ExFAT", "HFS+", "APFS"):  # exFAT is what most photo drives use; others as a fallback
        for where in (work, Path.home() / "Library" / "Caches"):
            dmg = where / "pm-test-drive.dmg"
            dmg.unlink(missing_ok=True)
            r = sh(["hdiutil", "create", "-size", "300m", "-fs", fs, "-volname", "PM Test Drive", str(dmg)], 180)
            if r.returncode == 0:
                break
            errors.append(f"{fs} in {where.name}: {r.stderr.strip()}")
        if r.returncode == 0:
            break
    if r.returncode:
        # Some virtual Macs (like GitHub's) don't allow disk images at all; a real Mac does.
        return "warn", "could not create a test disk image, so this step was skipped: " + " | ".join(errors)
    run.note(f"    test disk image created ({fs})")

    def attach() -> str:
        a = sh(["hdiutil", "attach", "-plist", "-nobrowse", str(dmg)], 120)
        if a.returncode:
            raise RuntimeError(f"hdiutil attach failed: {a.stderr.strip()}")
        for e in plistlib.loads(a.stdout.encode()).get("system-entities", []):
            if e.get("mount-point"):
                return str(e["mount-point"])
        raise RuntimeError("the test drive mounted without a mount point")

    def detach(mount: str) -> None:
        for args in (["hdiutil", "detach", mount], ["hdiutil", "detach", "-force", mount]):
            if sh(args, 60).returncode == 0:
                return

    notes: list[str] = []
    mount = attach()
    run.note(f"    test drive mounted at {mount}. If the Mac asks whether Terminal may access files on a "
             "removable volume, click Allow.")
    try:
        root = Path(mount) / "Photos"
        exp = fixtures.build_test_drive(root, include_huge=False)
        before = fixtures.snapshot_tree(root)
        db = Database(work / "drive-test.sqlite3")
        res = scanner.add_source(db, str(root))
        if not res.ok or res.source_id is None:
            return "fail", f"could not add the test drive: {res.message}"
        uuid = db.scalar("SELECT volume_uuid FROM sources WHERE id=?", (res.source_id,))
        notes.append(f"drive id {'from diskutil' if not str(uuid).startswith('PATH-') else 'FALLBACK ' + str(uuid)}")
        summ = scanner.run_pipeline(db, [res.source_id], keep_awake=False)
        if summ["errors"]:
            return "fail", f"scan errors: {summ['errors']}"
        ready = int(db.scalar("SELECT COUNT(*) FROM files WHERE status='ready'") or 0)
        notes.append(f"scan found {len(exp)} test files, {ready} ready")

        detach(mount)  # "unplug" before the upload starts
        fake = FakeGoogle(email="mactest@example.org").start()
        try:
            fake.access_tokens.add("mactest-token")
            db.set_setting("work_dir", str(work / "work"))
            db.set_setting("big_video_action", "skip")
            client = PhotosClient(lambda force=False: "mactest-token", QuotaCounter(db),
                                  endpoints=config.fake_endpoints(fake.url), timeout_read=20)
            up = Uploader(db, client, None, keep_awake=False, account="mactest",
                          journal_path=work / "drive-journal.jsonl")
            up.start()
            if not _wait(lambda: up.phase == "waiting_drive", 60):
                notes.append(f"FAIL: unplugged drive not noticed (phase {up.phase})")
            else:
                notes.append("unplugged drive noticed")
            mount = attach()  # plug it back in (the mount point may differ: "PM Test Drive 1")
            notes.append(f"replugged at {mount}")
            up.join(300)
            if up.running:
                up.stop(wait=30)
                notes.append("FAIL: upload did not finish within 5 minutes after replugging")
            done = int(db.scalar("SELECT COUNT(*) FROM files WHERE status IN ('done','verified')") or 0)
            failed = int(db.scalar("SELECT COUNT(*) FROM files WHERE status='failed'") or 0)
            notes.append(f"uploaded {done} of {ready} to the fake Google, {failed} failed")
            if done < ready or failed:
                notes.append("FAIL: not everything was uploaded")
            client.close()
        finally:
            fake.stop()
            db.close()
        after = fixtures.snapshot_tree(Path(mount) / "Photos")
        if before != after:
            notes.append("FAIL SAFETY: files on the test drive changed")
        else:
            notes.append(f"SAFETY ok: all {len(before)} files on the drive unchanged")
    finally:
        detach(mount)
        dmg.unlink(missing_ok=True)
    bad = [n for n in notes if "FAIL" in n]
    return ("fail" if bad else "ok"), "; ".join(notes)


def keychain(run: Run) -> tuple[str, str]:
    import keyring

    svc, user = "Photo Mover Mac test", "mactest"
    kr = keyring.get_keyring()
    kr.set_password(svc, user, "test-value")
    got = kr.get_password(svc, user)
    kr.delete_password(svc, user)
    gone = kr.get_password(svc, user) is None
    ok = got == "test-value" and gone
    return ("ok" if ok else "fail"), f"backend {type(kr).__module__}.{type(kr).__name__}; " \
        f"write/read {'ok' if got == 'test-value' else 'FAILED'}; delete {'ok' if gone else 'FAILED'}"


def notification_and_awake(run: Run) -> tuple[str, str]:
    from . import mac

    mac.notify("Photo Mover test", "This is a test notification. You can ignore it.")
    ka = mac.KeepAwake()
    started = ka.start()
    time.sleep(1)
    asserted = "caffeinate" in sh(["pmset", "-g", "assertions"], 20).stdout
    ka.stop()
    ok = started and asserted
    return ("ok" if ok else "fail"), f"notification sent (not checkable); keep-awake started={started}, " \
        f"seen by the Mac={asserted}"


def window_and_signin(run: Run, work: Path) -> tuple[str, str]:
    """The real app window + sign-in in the Mac's browser, against the fake Google."""
    import httpx

    from .fakeapi import FakeGoogle, write_fake_client

    home = work / "window-home"
    fake = FakeGoogle(email="mactest@example.org").start()
    env = dict(os.environ, PHOTOMOVER_HOME=str(home), PHOTOMOVER_FAKE_GOOGLE=fake.url)
    env.pop("PHOTOMOVER_APP_BUNDLE", None)  # no login item for this throwaway copy
    notes: list[str] = []
    proc = None
    try:
        home.mkdir(parents=True, exist_ok=True)
        os.environ["PHOTOMOVER_HOME"] = str(home)
        try:
            write_fake_client()
        finally:
            os.environ.pop("PHOTOMOVER_HOME", None)
        proc = subprocess.Popen([sys.executable, "-m", "photomover", "--background", "--window"], env=env,
                                stdout=(work / "window-out.txt").open("w"), stderr=subprocess.STDOUT)
        url_file = home / "app.url"
        url = _wait(lambda: url_file.exists() and url_file.read_text().strip(), 90)
        if not url:
            return "fail", "the app server did not start within 90 s"
        base, token = url.split("/?t=")[0], url.split("?t=")[1]
        h = {"X-PM-Token": token}
        c = httpx.Client(base_url=base, headers=h, timeout=20)
        time.sleep(8)
        notes.append("window process running" if proc.poll() is None else f"FAIL: window process exited "
                     f"({proc.returncode})")
        start = c.post("/api/auth/start").json()["url"]
        run.note("    a browser tab will open for a TEST sign-in (no real account). It closes by itself.")
        from . import mac
        mac.open_url(start)
        signed = _wait(lambda: c.get("/api/auth").json().get("signed_in"), 60, 2)
        if signed:
            notes.append("sign-in through the Mac's browser worked")
        else:
            notes.append("WARN: the browser sign-in didn't finish in 60 s; trying without the browser")
            start = c.post("/api/auth/start").json()["url"]
            loc = httpx.get(start, follow_redirects=False, timeout=10).headers["location"]
            httpx.get(loc, timeout=20)
            signed = _wait(lambda: c.get("/api/auth").json().get("signed_in"), 20, 1)
            notes.append("sign-in without the browser worked" if signed else "FAIL: sign-in did not work")
        a = c.get("/api/auth").json()
        if signed:
            c.post("/api/auth/confirm", json={"email": a.get("email")})
            a = c.get("/api/auth").json()
            notes.append(f"account confirmed={bool(a.get('confirmed'))}; token store: {a.get('keychain', 'n/a')}")
            c.post("/api/auth/signout")  # removes the test token from the Keychain
        c.post("/api/shutdown")
        if not _wait(lambda: proc.poll() is not None, 45):
            notes.append("FAIL: the window did not close within 45 s of Quit")
        else:
            notes.append("Quit closed the window and the server")
        c.close()
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
        fake.stop()
        for f in (home / "logs").glob("*.log*") if (home / "logs").exists() else []:
            shutil.copy(f, run.out / f"window-{f.name}")
    bad = [n for n in notes if "FAIL" in n]
    warn = [n for n in notes if "WARN" in n]
    return ("fail" if bad else "warn" if warn else "ok"), "; ".join(notes)


def real_app(run: Run, app: Path | None) -> tuple[str, str]:
    """Open Photo Mover.app the normal way, check it starts, the login item, and Quit."""
    import httpx

    if app is None or not app.exists():
        return "warn", "Photo Mover.app not found next to the test script; skipped"
    from . import mac

    home = Path.home() / "PhotoMover"
    url_file = home / "app.url"
    url_file.unlink(missing_ok=True)
    run.note("    opening Photo Mover.app. If the Mac says it can't verify it, click Done, then System "
             "Settings > Privacy & Security > Open Anyway (see the READ ME). Waiting up to 10 minutes.")
    r = sh(["open", str(app)], 60)
    if r.returncode:
        return "fail", f"open failed: {r.stderr.strip()}"
    url = _wait(lambda: url_file.exists() and url_file.read_text().strip(), 600, 3)
    if not url:
        return "fail", "Photo Mover.app did not start within 10 minutes (blocked by macOS, or the first-start " \
            "setup failed; see launcher.log)"
    base, token = url.split("/?t=")[0], url.split("?t=")[1]
    notes = ["the app started"]
    with httpx.Client(base_url=base, headers={"X-PM-Token": token}, timeout=20) as c:
        st = c.get("/api/state").json()
        notes.append(f"version {st.get('version')}")
        time.sleep(10)
        notes.append(f"login item {'present' if mac.login_agent_path().exists() else 'MISSING'}")
        c.post("/api/shutdown")

    def stopped() -> bool:
        try:
            httpx.get(base + "/api/state", headers={"X-PM-Token": token}, timeout=2)
            return False
        except httpx.HTTPError:
            return True
    notes.append("Quit worked" if _wait(stopped, 45) else "FAIL: still running 45 s after Quit")
    bad = [n for n in notes if "FAIL" in n or "MISSING" in n]
    return ("fail" if bad else "ok"), "; ".join(notes)


# --------------------------------------------------------------------------- main


def main(out_dir: str | None, app_path: str | None) -> int:
    if sys.platform != "darwin":
        print("The Mac test only runs on a Mac.")
        return 2
    out = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="pm-mactest-"))
    app = Path(app_path) if app_path else None
    run = Run(out)
    work = Path(tempfile.mkdtemp(prefix="pm-mactest-work-"))
    run.note(f"Photo Mover Mac test {config.APP_VERSION}. Takes about 10-15 minutes. Results go to {out}")
    try:
        run.step("System information", lambda: system_info(run, app))
        run.step("Health checks", lambda: health_checks(run))
        run.step("Self-test (generated photos, fake Google)", lambda: self_test(run))
        run.step("Pretend USB drive: scan, unplug, replug, upload", lambda: pretend_drive(run, work))
        run.step("Keychain", lambda: keychain(run))
        run.step("Notification and keep-awake", lambda: notification_and_awake(run))
        run.step("App window and browser sign-in (fake Google)", lambda: window_and_signin(run, work))
        run.step("Photo Mover.app opened normally", lambda: real_app(run, app))
    finally:
        shutil.rmtree(work, ignore_errors=True)
        logs = config.home_dir() / "logs"
        if logs.exists():
            for f in logs.glob("*.log*"):
                shutil.copy(f, out / f.name)
    fails = [r for r in run.results if r["status"] == "fail"]
    warns = [r for r in run.results if r["status"] == "warn"]
    lines = [f"Photo Mover Mac test: {'PASSED' if not fails else 'FAILED'} "
             f"({len(run.results) - len(fails) - len(warns)} ok, {len(warns)} warnings, {len(fails)} failed)", ""]
    for r in run.results:
        lines.append(f"[{r['status'].upper():4}] {r['step']} ({r['seconds']}s)")
        lines.extend("       " + x for x in str(r["detail"]).splitlines()[:40])
    (out / "SUMMARY.txt").write_text("\n".join(lines) + "\n")
    _redact(out)
    print("\n" + "\n".join(lines[:1]))
    return 1 if fails else 0


def _redact(out: Path) -> None:
    """The helper's own name must not travel with the results: home folder and user name become ~."""
    home, user = str(Path.home()), os.environ.get("USER") or ""
    for f in out.rglob("*"):
        if f.is_file() and f.suffix in (".txt", ".json", ".log") or (f.is_file() and ".log" in f.name):
            try:
                t = f.read_text(errors="replace").replace(home, "~")
                if len(user) >= 3:
                    t = t.replace(user, "<user>")
                f.write_text(t)
            except OSError:
                pass
