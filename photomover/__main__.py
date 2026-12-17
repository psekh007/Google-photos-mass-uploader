"""Entry point.

  python -m photomover                 start the app (opens the browser)
  python -m photomover --cli [PATH..]  add PATHs (optional), scan everything, print the summary
  python -m photomover doctor          check the setup and explain how to fix problems
  python -m photomover selftest        run the full pipeline on generated test files
  python -m photomover summary|report|sources|diagnostics
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import socket
import sys
import threading
import time
import webbrowser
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
        ("Won't upload / needs fix", s["wont_upload"]["count"], s["wont_upload"]["bytes"]),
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


def cmd_selftest(args: argparse.Namespace) -> int:
    from . import doctor

    r = doctor.run_selftest(use_exiftool=not args.no_exiftool)
    print("\n".join(r.lines))
    print(f"({r.seconds:.1f}s)")
    return 0 if r.ok else 1


def cmd_diagnostics(_: argparse.Namespace) -> int:
    from . import doctor
    from .db import open_or_recover

    db, _msg = open_or_recover()
    p = doctor.diagnostics_bundle(db)
    db.close()
    print("Diagnostics bundle:", p)
    print("You can send this file to whoever is helping you. It contains logs and file paths, "
          "but no passwords, tokens or photo contents.")
    return 0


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
    try:
        if not webbrowser.open(url):
            raise RuntimeError("webbrowser.open returned False")
    except Exception as e:
        log.warning("Could not open browser automatically: %s", e)
        if sys.platform == "darwin":
            with contextlib.suppress(Exception):
                import subprocess

                subprocess.run(["open", url], check=False, timeout=10)


def cmd_ui(args: argparse.Namespace) -> int:
    import uvicorn

    from . import db as dbm
    from .app import clean_shutdown, create_app, startup_state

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
        st.stopping.set()
        orig_handle_exit(sig, frame)

    server.handle_exit = handle_exit  # type: ignore[method-assign]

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
        print("  Keep this window open while Photo Mover works.")
        print("  To quit: click 'Quit' in the app, or press Ctrl+C here.")
        print(f"  Logs: {logsetup.log_file()}")
        print("=" * 70)
        if st.recovery_message:
            print("NOTE:", st.recovery_message)
        if not args.no_browser:
            _open_browser(url)

    threading.Thread(target=announce, name="announce", daemon=True).start()
    try:
        server.run(sockets=[sock])
    finally:
        timer.stop()
        clean_shutdown(st)
        uf.unlink(missing_ok=True)
        with contextlib.suppress(Exception):
            lock.close()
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
    p.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    p.add_argument("--no-exiftool", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"{config.APP_NAME} {config.APP_VERSION}")
    p.add_argument("command", nargs="?", default=None,
                   help="ui (default), doctor, selftest, summary, report, sources, diagnostics, or a PATH with --cli")
    p.add_argument("paths", nargs="*", help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    commands = {"ui": cmd_ui, "doctor": cmd_doctor, "selftest": cmd_selftest, "summary": cmd_summary,
                "report": cmd_report, "sources": cmd_sources, "diagnostics": cmd_diagnostics}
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
