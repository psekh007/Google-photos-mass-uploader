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

from . import config, doctor, logsetup, mac, media, reports, scanner
from .db import FLAGS, REASONS, Database
from .jobs import JobBusy, JobManager

log = logging.getLogger("photomover.app")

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
    _summary_cache: tuple[float, dict[str, Any]] | None = None
    _sources_cache: tuple[float, list[dict[str, Any]]] | None = None
    _tools_cache: dict[str, Any] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _sources_refresh: threading.Lock = field(default_factory=threading.Lock)
    stopping: threading.Event = field(default_factory=threading.Event)

    def invalidate(self) -> None:
        with self._lock:
            self._summary_cache = None
            self._sources_cache = None

    def summary(self) -> dict[str, Any]:
        ttl = 4.0 if self.jobs.running else 30.0
        with self._lock:
            c = self._summary_cache
            if c and time.time() - c[0] < ttl:
                return c[1]
        s = reports.summary(self.db)
        with self._lock:
            self._summary_cache = (time.time(), s)
        return s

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


def status_pill(st: AppState, summary: dict[str, Any], sources: list[dict[str, Any]]) -> str:
    j = st.jobs.snapshot()
    if j["running"]:
        phase = j["progress"]["phase"]
        return {"scan": "Scanning", "analyze": "Analyzing", "hash": "Checking duplicates",
                "finalize": "Finishing scan"}.get(phase, "Working")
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
    return "Ready"


def build_state(st: AppState) -> dict[str, Any]:
    summary = st.summary()
    sources = st.sources()
    return {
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
        "account": None,  # Milestone 2
    }


def create_app(st: AppState) -> FastAPI:
    app = FastAPI(title="Photo Mover", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.pm = st

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        host = (request.headers.get("host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost", "testserver"):
            return JSONResponse({"error": "forbidden host"}, status_code=403)
        tok = request.query_params.get("t") or request.cookies.get(COOKIE) or request.headers.get("x-pm-token")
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
            resp.set_cookie(COOKIE, st.token, httponly=True, samesite="strict")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------------------------------------------------------------- pages
    @app.get("/")
    async def index() -> Response:
        return FileResponse(STATIC / "index.html")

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
        r = await run_in_threadpool(scanner.add_source, st.db, path)
        st.invalidate()
        return asdict(r)

    @app.post("/api/sources/{sid}/remove")
    async def api_remove(sid: int) -> dict[str, Any]:
        if st.jobs.running:
            raise HTTPException(409, "Stop the current scan first.")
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
        if st.jobs.running:
            raise HTTPException(409, "Stop the current scan first.")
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

    @app.post("/api/scan")
    async def api_scan(body: dict[str, Any] | None = None) -> dict[str, Any]:
        ids = (body or {}).get("source_ids")

        def job(cancel: threading.Event, progress: scanner.Progress) -> Any:
            return scanner.run_pipeline(st.db, ids, cancel, progress)

        try:
            st.jobs.start("scan", job, _done)
        except JobBusy as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.post("/api/selftest")
    async def api_selftest() -> dict[str, Any]:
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
        if st.jobs.running:
            raise HTTPException(409, "Stop the current scan before changing settings.")
        return await run_in_threadpool(_apply_settings, body)

    def _apply_settings(body: dict[str, Any]) -> dict[str, Any]:
        errors: dict[str, str] = {}
        before = st.db.get_settings()
        for k, v in body.items():
            if k not in config.DEFAULT_SETTINGS:
                errors[k] = "unknown setting"
                continue
            default = config.DEFAULT_SETTINGS[k]
            if isinstance(default, bool) and not isinstance(v, bool):
                errors[k] = "must be true/false"
                continue
            if isinstance(default, int) and not isinstance(default, bool):
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    errors[k] = "must be a number"
                    continue
                if v < 0 or v > 10000:
                    errors[k] = "out of range"
                    continue
            st.db.set_setting(k, v)
        after = st.db.get_settings()
        changed = sorted(k for k in after if after[k] != before.get(k))
        result: dict[str, Any] = {"settings": after, "errors": errors, "changed": changed, "reclassified": 0}
        if changed:
            st.db.event("settings_changed", "Changed: " + ", ".join(f"{k}={after[k]}" for k in changed))
        if {"min_dimension", "use_mtime_fallback"} & set(changed):
            # Re-decide from what's already in the ledger: no need to re-read the drive.
            result["reclassified"] = scanner.reclassify(st.db)["changed"]
        st.invalidate()
        return result

    @app.post("/api/shutdown")
    async def api_shutdown() -> dict[str, Any]:
        st.stopping.set()  # ends live-update streams so the server can close promptly
        if st.shutdown_cb:
            threading.Timer(0.3, st.shutdown_cb).start()
        return {"ok": True}

    return app


# --------------------------------------------------------------------------- server runner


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
    flag.write_text(str(os.getpid()))
    return st


def clean_shutdown(st: AppState) -> None:
    log.info("Shutting down")
    st.jobs.cancel()
    st.jobs.join(timeout=30)
    st.db.backup("exit")
    st.db.close()
    (config.home_dir() / "running.flag").unlink(missing_ok=True)
