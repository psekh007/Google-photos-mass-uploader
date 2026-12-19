"""FastAPI app: local-only web UI + JSON API.

Security: binds 127.0.0.1 only; every request needs the per-launch secret token
(cookie set when the browser opens /?t=<token>, or X-PM-Token header); the Host header
must be localhost/127.0.0.1 (blocks DNS-rebinding attacks from web pages).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from . import (
    checklist,
    cleanup,
    config,
    doctor,
    fixers,
    logsetup,
    mac,
    media,
    planner,
    reports,
    scanner,
    verify,
)
from .auth import AuthError, AuthManager, save_client_config
from .db import FLAGS, REASONS, Database
from .jobs import JobBusy, JobManager
from .notify import Notifier
from .photos_api import ApiError, PhotosClient
from .quota import QuotaCounter
from .uploader import Uploader, progress_numbers, time_left

log = logging.getLogger("photomover.app")

# Set while an upload should be running: at Start, cleared when it finishes, when the user stops it
# or quits. Still set at the next start means Photo Mover was interrupted (power cut, restart,
# crash, window closed), so it continues by itself (setting auto_resume).
UPLOAD_WANTED = "upload_wanted"
AUTO_RESUME_DELAY = 15.0
AUTO_RESUME_GIVE_UP = 15 * 60  # keep trying this long (e.g. Wi-Fi still connecting after a restart)
AUTO_RESUME_RETRY = 30.0  # seconds between tries while it cannot continue yet

STATIC = Path(__file__).parent / "static"
COOKIE = "pm_token"


@dataclass
class AppState:
    db: Database
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    jobs: JobManager = field(default_factory=JobManager)
    recovery_message: str | None = None
    unclean_previous_exit: bool = False
    port: int = 0
    shutdown_cb: Any = None
    # Why the server is stopping (recorded with the upload run): set by Quit or by a signal.
    shutdown_reason: str = "Photo Mover was closed"
    background: bool = False  # running without a window/Terminal (the window may come and go)
    auto_resume_at: float | None = None  # epoch seconds; the upload continues by itself then
    auto_resume_note: str = ""  # why it is still waiting (e.g. no internet yet)
    start_upload_cb: Any = None
    _summary_cache: tuple[float, dict[str, Any]] | None = None
    _sources_cache: tuple[float, list[dict[str, Any]]] | None = None
    _tools_cache: dict[str, Any] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _sources_refresh: threading.Lock = field(default_factory=threading.Lock)
    _summary_refresh: threading.Lock = field(default_factory=threading.Lock)
    _extra_refresh: threading.Lock = field(default_factory=threading.Lock)
    stopping: threading.Event = field(default_factory=threading.Event)
    auth: Any = None
    notifier: Any = None
    uploader: Any = None
    _client: Any = None
    _auth_cache: tuple[float, dict[str, Any]] | None = None
    _extra_cache: tuple[float, dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if self.auth is None:
            self.auth = AuthManager(self.db)
        if self.notifier is None:
            self.notifier = Notifier(self.db)

    def invalidate(self) -> None:
        with self._lock:
            self._summary_cache = None
            self._sources_cache = None
            self._auth_cache = None
            self._extra_cache = None

    @property
    def uploading(self) -> bool:
        return self.uploader is not None and self.uploader.running

    def busy_reason(self) -> str | None:
        if self.jobs.running:
            return f"Wait for the current task ({self.jobs.kind}) to finish, or stop it."
        if self.uploading:
            return "Stop the upload first."
        return None

    def client(self) -> PhotosClient:
        with self._lock:
            if self._client is None:
                self._client = PhotosClient(self.auth.token_provider(), QuotaCounter(self.db))
            return self._client

    def account(self) -> dict[str, Any]:
        with self._lock:
            c = self._auth_cache
            if c and time.time() - c[0] < 10:
                return c[1]
        a = self.auth.status()
        with self._lock:
            self._auth_cache = (time.time(), a)
        return a

    # These walk the whole ledger (about a second at 400,000 files), so they are cached and
    # computed by one caller at a time; others get the last answer meanwhile.
    def extra(self) -> dict[str, Any]:
        """Upload progress + verify summary (cached like the summary)."""
        ttl = 4.0 if self.uploading else (10.0 if self.jobs.running else 20.0)
        with self._lock:
            c = self._extra_cache
            if c and time.time() - c[0] < ttl:
                return c[1]
        got = self._extra_refresh.acquire(blocking=c is None, timeout=120 if c is None else -1)
        if not got and c is not None:
            return c[1]
        try:
            with self._lock:
                c2 = self._extra_cache
            if c2 and c2 is not c and time.time() - c2[0] < ttl:
                return c2[1]
            e = {"progress": progress_numbers(self.db, self.summary(max_age=ttl)),
                 "verify": verify.final_summary(self.db), "quota": QuotaCounter(self.db).snapshot()}
            with self._lock:
                self._extra_cache = (time.time(), e)
            return e
        finally:
            if got:
                self._extra_refresh.release()

    def summary(self, max_age: float | None = None) -> dict[str, Any]:
        ttl = 6.0 if self.jobs.running else (4.0 if self.uploading else 30.0)
        if max_age is not None:
            ttl = min(ttl, max_age)
        with self._lock:
            c = self._summary_cache
            if c and time.time() - c[0] < ttl:
                return c[1]
        got = self._summary_refresh.acquire(blocking=c is None, timeout=120 if c is None else -1)
        if not got and c is not None:
            return c[1]
        try:
            with self._lock:
                c2 = self._summary_cache
            if c2 and c2 is not c and time.time() - c2[0] < ttl:
                return c2[1]
            s = reports.summary(self.db)
            with self._lock:
                self._summary_cache = (time.time(), s)
            return s
        finally:
            if got:
                self._summary_refresh.release()

    def sources(self) -> list[dict[str, Any]]:
        with self._lock:
            c = self._sources_cache
            if c and time.time() - c[0] < 5.0:
                return c[1]
        # Single flight: one diskutil/drive probe at a time; others reuse the last answer.
        if not self._sources_refresh.acquire(blocking=c is None, timeout=60 if c is None else -1):
            return c[1] if c else []
        try:
            with self._lock:
                c2 = self._sources_cache
                if c2 and time.time() - c2[0] < 5.0:
                    return c2[1]
            s = scanner.source_status(self.db)
            with self._lock:
                self._sources_cache = (time.time(), s)
            return s
        finally:
            self._sources_refresh.release()

    def tools(self) -> dict[str, Any]:
        if self._tools_cache is None:
            self._tools_cache = media.describe_tools()
        return self._tools_cache


UPLOAD_PILL = {"preparing": "Preparing upload", "uploading": "Uploading", "pausing": "Pausing",
               "paused": "Paused", "waiting_drive": "Waiting for drive", "daily_limit": "Daily limit",
               "waiting_network": "Waiting for network", "signed_out": "Sign in again", "blocked": "Needs attention",
               "waiting_space": "Waiting for disk space", "retrying": "Uploading", "stopping": "Stopping",
               "error": "Needs attention", "waiting_google": "Google having problems",
               "waiting_scan": "Waiting for the scan", "pacing": "Adding large videos",
               "storage_full": "Google storage full"}


def status_pill(st: AppState, summary: dict[str, Any], sources: list[dict[str, Any]]) -> str:
    j = st.jobs.snapshot()
    if st.uploading:
        return UPLOAD_PILL.get(st.uploader.phase, "Uploading")
    if j["running"]:
        phase = j["progress"]["phase"]
        return {"scan": "Scanning", "analyze": "Analyzing", "hash": "Checking duplicates",
                "finalize": "Finishing scan", "verify": "Verifying", "plan": "Dry run"}.get(phase, "Working")
    if not sources:
        return "Add folders"
    if any(not s["connected"] for s in sources):
        return "Waiting for drive"
    if any(not s["readable"] for s in sources):
        return "Needs permission"
    if summary["analysis_pending"]:
        return "Scan incomplete"
    if summary["total_files"] == 0:
        return "Not scanned"
    v = st.extra()["verify"]
    if v["state"] == "green":
        return "Done"
    if st.uploader is not None and st.uploader.phase == "done":
        return "Upload finished"
    return "Ready"


def build_state(st: AppState) -> dict[str, Any]:
    summary = st.summary()
    sources = st.sources()
    out: dict[str, Any] = {
        "version": config.APP_VERSION,
        "status": status_pill(st, summary, sources),
        "job": st.jobs.snapshot(),
        "summary": summary,
        "sources": sources,
        "tools": st.tools(),
        "recovery_message": st.recovery_message,
        "unclean_previous_exit": st.unclean_previous_exit,
        "home": str(config.home_dir()),
        "platform": sys.platform,
        "reasons": REASONS,
        "flags": FLAGS,
        "account": st.account(),
        "upload": st.uploader.snapshot() if st.uploader is not None else None,
        "pmset_pending": bool(st.db.get_kv("pmset_previous")),
        "upload_during_scan": bool(st.db.get_settings().get("upload_during_scan")),
        "background": st.background,
        "auto_resume_in": (max(0, round(st.auto_resume_at - time.time())) if st.auto_resume_at else None),
        "auto_resume_note": st.auto_resume_note if st.auto_resume_at else "",
        **st.extra(),
    }
    try:
        out["time_left"] = time_left(st.db, out["progress"], out["quota"], out["upload"])
    except Exception:  # noqa: BLE001 - an estimate must never break the screen
        log.debug("time-left estimate failed", exc_info=True)
        out["time_left"] = None
    return out


def create_app(st: AppState) -> FastAPI:
    app = FastAPI(title="Photo Mover", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.pm = st

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        host = (request.headers.get("host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost", "testserver"):
            return JSONResponse({"error": "forbidden host"}, status_code=403)
        if request.url.path == "/oauth/callback":
            return await call_next(request)  # protected by the single-use OAuth state instead
        if request.url.path == "/google-setup":
            return await call_next(request)  # the setup guide: a static help page, opened in the browser
        tok = request.query_params.get("t") or request.cookies.get(f"{COOKIE}_{st.port}") or request.headers.get("x-pm-token")
        if not tok or not secrets.compare_digest(tok, st.token):
            if request.url.path in ("/", "/index.html"):
                return HTMLResponse(
                    "<h2>Photo Mover</h2><p>This page needs the link printed in the Terminal window "
                    "(it contains a security code). Close this tab and use that link, or restart "
                    "Photo Mover.</p>", status_code=403)
            return JSONResponse({"error": "missing or wrong token"}, status_code=403)
        try:
            resp: Response = await call_next(request)
        except Exception as e:  # last-resort: never show a blank error page
            log.exception("Unhandled error on %s", request.url.path)
            return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
        if request.query_params.get("t"):
            resp.set_cookie(f"{COOKIE}_{st.port}", st.token, httponly=True, samesite="strict")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------------------------------------------------------------- pages
    @app.get("/")
    async def index() -> Response:
        return FileResponse(STATIC / "index.html")

    @app.get("/google-setup")
    async def google_setup() -> Response:
        return FileResponse(STATIC / "google-setup.html")

    @app.get("/static/{name}")
    async def static(name: str) -> Response:
        if not re.fullmatch(r"[A-Za-z0-9_\-]+\.(js|css|svg|png)", name):
            raise HTTPException(404)
        p = STATIC / name
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p)

    # ---------------------------------------------------------------- state
    @app.get("/api/state")
    async def api_state() -> dict[str, Any]:
        return await run_in_threadpool(build_state, st)

    @app.get("/api/stream")
    async def api_stream(request: Request) -> StreamingResponse:
        async def gen():  # type: ignore[no-untyped-def]
            while not st.stopping.is_set():
                if await request.is_disconnected():
                    break
                try:
                    data = await run_in_threadpool(build_state, st)
                    yield f"data: {json.dumps(data, default=str)}\n\n"
                except Exception as e:
                    log.exception("state stream error")
                    yield f"data: {json.dumps({'stream_error': str(e)})}\n\n"
                await asyncio.sleep(1.0)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})

    # ---------------------------------------------------------------- sources
    @app.post("/api/sources/pick")
    async def api_pick() -> dict[str, Any]:
        paths, err = await run_in_threadpool(mac.choose_folders)
        results = []
        for p in paths:
            r = await run_in_threadpool(scanner.add_source, st.db, p)
            results.append(asdict(r))
        st.invalidate()
        return {"error": err, "results": results}

    @app.post("/api/sources/add")
    async def api_add(body: dict[str, Any]) -> dict[str, Any]:
        path = str(body.get("path") or "")
        if not path:
            raise HTTPException(400, "path required")
        if mac.is_wsl():  # test mode on a Windows PC: accept C:\... paths too
            path = mac.windows_to_wsl_path(path)
        r = await run_in_threadpool(scanner.add_source, st.db, path)
        st.invalidate()
        return asdict(r)

    @app.post("/api/sources/{sid}/remove")
    async def api_remove(sid: int) -> dict[str, Any]:
        if st.busy_reason():
            raise HTTPException(409, st.busy_reason())
        await run_in_threadpool(scanner.remove_source, st.db, sid)
        st.invalidate()
        return {"ok": True}

    @app.get("/api/sources/{sid}/tree")
    async def api_tree(sid: int) -> dict[str, Any]:
        rows = await run_in_threadpool(reports.folder_tree, st.db, sid)
        excl_rows = await run_in_threadpool(
            st.db.query, "SELECT relpath FROM exclusions WHERE source_id=?", (sid,))
        excl = [r["relpath"] for r in excl_rows]
        return {"folders": rows, "exclusions": excl}

    @app.post("/api/sources/{sid}/exclusions")
    async def api_exclusions(sid: int, body: dict[str, Any]) -> dict[str, Any]:
        if st.busy_reason():
            raise HTTPException(409, st.busy_reason())
        rel = body.get("exclusions") or []
        if not isinstance(rel, list):
            raise HTTPException(400, "exclusions must be a list")
        await run_in_threadpool(scanner.set_exclusions, st.db, sid, [str(x) for x in rel])
        # Duplicates may change when folders are (un)excluded.
        await run_in_threadpool(scanner.finalize, st.db, [sid])
        st.invalidate()
        return {"ok": True}

    # ---------------------------------------------------------------- jobs
    def _done(_outcome: dict[str, Any]) -> None:
        st.invalidate()
        if _outcome["kind"] == "scan":
            mac.notify("Photo Mover", _outcome["message"][:200])
        if _outcome["kind"] == "gather" and _outcome.get("result"):
            _outcome["message"] = _outcome["result"].get("message") or _outcome["message"]
        if _outcome["kind"] == "verify" and _outcome.get("result"):
            st.notifier("verify", "Photo Mover: verification finished", _outcome["result"].get("message", ""))

    @app.post("/api/scan")
    async def api_scan(body: dict[str, Any] | None = None) -> dict[str, Any]:
        ids = (body or {}).get("source_ids")
        if st.uploading:
            raise HTTPException(409, "Stop the upload before scanning (scanning reads the same drive).")

        def job(cancel: threading.Event, progress: scanner.Progress) -> Any:
            return scanner.run_pipeline(st.db, ids, cancel, progress)

        try:
            st.jobs.start("scan", job, _done)
        except JobBusy as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.post("/api/selftest")
    async def api_selftest() -> dict[str, Any]:
        if st.uploading:
            raise HTTPException(409, "Stop the upload before running the self-test.")
        def job(cancel: threading.Event, progress: scanner.Progress) -> Any:
            progress.set(phase="selftest", message="Running self-test")
            r = doctor.run_selftest()
            return {"ok": r.ok, "lines": r.lines, "seconds": r.seconds}

        try:
            st.jobs.start("selftest", job, _done)
        except JobBusy as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.get("/api/selftest/result")
    async def api_selftest_result() -> dict[str, Any]:
        last = st.jobs.last
        if not last or last.get("kind") != "selftest":
            return {"available": False, "running": st.jobs.running and st.jobs.kind == "selftest"}
        return {"available": True, **(last.get("result") or {}), "message": last.get("message")}

    @app.post("/api/cancel")
    async def api_cancel() -> dict[str, Any]:
        return {"cancelled": st.jobs.cancel()}

    # ---------------------------------------------------------------- files & reports
    @app.get("/api/files")
    async def api_files(category: str = "wont", limit: int = 100, offset: int = 0) -> dict[str, Any]:
        limit = max(1, min(limit, 1000))
        try:
            rows, total = await run_in_threadpool(reports.list_files, st.db, category, limit, max(0, offset))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"files": rows, "total": total}

    @app.post("/api/report")
    async def api_report() -> dict[str, Any]:
        csv_p = await run_in_threadpool(reports.export_csv, st.db)
        html_p = await run_in_threadpool(reports.export_html, st.db)
        st.db.event("report_exported", f"Reports saved: {csv_p.name}, {html_p.name}")
        return {"csv": str(csv_p), "html": str(html_p), "csv_name": csv_p.name, "html_name": html_p.name}

    @app.get("/api/download/{kind}/{name}")
    async def api_download(kind: str, name: str) -> Response:
        base = {"report": config.reports_dir(), "diag": config.diagnostics_dir()}.get(kind)
        if base is None or not re.fullmatch(r"[A-Za-z0-9_\-.]+", name) or name.startswith("."):
            raise HTTPException(404)
        p = base / name
        if not p.is_file():
            raise HTTPException(404)
        inline = name.endswith(".html")
        return FileResponse(p, filename=None if inline else name,
                            media_type="text/html" if inline else None)

    @app.post("/api/reveal")
    async def api_reveal(body: dict[str, Any]) -> dict[str, Any]:
        """Show a file of ours in Finder (only inside ~/PhotoMover)."""
        p = Path(str(body.get("path") or "")).resolve()
        home = config.home_dir()
        if home not in p.parents and p != home:
            raise HTTPException(400, "only Photo Mover files can be revealed")
        if sys.platform == "darwin":
            subprocess.run(["open", "-R", str(p)], check=False, timeout=10)
            return {"ok": True}
        return {"ok": False, "path": str(p)}

    # ---------------------------------------------------------------- troubleshooting
    @app.get("/api/doctor")
    async def api_doctor() -> dict[str, Any]:
        checks = await run_in_threadpool(doctor.run_checks, True)
        st._tools_cache = None
        return {"checks": [asdict(c) for c in checks], "text": doctor.format_checks(checks)}

    @app.post("/api/diagnostics")
    async def api_diag() -> dict[str, Any]:
        p = await run_in_threadpool(doctor.diagnostics_bundle, st.db)
        return {"path": str(p), "name": p.name}

    @app.get("/api/logs")
    async def api_logs(lines: int = 300) -> dict[str, Any]:
        return {"lines": logsetup.tail(max(10, min(lines, 2000))), "file": str(logsetup.log_file())}

    @app.get("/api/timeline")
    async def api_timeline(limit: int = 200) -> dict[str, Any]:
        return {"events": await run_in_threadpool(st.db.recent_events, max(1, min(limit, 1000)))}

    @app.get("/api/settings")
    async def api_settings_get() -> dict[str, Any]:
        return {"settings": await run_in_threadpool(st.db.get_settings), "defaults": config.DEFAULT_SETTINGS}

    @app.post("/api/settings")
    async def api_settings_set(body: dict[str, Any]) -> dict[str, Any]:
        # The upload-while-scanning switch may be flipped any time (it only matters at Start).
        if st.jobs.running and set(body or {}) - {"upload_during_scan"}:
            raise HTTPException(409, "Stop the current scan before changing settings.")
        return await run_in_threadpool(_apply_settings, body)

    def _apply_settings(body: dict[str, Any]) -> dict[str, Any]:
        errors: dict[str, str] = {}
        before = st.db.get_settings()
        locked_while_uploading = {"album_mode", "work_dir", "min_dimension", "use_mtime_fallback", "hash_all_files"}
        for k, v in body.items():
            err, v = validate_setting(k, v)
            if err:
                errors[k] = err
                continue
            if st.uploading and k in locked_while_uploading and v != before.get(k):
                errors[k] = "can't change while uploading (stop first)"
                continue
            st.db.set_setting(k, v)
        after = st.db.get_settings()
        changed = sorted(k for k in after if after[k] != before.get(k))
        result: dict[str, Any] = {"settings": after, "errors": errors, "changed": changed, "reclassified": 0}
        if changed:
            st.db.event("settings_changed", "Changed: " + ", ".join(f"{k}={after[k]}" for k in changed
                                                                   if k != "ntfy_topic"))
        if "start_at_login" in changed or "auto_resume" in changed:
            sync_login_item(st)
        if config.PREFLIGHT_SETTINGS & set(changed):
            # Re-decide from what's already in the ledger: no need to re-read the drive.
            result["reclassified"] = scanner.reclassify(st.db)["changed"]
        if st.uploader is not None:
            st.uploader.settings = after
            if not after.get("concurrency_auto", True):
                st.uploader.concurrency = int(after.get("concurrency") or 3)
            st.uploader._update_rate()
        st.invalidate()
        return result

    # ---------------------------------------------------------------- Google account
    @app.get("/api/auth")
    async def api_auth() -> dict[str, Any]:
        st._auth_cache = None
        return await run_in_threadpool(st.account)

    @app.post("/api/auth/client")
    async def api_auth_client(body: dict[str, Any]) -> dict[str, Any]:
        text = str(body.get("json") or "")
        if len(text) > 100_000:
            raise HTTPException(400, "That file is too big to be a Google client file.")
        try:
            await run_in_threadpool(save_client_config, text)
        except AuthError as e:
            raise HTTPException(400, str(e)) from e
        st.db.event("client_saved", "Google OAuth client file saved")
        st.invalidate()
        return {"ok": True}

    @app.post("/api/auth/start")
    async def api_auth_start() -> dict[str, Any]:
        if st.uploading:
            raise HTTPException(409, "Stop the upload before signing in again.")
        try:
            url = await run_in_threadpool(st.auth.begin, f"http://127.0.0.1:{st.port}/oauth/callback")
        except AuthError as e:
            raise HTTPException(400, str(e)) from e
        return {"url": url}

    @app.get("/oauth/callback")
    async def oauth_callback(state: str = "", code: str | None = None, error: str | None = None) -> Response:
        try:
            email = await run_in_threadpool(st.auth.complete, state, code, error)
            msg, ok = f"Signed in as {email}. Go back to the Photo Mover tab to confirm the account.", True
        except AuthError as e:
            msg, ok = f"Sign-in didn't work: {e}", False
        st.invalidate()
        import html as _html
        color = "#1a7f37" if ok else "#c62828"
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>Photo Mover</title><body style='font:16px "
            "-apple-system,system-ui,sans-serif;padding:48px;max-width:640px'><h2>Photo Mover</h2>"
            f"<p style='color:{color}'>{_html.escape(msg)}</p><p>You can close this tab.</p>"
            "<script>setTimeout(()=>window.close(),4000)</script></body>")

    @app.post("/api/auth/confirm")
    async def api_auth_confirm(body: dict[str, Any]) -> dict[str, Any]:
        try:
            await run_in_threadpool(st.auth.confirm, str(body.get("email") or ""))
        except AuthError as e:
            raise HTTPException(400, str(e)) from e
        st.invalidate()
        return {"ok": True}

    @app.post("/api/auth/signout")
    async def api_auth_signout() -> dict[str, Any]:
        if st.uploading:
            raise HTTPException(409, "Stop the upload first.")
        await run_in_threadpool(st.auth.sign_out)
        st.invalidate()
        return {"ok": True}

    @app.post("/api/auth/test")
    async def api_auth_test() -> dict[str, Any]:
        return await run_in_threadpool(connection_test, st)

    # ---------------------------------------------------------------- plan / dry run
    @app.post("/api/plan")
    async def api_plan(body: dict[str, Any] | None = None) -> dict[str, Any]:
        if st.uploading:
            raise HTTPException(409, "The upload is running; its live estimate is on the Overview.")
        speed = bool((body or {}).get("speed_test", True))
        online = st.account().get("signed_in")

        def job(cancel: threading.Event, progress: scanner.Progress) -> Any:
            progress.set(phase="plan", message="Planning albums, checking storage and Wi-Fi speed")
            return planner.dry_run(st.db, st.client() if online else None, run_speed_test=speed and bool(online))

        try:
            st.jobs.start("plan", job, _done)
        except JobBusy as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.get("/api/plan")
    async def api_plan_get() -> dict[str, Any]:
        plan = await run_in_threadpool(st.db.get_kv, "last_plan")
        return {"plan": plan}

    @app.get("/api/albums")
    async def api_albums(limit: int = 500) -> dict[str, Any]:
        return {"albums": await run_in_threadpool(planner.album_list, st.db, max(1, min(limit, 20000)))}

    @app.get("/api/checklist")
    async def api_checklist() -> dict[str, Any]:
        def build() -> list[dict[str, Any]]:
            online = st.account().get("signed_in")
            return checklist.build(st.db, st.auth, st.sources(), st.client() if online else None,
                                   QuotaCounter(st.db))
        return {"items": await run_in_threadpool(build)}

    # ---------------------------------------------------------------- upload controls
    @app.post("/api/upload/start")
    async def api_upload_start() -> dict[str, Any]:
        if st.jobs.running and not (st.jobs.kind == "scan" and st.db.get_settings().get("upload_during_scan")):
            raise HTTPException(409, f"Wait for the current task ({st.jobs.kind}) to finish.")
        if st.uploading:
            return {"ok": True, "already": True}
        ok, why = await run_in_threadpool(st.auth.ready_to_upload)
        if not ok:
            raise HTTPException(400, why)
        if not st.sources():
            raise HTTPException(400, "Add folders and scan them first.")
        return await run_in_threadpool(_start_upload)

    def _start_upload() -> dict[str, Any]:
        settings = st.db.get_settings()
        note = ""
        if settings.get("pmset_disksleep") and mac.IS_MAC:
            okp, err = checklist.apply_pmset(st.db)
            if not okp:
                note = f"Disk-sleep setting not changed ({err}); caffeinate still keeps disks awake."

        def finished(reason: str) -> None:
            st.invalidate()
            if reason == "finished" or reason.startswith("error"):
                st.db.set_kv(UPLOAD_WANTED, None)
            if st.db.get_kv("pmset_previous"):
                checklist.restore_pmset(st.db)

        def scan_gate() -> frozenset[int] | None:
            jobs = st.jobs
            if not (jobs.running and jobs.kind == "scan"):
                return None
            pending = jobs.progress.listing_pending
            if pending is None:  # the scan is just starting: treat every folder as not listed yet
                return frozenset(int(r["id"]) for r in st.db.query("SELECT id FROM sources"))
            return pending

        st.uploader = Uploader(st.db, st.client(), st.auth, notify=st.notifier, account=st.auth.email,
                               on_done=finished, scan_gate=scan_gate)
        st.uploader.start()
        st.auto_resume_at = None
        st.db.set_kv(UPLOAD_WANTED, "1")  # until it finishes or the user stops it
        st.invalidate()
        return {"ok": True, "note": note}

    st.start_upload_cb = _start_upload

    @app.post("/api/upload/pause")
    async def api_upload_pause() -> dict[str, Any]:
        if not st.uploading:
            raise HTTPException(409, "No upload is running.")
        st.uploader.pause()
        return {"ok": True}

    @app.post("/api/upload/resume")
    async def api_upload_resume() -> dict[str, Any]:
        if not st.uploading:
            return await api_upload_start()
        st.uploader.resume()
        return {"ok": True}

    @app.post("/api/upload/try-big-now")
    async def api_upload_try_big_now() -> dict[str, Any]:
        if not st.uploading:
            raise HTTPException(409, "No upload is running.")
        return {"ok": st.uploader.try_big_now()}

    @app.post("/api/upload/auto-cancel")
    async def api_upload_auto_cancel() -> dict[str, Any]:
        st.auto_resume_at = None
        st.db.set_kv(UPLOAD_WANTED, None)
        st.db.event("auto_resume_cancelled", "Continuing by itself was cancelled")
        return {"ok": True}

    @app.post("/api/upload/stop")
    async def api_upload_stop() -> dict[str, Any]:
        st.auto_resume_at = None
        st.db.set_kv(UPLOAD_WANTED, None)  # the user stopped it: don't continue by itself
        if not st.uploading:
            return {"ok": True}
        await run_in_threadpool(st.uploader.stop)
        return {"ok": True}

    @app.post("/api/upload/speed")
    async def api_upload_speed(body: dict[str, Any]) -> dict[str, Any]:
        upd: dict[str, Any] = {}
        for k in ("bandwidth_limit_mbps", "concurrency", "concurrency_auto"):
            if k in body:
                upd[k] = body[k]
        return await run_in_threadpool(_apply_settings, upd)

    # ---------------------------------------------------------------- verify / retry / history
    @app.post("/api/verify")
    async def api_verify() -> dict[str, Any]:
        if st.uploading:
            raise HTTPException(409, "Verify runs after the upload (stop or let it finish first).")
        ok, why = await run_in_threadpool(st.auth.ready_to_upload)
        if not ok:
            raise HTTPException(400, why)

        def job(cancel: threading.Event, progress: scanner.Progress) -> Any:
            return verify.verify(st.db, st.client(), cancel, progress)

        try:
            st.jobs.start("verify", job, _done)
        except JobBusy as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.get("/api/cleanup/fixed")
    async def api_cleanup_fixed_counts() -> dict[str, Any]:
        return await run_in_threadpool(cleanup.counts, st.db)

    @app.post("/api/cleanup/fixed")
    async def api_cleanup_fixed() -> dict[str, Any]:
        """Gather uploaded date-fixed copies into one album (Photo Mover never deletes anything)."""
        if st.uploading:
            raise HTTPException(409, "Stop the upload first.")
        ok, why = await run_in_threadpool(st.auth.ready_to_upload)
        if not ok:
            raise HTTPException(400, why)

        def job(cancel: threading.Event, progress: scanner.Progress) -> Any:
            return cleanup.gather_fixed_copies(st.db, st.client(), cancel, progress)

        try:
            st.jobs.start("gather", job, _done)
        except JobBusy as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.get("/api/verify/summary")
    async def api_verify_summary() -> dict[str, Any]:
        return await run_in_threadpool(verify.final_summary, st.db)

    @app.post("/api/retry")
    async def api_retry() -> dict[str, Any]:
        if st.uploading:
            raise HTTPException(409, "Stop the upload first, or wait for it to finish.")
        n = await run_in_threadpool(verify.retry_failed, st.db)
        st.invalidate()
        return {"queued": n}

    @app.post("/api/fix/videos")
    async def api_fix_videos(body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "")
        if action not in ("split", "reencode", "skip"):
            raise HTTPException(400, "action must be split, reencode or skip")
        res = await run_in_threadpool(_apply_settings, {"big_video_action": action})
        tools = await run_in_threadpool(fixers.tools_status)
        n = st.db.scalar("SELECT COUNT(*) FROM files WHERE status='needs_fix' AND reason='too_big_video'")
        return {**res, "videos": n, "tools": tools}

    @app.get("/api/runs")
    async def api_runs(limit: int = 100) -> dict[str, Any]:
        rows = await run_in_threadpool(st.db.query, "SELECT * FROM runs ORDER BY id DESC LIMIT ?",
                                       (max(1, min(limit, 1000)),))
        return {"runs": [dict(r) for r in rows]}

    @app.post("/api/notify/test")
    async def api_notify_test() -> dict[str, Any]:
        return await run_in_threadpool(st.notifier.send, "test", "Photo Mover", "Test notification", True)

    @app.post("/api/pmset/restore")
    async def api_pmset_restore() -> dict[str, Any]:
        ok, err = await run_in_threadpool(checklist.restore_pmset, st.db)
        return {"ok": ok, "error": err}

    @app.post("/api/shutdown")
    async def api_shutdown() -> dict[str, Any]:
        # Quit in the app is a deliberate stop: don't continue by itself next time.
        st.shutdown_reason = "quit in Photo Mover"
        st.db.set_kv(UPLOAD_WANTED, None)
        st.stopping.set()  # ends live-update streams so the server can close promptly
        if st.shutdown_cb:
            threading.Timer(0.3, st.shutdown_cb).start()
        return {"ok": True}

    return app


# --------------------------------------------------------------------------- server runner


def sync_login_item(st: AppState) -> str:
    """Photo Mover.app on a Mac: keep the "continue after a restart" login item in line with settings."""
    app_path = os.environ.get("PHOTOMOVER_APP_BUNDLE")
    if not (mac.IS_MAC and app_path):
        return "not an app"
    s = st.db.get_settings()
    try:
        return mac.sync_login_agent(bool(s.get("start_at_login", True) and s.get("auto_resume", True)), app_path)
    except Exception as e:
        log.warning("Login item update failed: %s", e)
        return f"failed: {e}"


def schedule_auto_resume(st: AppState, delay: float = AUTO_RESUME_DELAY) -> bool:
    """After an interruption, continue the upload by itself once it can (with a countdown first)."""
    if not st.db.get_settings().get("auto_resume", True) or not st.db.get_kv(UPLOAD_WANTED):
        return False
    st.auto_resume_at = time.time() + delay
    st.auto_resume_note = ""
    st.db.event("auto_resume", f"Photo Mover was interrupted while moving photos; it continues by itself in "
                f"{int(delay)} seconds (Cancel to stop that).")
    give_up = time.monotonic() + AUTO_RESUME_GIVE_UP

    def run() -> None:
        nonlocal give_up
        while not st.stopping.is_set():
            at = st.auto_resume_at
            if at is None:
                return  # cancelled, or the user started it already
            if time.time() < at:
                time.sleep(0.5)
                continue
            if st.uploading:
                st.auto_resume_at = None
                return
            why = ""
            if st.jobs.running:
                why = "waiting for the current task to finish"
            else:
                try:
                    ok, why = st.auth.ready_to_upload()
                    if ok and not st.sources():
                        ok, why = False, "no folders added"
                    if ok:
                        st.auto_resume_at = None
                        st.db.event("auto_resumed", "Continuing where it left off")
                        st.start_upload_cb()
                        return
                except Exception as e:  # never let this thread die silently
                    log.exception("Auto-resume failed")
                    why = f"{type(e).__name__}: {e}"
            try:
                needs_person = not st.auth.status().get("confirmed")
            except Exception:
                needs_person = False
            if needs_person:  # waiting for the person to sign in or confirm: never give up on that
                give_up = time.monotonic() + AUTO_RESUME_GIVE_UP
            if time.monotonic() > give_up:
                st.auto_resume_at = None
                st.db.event("auto_resume_gave_up", f"Could not continue by itself: {why}. Press Continue.",
                            level="warning")
                return
            st.auto_resume_note = why
            st.auto_resume_at = time.time() + AUTO_RESUME_RETRY  # try again shortly (e.g. the internet is still connecting)

    threading.Thread(target=run, name="auto-resume", daemon=True).start()
    return True


def startup_state(db_path: Path | None = None) -> AppState:
    from .db import open_or_recover

    config.ensure_dirs()
    db, msg = open_or_recover(db_path)
    st = AppState(db=db, recovery_message=msg)
    flag = config.home_dir() / "running.flag"
    if flag.exists():
        st.unclean_previous_exit = True
        db.event("unclean_exit", "Photo Mover did not shut down cleanly last time (crash, force quit or "
                 "power loss). Your progress is safe: the ledger is crash-proof.", level="warning")
        if db.get_kv("pmset_previous"):
            db.event("pmset", "The 'keep the drive awake' setting is still on from last time; it is put back "
                     "automatically when you quit Photo Mover normally.", level="warning")
    flag.write_text(str(os.getpid()))
    return st


def validate_setting(k: str, v: Any) -> tuple[str | None, Any]:
    """(error, cleaned value)."""
    if k not in config.DEFAULT_SETTINGS:
        return "unknown setting", v
    default = config.DEFAULT_SETTINGS[k]
    if isinstance(default, bool):
        if not isinstance(v, bool):
            return "must be true/false", v
        return None, v
    if isinstance(default, int):
        try:
            v = int(v)
        except (TypeError, ValueError):
            return "must be a number", v
        lo, hi = config.SETTING_RANGES.get(k, (0, 10_000))
        if not lo <= v <= hi:
            return f"must be between {lo} and {hi}", v
        return None, v
    v = str(v if v is not None else "").strip()
    if k in config.SETTING_CHOICES and v not in config.SETTING_CHOICES[k]:
        return "must be one of " + ", ".join(config.SETTING_CHOICES[k]), v
    pat = config.SETTING_PATTERNS.get(k)
    if pat and not re.fullmatch(pat, v):
        return "invalid format", v
    if k == "work_dir" and v:
        pth = Path(v).expanduser()
        if not pth.is_absolute():
            return "must be a full path like /Users/you/PhotoWork", v
        why = fixers.work_dir_problem(pth)
        if why:
            return why, v
    return None, v


def connection_test(st: AppState) -> dict[str, Any]:
    """Sign-in works? Photos accepts us? Storage? (Uses 1 API request.)"""
    out: dict[str, Any] = {"steps": []}

    def step(name: str, ok: bool, detail: str) -> None:
        out["steps"].append({"name": name, "ok": ok, "detail": detail})

    try:
        st.auth.access_token(force_refresh=True)
        step("Google sign-in", True, f"Signed in as {st.auth.email}")
    except AuthError as e:
        step("Google sign-in", False, str(e))
        return out
    c = st.client()
    try:
        c.probe()
        step("Google Photos", True, "Photos accepts uploads from this account")
    except ApiError as e:
        hint = {"not_enabled": " Turn on the Photos Library API (How to set up Google, step 2).",
                "permission": " Turn on Google Photos for the account (How to set up Google, step 5)."}.get(e.kind, "")
        step("Google Photos", False, f"{e.args[0][:300]}{hint}")
    except Exception as e:
        step("Google Photos", False, str(e))
    try:
        sq = c.storage_quota()
        chk = planner.storage_check(sq, int(st.extra()["progress"]["remaining_bytes"]))
        step("Storage", chk["state"] in ("ok", "tight"), chk["message"])
    except Exception as e:
        step("Storage", True, f"Couldn't check (optional): {str(e)[:200]}")
    out["ok"] = all(x["ok"] for x in out["steps"])
    st.db.event("connection_test", "; ".join(f"{x['name']}: {'OK' if x['ok'] else x['detail']}"
                                              for x in out["steps"]))
    return out


def clean_shutdown(st: AppState) -> None:
    log.info("Shutting down (%s)", st.shutdown_reason)
    st.auto_resume_at = None
    if st.uploading:
        st.uploader.stop(wait=45, reason=st.shutdown_reason)
    if st.db.get_kv("pmset_previous"):
        checklist.restore_pmset(st.db)
    st.jobs.cancel()
    st.jobs.join(timeout=30)
    st.db.backup("exit")
    st.db.close()
    (config.home_dir() / "running.flag").unlink(missing_ok=True)
