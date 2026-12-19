"""Entry point.

  python -m photomover                 start the app (opens the browser)
  python -m photomover --cli [PATH..]  add PATHs (optional), scan everything, print the summary
  python -m photomover doctor          check the setup and explain how to fix problems
  python -m photomover selftest        run the full pipeline on generated test files
  python -m photomover summary|report|sources|diagnostics

Google Photos (normally done in the app; these work in the Terminal too):
  python -m photomover setup-client FILE.json   install the Google OAuth client file
  python -m photomover signin | signout | account
  python -m photomover plan [--no-speed-test]   dry run: albums, requests, time, storage
  python -m photomover upload                   upload in the foreground (Ctrl+C stops safely)
  python -m photomover verify                   check every uploaded item with Google Photos
  python -m photomover retry                    put failed files back in the queue
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import math
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import config, logsetup
from .db import LedgerUnavailable

log = logging.getLogger("photomover.main")


# --------------------------------------------------------------------------- CLI helpers


def _print_summary(db: Any) -> None:
    from . import reports
    from .reports import human_bytes as hb

    s = reports.summary(db)
    print()
    print("=" * 78)
    print(" Photo Mover - pre-flight summary")
    print("=" * 78)
    for src in db.query("SELECT * FROM sources WHERE enabled=1 ORDER BY id"):
        label = "/".join(x for x in (src['volume_name_at_add'].strip("/"), src['root_relpath']) if x)
        print(f" Source: {label}  "
              f"[{src['fs_type']}, UUID {src['volume_uuid'][:18]}...]  last scan: {src['last_scan_completed_at'] or 'never'}")
    print("-" * 78)
    rows = [
        ("All files found", s["total_files"], s["total_bytes"]),
        ("Photos and videos", s["media_files"], s["media_bytes"]),
        ("Ready to upload", s["ready"]["count"], s["ready"]["bytes"]),
        ("Already uploaded", s["uploaded"]["count"], s["uploaded"]["bytes"]),
        ("Duplicates skipped", s["duplicates"]["count"], s["duplicates"]["bytes"]),
        ("Videos over 10 GB (to split)", s["will_fix"]["count"], s["will_fix"]["bytes"]),
        ("Won't upload", s["wont_upload"]["count"], s["wont_upload"]["bytes"]),
        ("In excluded folders", s["excluded"]["count"], s["excluded"]["bytes"]),
    ]
    for label, n, b in rows:
        print(f" {label:<28}{n:>12,}  {hb(b):>10}")
    if s["missing"]:
        print(f" {'Missing since last scan':<28}{s['missing']:>12,}")
    if s["analysis_pending"]:
        print(f" {'Not analyzed yet':<28}{s['analysis_pending']:>12,}   (run the scan again to finish)")
    if s["by_reason"]:
        print("-" * 78)
        print(" Won't upload, by reason:")
        for r in s["by_reason"]:
            print(f"   {r['label'][:58]:<60}{r['count']:>8,}  {hb(r['bytes']):>10}")
    if s["flags"]:
        print("-" * 78)
        print(" Notes on files that will upload:")
        for v in s["flags"].values():
            print(f"   {v['label'][:58]:<60}{v['count']:>8,}")
    wont, total = reports.list_files(db, "wont", limit=5)
    if wont:
        print("-" * 78)
        print(f" Won't upload (first 5 of {total:,}):")
        for f in wont:
            print(f"   [{f['reason']}] {f['path']}  ({f['size_h']})")
    print("=" * 78)


def _progress_printer(progress: Any, stop: threading.Event) -> None:
    last = ""
    while not stop.wait(1.0):
        p = progress.snapshot()
        if p["phase"] in ("idle", "starting"):
            continue
        if p["total"]:
            line = f"\r  {p['phase']:<9} {p['done']:,}/{p['total']:,}  {p['current'][-50:]:<50}"
        else:
            line = f"\r  {p['phase']:<9} {p['done']:,} files  {p['current'][-50:]:<50}"
        if line != last:
            sys.stderr.write(line[:120])
            sys.stderr.flush()
            last = line
    sys.stderr.write("\n")


def cmd_cli(args: argparse.Namespace) -> int:
    from . import scanner
    from .db import open_or_recover

    lock = _acquire_lock()
    if lock is None:
        print("The Photo Mover app is running. Use the app to scan, or quit it first, then run this again.")
        return 4
    db, msg = open_or_recover()
    if msg:
        print("NOTE:", msg)
    try:
        for p in args.paths:
            r = scanner.add_source(db, p)
            print(("Added: " if r.ok else "Could not add: ") + r.message)
            if not r.ok:
                return 2
        if not db.scalar("SELECT COUNT(*) FROM sources WHERE enabled=1"):
            print("No folders added yet. Example:  python -m photomover --cli /Volumes/MyDrive/Photos")
            return 2
        if not args.no_scan:
            progress = scanner.Progress()
            cancel = threading.Event()
            stop = threading.Event()
            t = threading.Thread(target=_progress_printer, args=(progress, stop), daemon=True)
            t.start()
            prev = signal.getsignal(signal.SIGINT)

            def on_int(*_: Any) -> None:
                print("\nStopping safely (progress is saved)...", file=sys.stderr)
                cancel.set()

            signal.signal(signal.SIGINT, on_int)
            try:
                result = scanner.run_pipeline(db, None, cancel, progress)
            except scanner.Cancelled:
                result = {"errors": ["stopped by user"], "not_connected": []}
            except scanner.DriveDisconnected as e:
                result = {"errors": [f"drive disconnected: {e}"], "not_connected": []}
            finally:
                signal.signal(signal.SIGINT, prev)
                stop.set()
                t.join(2)
            for e in result.get("errors", []):
                print("PROBLEM:", e)
            for n in result.get("not_connected", []):
                print("Drive not connected:", n)
        _print_summary(db)
        if args.report:
            from . import reports

            print("CSV report: ", reports.export_csv(db))
            print("HTML report:", reports.export_html(db))
        db.backup("cli", only_if_changed=False)
    finally:
        db.close()
        lock.close()
    return 0


def cmd_summary(_: argparse.Namespace) -> int:
    from .db import open_or_recover

    db, _msg = open_or_recover()
    _print_summary(db)
    db.close()
    return 0


def cmd_report(_: argparse.Namespace) -> int:
    from . import reports
    from .db import open_or_recover

    db, _msg = open_or_recover()
    print("CSV report: ", reports.export_csv(db))
    print("HTML report:", reports.export_html(db))
    db.close()
    return 0


def cmd_sources(_: argparse.Namespace) -> int:
    from . import scanner
    from .db import open_or_recover

    db, _msg = open_or_recover()
    for s in scanner.source_status(db):
        state = "connected" if s["connected"] else "NOT CONNECTED"
        print(f"#{s['id']} {s['volume_name_at_add']}/{s['root_relpath']} [{state}] {s['path'] or ''} {s['message']}")
    db.close()
    return 0


def cmd_doctor(_: argparse.Namespace) -> int:
    from . import doctor

    checks = doctor.run_checks()
    print(doctor.format_checks(checks))
    return 1 if any(c.status == doctor.FAIL for c in checks) else 0


def cmd_mactest(args: argparse.Namespace) -> int:
    from . import mactest

    return mactest.main(args.out, args.app)


def cmd_selftest(args: argparse.Namespace) -> int:
    from . import doctor

    r = doctor.run_selftest(use_exiftool=not args.no_exiftool)
    print("\n".join(r.lines))
    print(f"({r.seconds:.1f}s)")
    return 0 if r.ok else 1


def cmd_diagnostics(args: argparse.Namespace) -> int:
    from . import doctor
    from .db import open_or_recover

    db, _msg = open_or_recover()
    names = bool(getattr(args, "with_names", False))
    p = doctor.diagnostics_bundle(db, include_names=names)
    db.close()
    print("Diagnostics bundle:", p)
    print("You can send this file to whoever is helping you. It contains logs, but no passwords, "
          "tokens or photo contents" + (", and file names are included." if names else
                                       "; file and folder names are replaced by codes."))
    return 0


# --------------------------------------------------------------------------- Google commands


def _open_ledger_exclusive() -> tuple[Any, Any]:
    from .db import open_or_recover

    lock = _acquire_lock()
    if lock is None:
        print("The Photo Mover app is running. Use the app, or quit it first, then run this again.")
        raise SystemExit(4)
    db, msg = open_or_recover()
    if msg:
        print("NOTE:", msg)
    return db, lock


def cmd_setup_client(args: argparse.Namespace) -> int:
    from .auth import AuthError, save_client_config

    if not args.paths:
        print("Usage: python -m photomover setup-client ~/Downloads/client_secret_XXXX.json")
        return 2
    try:
        text = Path(args.paths[0]).expanduser().read_text(encoding="utf-8")
        save_client_config(text)
    except (OSError, UnicodeDecodeError) as e:
        print(f"Could not read that file: {e}")
        return 2
    except AuthError as e:
        print(f"That file can't be used: {e}")
        return 2
    print(f"Google client file installed at {config.client_secret_path()}. Next: python -m photomover signin")
    return 0


def _print_account(a: dict[str, Any]) -> None:
    if not a["client"]:
        print("Google client file: MISSING -", a["client_error"])
        return
    print("Google client file: OK", a.get("client_hint") or "")
    if not a["signed_in"]:
        print("Signed in: NO", ("- " + a["error"]) if a.get("error") else "")
        return
    print("Signed in as:", a["email"], "" if a["domain_ok"] else f"  (WARNING: not a @{a['expected_domain']} account)")
    print("Confirmed for upload:", "yes" if a["confirmed"] else "NO")
    if a["missing_scopes"]:
        print("Missing permissions:", ", ".join(a["missing_scopes"]), "- sign in again and allow everything")
    print("Keychain:", a.get("keychain"))


def cmd_account(_: argparse.Namespace) -> int:
    from .auth import AuthManager
    from .db import open_or_recover

    db, _msg = open_or_recover()
    a = AuthManager(db).status()
    _print_account(a)
    db.close()
    return 0 if a["signed_in"] and a["confirmed"] else 1


def _ask_confirm(auth: Any, email: str) -> bool:
    print()
    print("=" * 70)
    print(f"  Photos will be uploaded to the Google account:  {email}")
    print("=" * 70)
    try:
        ans = input(f"Type the email address again to confirm ({email}): ").strip()
    except EOFError:
        ans = ""
    if ans.lower() != email.lower():
        print("Not confirmed. Nothing will be uploaded until you confirm (run 'signin' again or use the app).")
        return False
    auth.confirm(ans)
    print("Confirmed.")
    return True


def cmd_signin(args: argparse.Namespace) -> int:
    from .auth import AuthError, AuthManager, cli_sign_in

    db, lock = _open_ledger_exclusive()
    try:
        auth = AuthManager(db)
        try:
            email = cli_sign_in(auth, open_browser=not args.no_browser)
        except AuthError as e:
            print(f"Sign-in failed: {e}")
            return 2
        print("Signed in as", email)
        a = auth.status()
        if not a["domain_ok"]:
            print(f"WARNING: this is not a @{a['expected_domain']} account.")
        if a["missing_scopes"]:
            print("Google didn't grant every permission. Sign in again and tick every box.")
            return 2
        return 0 if (a["confirmed"] or _ask_confirm(auth, email)) else 1
    finally:
        db.close()
        lock.close()


def cmd_signout(_: argparse.Namespace) -> int:
    from .auth import AuthManager

    db, lock = _open_ledger_exclusive()
    try:
        AuthManager(db).sign_out()
        print("Signed out. The sign-in was removed from the Keychain. Upload progress is kept.")
        return 0
    finally:
        db.close()
        lock.close()


def _client(db: Any, auth: Any) -> Any:
    from .photos_api import PhotosClient
    from .quota import QuotaCounter

    return PhotosClient(auth.token_provider(), QuotaCounter(db))


def cmd_plan(args: argparse.Namespace) -> int:
    from . import planner
    from .auth import AuthManager
    from .reports import human_bytes as hb

    db, lock = _open_ledger_exclusive()
    try:
        auth = AuthManager(db)
        online = auth.status()["signed_in"]
        if not online:
            print("Not signed in: planning offline (no storage check or speed test).")
        client = _client(db, auth) if online else None
        p = planner.dry_run(db, client, run_speed_test=online and not args.no_speed_test)
        e = p["estimate"]
        print()
        print(f" To upload:        {e['files']:,} files ({e['items']:,} items), {hb(e['bytes'])}")
        print(f" Albums:           {p['albums']['count']:,}" + (f" ({len(p['albums']['split'])} split into parts)"
                                                                 if p['albums']['split'] else ""))
        r = e["requests"]
        print(f" Google requests:  {r['total']:,} (uploads {r['uploads']:,}, album adds {r['batch_create']:,}, "
              f"new albums {r['albums']:,}, verify {r['verify']:,})")
        print(f" Daily limit:      {r['daily_limit']:,}/day -> about {max(1, math.ceil(e['quota_days']))} day(s)")
        if p.get("speed") and p["speed"].get("bytes_per_s"):
            print(f" Upload speed:     {hb(p['speed']['bytes_per_s'])}/s")
        if e.get("estimated_seconds"):
            print(f" Estimated time:   about {e['estimated_seconds'] / 3600:.1f} hours")
        print(f" Google storage:   {p['storage']['message']}")
        if client is not None:
            client.close()
        return 0
    finally:
        db.close()
        lock.close()


def cmd_upload(args: argparse.Namespace) -> int:
    from . import checklist, uploader
    from .auth import AuthManager
    from .notify import Notifier
    from .reports import human_bytes as hb

    db, lock = _open_ledger_exclusive()
    try:
        auth = AuthManager(db)
        ok, why = auth.ready_to_upload()
        if not ok:
            print("Can't upload yet:", why)
            print("Run: python -m photomover signin")
            return 2
        print(f"Uploading to {auth.email}. Press Ctrl+C once to stop safely (progress is saved).")
        if db.get_settings().get("pmset_disksleep") and sys.platform == "darwin":
            okp, err = checklist.apply_pmset(db)
            if not okp:
                print("Disk-sleep setting not changed:", err)
        from .db import BackupTimer

        client = _client(db, auth)
        timer = BackupTimer(db)
        timer.start()
        up = uploader.Uploader(db, client, auth, notify=Notifier(db), account=auth.email)
        prev = signal.getsignal(signal.SIGINT)

        def on_int(*_: Any) -> None:
            print("\nStopping safely... (this can take up to a minute)", file=sys.stderr)
            threading.Thread(target=up.stop, daemon=True).start()

        signal.signal(signal.SIGINT, on_int)
        up.start()
        last = ""
        try:
            while up.running:
                up.join(2.0)
                sn = up.snapshot()
                pn = uploader.progress_numbers(db) if int(time.time()) % 10 < 2 else None
                line = (f"\r  {sn['phase']:<15} {hb(sn['session']['bytes'])} this run, {sn['session']['files_done']:,} "
                        f"files, {hb(sn['speed_bps'] or 0)}/s")
                if pn:
                    line += f", {pn['percent']:.1f}% overall"
                if sn["message"] and sn["phase"] not in ("uploading",):
                    line += " - " + sn["message"][:60]
                if line != last:
                    sys.stderr.write(line[:150].ljust(150)[:150])
                    sys.stderr.flush()
                    last = line
        finally:
            timer.stop()
            signal.signal(signal.SIGINT, prev)
            if db.get_kv("pmset_previous"):
                checklist.restore_pmset(db)
            client.close()
        sys.stderr.write("\n")
        db.backup("cli", only_if_changed=False)
        print(f"Upload ended ({up.stop_reason}).")
        _print_summary(db)
        return 0
    finally:
        db.close()
        lock.close()


def cmd_verify(_: argparse.Namespace) -> int:
    from . import verify
    from .auth import AuthManager

    db, lock = _open_ledger_exclusive()
    try:
        auth = AuthManager(db)
        ok, why = auth.ready_to_upload()
        if not ok:
            print("Can't verify yet:", why)
            return 2
        from .db import BackupTimer

        client = _client(db, auth)
        timer = BackupTimer(db)
        timer.start()
        try:
            r = verify.verify(db, client)
        finally:
            timer.stop()
            client.close()
            db.backup("cli", only_if_changed=False)
        print("Checked:", r)
        fs = verify.final_summary(db)
        print(fs["message"])
        return 0 if fs["state"] == "green" else 1
    finally:
        db.close()
        lock.close()


def cmd_retry(_: argparse.Namespace) -> int:
    from . import verify

    db, lock = _open_ledger_exclusive()
    try:
        n = verify.retry_failed(db)
        print(f"{n:,} failed file(s) will be tried again on the next upload.")
        return 0
    finally:
        db.close()
        lock.close()


# --------------------------------------------------------------------------- UI server


def _acquire_lock() -> Any | None:
    """Single instance: returns an open locked file, or None if another instance runs."""
    import fcntl

    config.ensure_dirs()
    f = open(config.lock_path(), "a+")  # noqa: SIM115 - held for the process lifetime
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _url_file() -> Path:
    return config.home_dir() / "app.url"


def _open_browser(url: str) -> None:
    from . import mac

    if not mac.open_url(url):
        log.warning("Could not open the browser automatically; use the link printed in this window.")


def _alive(url: str, timeout: float = 1.0) -> bool:
    """Is a Photo Mover server answering at this app.url?"""
    import urllib.parse

    try:
        port = urllib.parse.urlsplit(url).port
        if not port:
            return False
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


BACKGROUND_ENV = "PHOTOMOVER_BACKGROUND_CHILD"
# How long a new start waits for a Photo Mover that is still starting or stopping (a Quit during
# an upload can take up to about a minute and a half: uploads 45 s, jobs 30 s, backup).
LOCK_WAIT_S = 120
WAIT_NOTICE_S = 2.0  # after this long with no window, show a notification


def _launch_background(args: argparse.Namespace) -> int:
    """Start the server as its own background process, open the window, and return.

    Closing the Terminal/Ubuntu window (or the browser) then no longer stops anything: only
    Quit inside Photo Mover does. The server keeps the single-instance lock itself."""
    import subprocess

    uf = _url_file()

    def show(url: str) -> int:
        if args.window:
            from . import window

            return window.run(url)
        if not args.no_browser:
            _open_browser(url)
        return 0

    if args.only_if_interrupted and not _upload_was_interrupted():
        return 0  # started at login: nothing to continue, so don't run in the background
    lock = _acquire_lock()
    if lock is None:
        # Already running (show it), still starting (wait for it), or still stopping after Quit
        # (wait until it has gone, then start afresh: opening it again right after Quit must work).
        deadline = time.monotonic() + LOCK_WAIT_S
        told = False
        while lock is None:
            url = uf.read_text().strip() if uf.exists() else ""
            if url and _alive(url):
                print("Photo Mover is already running in the background. Opening its window.")
                return 0 if args.only_if_interrupted else show(url)
            if time.monotonic() > deadline:
                print("Photo Mover is still starting or stopping. Wait a minute, then open it again.")
                return 1
            if not told and time.monotonic() > deadline - LOCK_WAIT_S + WAIT_NOTICE_S:
                told = True  # nothing on screen yet: say why, so nobody thinks it didn't open
                print("Photo Mover is still finishing closing. It opens by itself in a moment.")
                if args.window:
                    from . import mac

                    mac.notify("Photo Mover", "Still finishing closing. It opens by itself in a moment.")
            time.sleep(0.3)
            lock = _acquire_lock()
        log.info("The previous Photo Mover has finished stopping; starting a new one")
    lock.close()  # the background server takes the lock itself
    uf.unlink(missing_ok=True)
    console = config.logs_dir() / "server-console.log"
    cmd = [sys.executable, "-m", "photomover", "ui", "--no-browser"]
    if args.port:
        cmd += ["--port", str(args.port)]
    if args.verbose:
        cmd.append("-v")
    env = dict(os.environ, **{BACKGROUND_ENV: "1"})
    with console.open("ab") as out:
        proc = subprocess.Popen(cmd, cwd=str(Path(__file__).resolve().parent.parent), env=env,
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print(f"Photo Mover could not start (code {proc.returncode}).")
            with contextlib.suppress(OSError):
                print("".join(console.read_text(errors="replace").splitlines(keepends=True)[-15:]))
            print(f"Details: {logsetup.log_file()}")
            return 1
        url = uf.read_text().strip() if uf.exists() else ""
        if url and _alive(url):
            break
        time.sleep(0.2)
    else:
        print("Photo Mover is taking unusually long to start. Details:", logsetup.log_file())
        return 1
    print()
    print("=" * 70)
    print(f"  {config.APP_NAME} is running in the background.")
    print("  You can close this window: photos keep moving.")
    print("  To stop Photo Mover, click Quit inside Photo Mover.")
    print("  To open it again, start Photo Mover again (or use this link):")
    print(f"  {url}")
    print("=" * 70)
    return 0 if args.only_if_interrupted else show(url)


def _upload_was_interrupted() -> bool:
    """Read-only peek at the ledger: was an upload running when Photo Mover last stopped?"""
    import sqlite3

    path = config.home_dir() / "ledger.sqlite3"
    if not path.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            row = con.execute("SELECT value FROM kv WHERE key='upload_wanted'").fetchone()
        finally:
            con.close()
        return bool(row and row[0])
    except sqlite3.Error:
        return True  # can't tell: start, and let the app decide


def cmd_window(args: argparse.Namespace) -> int:
    """Open the app window for a Photo Mover that is already running."""
    uf = _url_file()
    url = uf.read_text().strip() if uf.exists() else ""
    if not url or not _alive(url):
        print("Photo Mover is not running.")
        return 1
    from . import window

    return window.run(url)


def cmd_ui(args: argparse.Namespace) -> int:
    import uvicorn

    from . import db as dbm
    from .app import clean_shutdown, create_app, schedule_auto_resume, startup_state, sync_login_item

    if getattr(args, "background", False) and not os.environ.get(BACKGROUND_ENV):
        return _launch_background(args)
    lock = _acquire_lock()
    if lock is None:
        try:
            url = _url_file().read_text().strip()
        except OSError:
            url = ""
        print("Photo Mover is already running.")
        if url:
            print("Opening it in your browser:", url)
            if not args.no_browser:
                _open_browser(url)
        return 0

    st = startup_state()
    st.background = bool(os.environ.get(BACKGROUND_ENV))
    timer = dbm.BackupTimer(st.db)
    timer.start()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", args.port or 0))
    st.port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{st.port}/?t={st.token}"
    uf = _url_file()
    uf.write_text(url)
    with contextlib.suppress(OSError):
        os.chmod(uf, 0o600)

    app = create_app(st)
    ucfg = uvicorn.Config(app, log_config=None, access_log=False, lifespan="off", timeout_keep_alive=30,
                          timeout_graceful_shutdown=3)
    server = uvicorn.Server(ucfg)

    def request_exit() -> None:
        st.stopping.set()
        server.should_exit = True

    st.shutdown_cb = request_exit
    # Ctrl+C / closing the Terminal: end the live-update streams first so shutdown is quick.
    orig_handle_exit = server.handle_exit

    def handle_exit(sig: int, frame: Any) -> None:
        if st.shutdown_reason == "Photo Mover was closed":  # not already set by Quit
            st.shutdown_reason = {signal.SIGINT: "stopped with Ctrl+C",
                                  signal.SIGTERM: "Photo Mover was closed (logout, restart or shutdown)",
                                  }.get(sig, "Photo Mover's window was closed")
        st.stopping.set()
        orig_handle_exit(sig, frame)
        # uvicorn re-raises the signal after its own shutdown, which for SIGTERM kills the process
        # before our clean shutdown (stop uploads, restore sleep settings, backup) can run.
        server._captured_signals.clear()

    server.handle_exit = handle_exit  # type: ignore[method-assign]
    # Closing the Terminal window sends SIGHUP: treat it like Quit (uvicorn doesn't handle it).
    with contextlib.suppress(AttributeError, ValueError):
        signal.signal(signal.SIGHUP, handle_exit)

    def announce() -> None:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        print()
        print("=" * 70)
        print(f"  {config.APP_NAME} {config.APP_VERSION} is running.")
        print("  Open this link if your browser didn't open by itself:")
        print(f"  {url}")
        print()
        if st.background:
            print("  Running in the background: closing windows doesn't stop it. Quit in the app stops it.")
        else:
            print("  Keep this window open while Photo Mover works.")
            print("  To quit: click 'Quit' in the app, or press Ctrl+C here.")
        print(f"  Logs: {logsetup.log_file()}")
        print("=" * 70)
        if st.recovery_message:
            print("NOTE:", st.recovery_message)
        sync_login_item(st)
        if schedule_auto_resume(st):
            print("  It was interrupted while moving photos: it continues by itself in a few seconds.")
        if not args.no_browser:
            _open_browser(url)

    threading.Thread(target=announce, name="announce", daemon=True).start()
    try:
        server.run(sockets=[sock])
    finally:
        # Once the Terminal window is closed, writing to it fails: never let that stop the shutdown.
        with contextlib.suppress(Exception):
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
        timer.stop()
        clean_shutdown(st)
        uf.unlink(missing_ok=True)
        with contextlib.suppress(Exception):
            lock.close()
        with contextlib.suppress(OSError):
            print("Photo Mover stopped. Progress is saved.")
    return 0


# --------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="photomover", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cli", action="store_true", help="terminal mode: add PATHs, scan, print summary")
    p.add_argument("--no-scan", action="store_true", help="with --cli: only print the summary")
    p.add_argument("--report", action="store_true", help="with --cli: also write CSV + HTML reports")
    p.add_argument("--no-browser", action="store_true", help="don't open the browser")
    p.add_argument("--background", action="store_true",
                   help="run the app in the background (closing the window doesn't stop it)")
    p.add_argument("--window", action="store_true", help="with --background: show the app window (Mac)")
    p.add_argument("--only-if-interrupted", action="store_true",
                   help="with --background: start only if an upload was interrupted (used at login)")
    p.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    p.add_argument("--no-exiftool", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-speed-test", action="store_true", help="with plan: skip the upload speed test")
    p.add_argument("--with-names", action="store_true",
                   help="with diagnostics: keep file and folder names (hidden by default)")
    p.add_argument("--out", help=argparse.SUPPRESS)  # mactest: results folder
    p.add_argument("--app", help=argparse.SUPPRESS)  # mactest: path of Photo Mover.app
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"{config.APP_NAME} {config.APP_VERSION}")
    p.add_argument("command", nargs="?", default=None,
                   help="ui (default), doctor, selftest, summary, report, sources, diagnostics, setup-client, signin, "
                        "signout, account, plan, upload, verify, retry, or a PATH with --cli")
    p.add_argument("paths", nargs="*", help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    commands = {"ui": cmd_ui, "doctor": cmd_doctor, "selftest": cmd_selftest, "summary": cmd_summary,
                "report": cmd_report, "sources": cmd_sources, "diagnostics": cmd_diagnostics,
                "setup-client": cmd_setup_client, "signin": cmd_signin, "signout": cmd_signout,
                "account": cmd_account, "plan": cmd_plan, "upload": cmd_upload, "verify": cmd_verify,
                "retry": cmd_retry, "window": cmd_window, "mactest": cmd_mactest}
    if args.cli:
        if args.command and args.command not in commands:
            args.paths = [args.command, *args.paths]
            args.command = None
        if args.command is None:
            args.command = "cli"
    cmd = args.command or "ui"
    if cmd not in commands and cmd != "cli":
        p.error(f"unknown command {cmd!r}")
    try:
        logsetup.setup(verbose=args.verbose, console=True)
    except OSError as e:
        print(f"Cannot create Photo Mover's data folder ({config.home_dir()}): {e}", file=sys.stderr)
        return 3
    try:
        if cmd == "cli":
            return cmd_cli(args)
        return commands[cmd](args)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130
    except LedgerUnavailable as e:
        log.error("%s", e)
        print(f"\n{e}", file=sys.stderr)
        return 5
    except Exception as e:
        log.exception("Fatal error")
        print(f"\nPhoto Mover hit an unexpected error: {type(e).__name__}: {e}", file=sys.stderr)
        print(f"Details are in the log: {logsetup.log_file()}", file=sys.stderr)
        print("Run 'python -m photomover doctor' (or the launcher with 'doctor') for help.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
