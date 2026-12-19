"""Upload engine.

Two-step Library API flow: bytes -> upload token (raw for small files, resumable for big ones),
then mediaItems:batchCreate (max 50) into the planned album. Every state change is committed
to the ledger before the next step, so a crash, quit or power cut loses at most the chunk in
flight. Resume logic comes only from the ledger; Google is never listed.

Units of work: a file, or a "part" (a piece of a split / re-encoded video over 10 GB).

Threads: one controller (scheduling, pausing, waiting states, watchdog), up to N upload
workers, and one batchCreate worker.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import config, fixers, journal, mac, motion, planner, reports, scanner
from .auth import AuthError
from .db import Database, now_iso
from .photos_api import (
    ApiError,
    Cancelled,
    PhotosClient,
    SourceReadError,
    Throttle,
    Transfer,
    is_storage_message,
)
from .quota import QuotaCounter, QuotaExhausted

log = logging.getLogger("photomover.uploader")

MAX_CREATE_TRIES = 5
# Items waiting to be added to an album are held back until their album has a full batch of 50,
# the upload has moved past that album, or they have waited this long (tokens last 24 h).
CREATE_MAX_WAIT_S = 4 * 3600
CREATE_QUEUE_CAP = 3000  # stop starting uploads if this many items are waiting (Google not taking them)
CREATE_FAIL_BLOCK = 6  # consecutive failed album-adds before pausing with "needs attention"
# Circuit breaker: this many server/timeout errors within 10 minutes, on at least 2 different
# files, with no successful upload in between, means Google is having problems - not the files.
OUTAGE_ERRORS = 5
OUTAGE_WAIT_MIN = 60.0  # first pause when Google looks down; doubles up to OUTAGE_WAIT_MAX
OUTAGE_WAIT_MAX = 900.0
REJECT_TRIES = 2
LOOKUP_MAX_PAGES = 250  # an album holds at most 20,000 items = 200 pages of 100  # re-uploads for an item Google rejects for a reason that isn't temporary


# ---------------------------------------------------------------------------- units


@dataclass
class Unit:
    kind: str  # file | part
    id: int
    file_id: int
    source_id: int
    relpath: str
    name: str  # file name Google will see
    album_id: int | None
    status: str
    row: dict[str, Any]
    part: dict[str, Any] | None = None
    path: str | None = None  # what we actually upload (source, date-fixed copy or piece)
    size: int = 0
    token: str | None = None
    token_at: float = 0.0
    create_tries: int = 0
    transfer: Transfer = field(default_factory=Transfer)
    stage: str = "queued"

    @property
    def key(self) -> tuple[str, int]:
        return (self.kind, self.id)

    @property
    def label(self) -> str:
        if self.part:
            return f"{self.relpath} (piece {self.part['part_index']}/{self.part['part_count']})"
        return self.relpath


def _iso_age(ts: str | None) -> float:
    if not ts:
        return 1e12
    try:
        return (dt.datetime.now().astimezone() - dt.datetime.fromisoformat(ts)).total_seconds()
    except ValueError:
        return 1e12


def backoff_seconds(attempt: int, retry_after: float | None = None) -> float:
    if retry_after:
        return min(900.0, retry_after + random.uniform(0, 2))
    base = min(900.0, 2.0 ** min(attempt, 10))
    return base * random.uniform(0.5, 1.5)


# ---------------------------------------------------------------------------- engine


class Uploader:
    def __init__(self, db: Database, client: PhotosClient, auth: Any = None,
                 notify: Callable[[str, str, str], None] | None = None, keep_awake: bool = True,
                 stall_seconds: float = config.STALL_SECONDS, account: str | None = None,
                 on_done: Callable[[str], None] | None = None, journal_path: Any = None,
                 scan_gate: Callable[[], frozenset[int] | None] | None = None) -> None:
        self.db = db
        # Upload while scanning: returns None when no scan is running, else the ids of sources the
        # scan hasn't finished listing yet. While a scan runs, only files that can't turn out to be
        # duplicates are picked (see _scan_filter).
        self.scan_gate = scan_gate or (lambda: None)
        self._scan_was_active = False
        self._last_scan_plan = 0.0
        self._scan_plan_cost = 0.0
        self.client = client
        self.auth = auth
        self.notify = notify or (lambda kind, title, msg: None)
        self.journal_path = journal_path  # None = the real journal (~/PhotoMover/journal)
        self.keep_awake = keep_awake
        self.stall_seconds = stall_seconds
        self.account = account
        self.on_done = on_done
        self.stop_reason: str | None = None
        self._stop_why = "stopped by user"
        self.quota = client.quota if isinstance(client.quota, QuotaCounter) else QuotaCounter(db)
        self.settings = db.get_settings()
        self.throttle = Throttle(0)
        self._lock = threading.RLock()
        self._pause = threading.Event()
        self._stop = threading.Event()
        self._abort = threading.Event()  # cancels in-flight byte streams (Stop)
        self._chunk_pause = threading.Event()  # resumable uploads stop at the next chunk
        self._thread: threading.Thread | None = None
        self._workers: dict[tuple[str, int], threading.Thread] = {}
        self._inflight: dict[tuple[str, int], Unit] = {}
        self._create_q: deque[Unit] = deque()
        self._create_thread: threading.Thread | None = None
        self._not_before: dict[tuple[str, int], float] = {}
        self._skip: set[tuple[str, int]] = set()
        self._create_fail_streak = 0
        self._create_rate_wait = 0.0
        self.pace = BigVideoPace(db)
        self._limit_tries = 0  # checks with Google while it limits new items (shown on screen)
        self._try_big_now = False  # the person pressed "Try now": the next large video skips the pace once
        self._limit_last = 0.0
        self._limit_next = 0.0
        self._last_batch: list[Unit] = []  # the batch being sent (named in rate-limit log lines)
        self._create_rate_since = 0.0  # when the current run of "too many requests" on creates began
        self._outage: list[tuple[float, Any]] = []
        self._outage_wait = 0.0
        self._datefix_retried: set[Any] = set()
        self._queue: deque[Unit] = deque()
        self._roots: dict[int, tuple[float, Any]] = {}
        self.phase = "idle"
        self.message = ""
        self.resume_at: str | None = None
        self.run_id: int | None = None
        self.started_at: float | None = None
        self.concurrency = int(self.settings.get("concurrency") or config.CONCURRENCY_START)
        self.stats = {"bytes": 0, "files_done": 0, "files_failed": 0, "pieces_done": 0, "errors": 0}
        self._window: dict[str, float] = {"t0": time.monotonic(), "bytes0": 0, "errors": 0, "prev_rate": 0.0}
        self._speed_samples: deque[tuple[float, int]] = deque(maxlen=120)
        try:  # typical upload speed, kept across restarts for the time-left estimate
            self.avg_bps = float(db.get_kv("avg_upload_bps") or 0)
        except (TypeError, ValueError):
            self.avg_bps = 0.0
        self._avg_saved = time.monotonic()
        self._last_progress = time.monotonic()
        self._moved = 0  # bytes actually sent over the network this run
        self._announced: str | None = None
        self._last_refill = 0.0
        self._recent_errors: deque[float] = deque(maxlen=200)
        self._waiting: tuple[str, float] | None = None  # (kind, recheck at monotonic)
        self._error_notified = 0.0
        self.awake = mac.KeepAwake()
        self.preparing: dict[str, Any] | None = None  # the big video being split ahead of its turn
        self._prep_thread: threading.Thread | None = None
        self._prep_backoff: dict[int, float] = {}  # part id -> monotonic time to try again

    # ------------------------------------------------------------------ controls
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            raise RuntimeError("Upload already running")
        self._stop.clear()
        self._abort.clear()
        self._pause.clear()
        self._chunk_pause.clear()
        self._thread = threading.Thread(target=self._main, name="uploader", daemon=True)
        self._thread.start()

    def pause(self) -> None:
        if self.running:
            self._pause.set()
            self._chunk_pause.set()
            self.db.event("paused", "Upload paused")

    def resume(self) -> None:
        self._pause.clear()
        self._chunk_pause.clear()
        with self._lock:
            self._waiting = None  # user asked to retry now (e.g. after fixing a permission)
            self._not_before.clear()
        if self.running:
            self.db.event("resumed", "Upload resumed")

    def stop(self, wait: float | None = None, reason: str = "stopped by user") -> None:
        if not self.running:
            return
        self._stop_why = reason
        self.db.event("stopping", f"Stop requested ({reason}): saving progress")
        self._stop.set()
        self._abort.set()
        self._chunk_pause.set()
        # Abandon uploads that are waiting on Google: the ledger already has everything needed
        # to resume (resumable sessions keep their confirmed offset). But never cut an album-add
        # (batchCreate) or album creation mid-way: a lost reply there costs re-uploads or makes a
        # duplicate empty album. The create thread finishes its current call, then stops.
        if not self._create_running():
            self.client.reset_connections()
        else:
            # Once the album-add in progress has its answer, cut the uploads still sending bytes
            # (otherwise a Quit waits for each in-flight file to finish: ~45 s on the real Mac).
            ct = self._create_thread

            def _cut_after_create() -> None:
                if ct is not None:
                    ct.join(timeout=600)
                if self._stop.is_set() and self._inflight:
                    self.client.reset_connections()

            threading.Thread(target=_cut_after_create, name="stop-cut", daemon=True).start()
        if wait:
            self.join(wait)

    def join(self, timeout: float | None = None) -> None:
        t = self._thread
        if t is not None:
            t.join(timeout)

    def set_speed(self, limit_mbps: float | None = None, concurrency: int | None = None,
                  auto: bool | None = None) -> None:
        if limit_mbps is not None:
            self.db.set_setting("bandwidth_limit_mbps", int(limit_mbps))
        if auto is not None:
            self.db.set_setting("concurrency_auto", bool(auto))
        if concurrency is not None:
            c = max(1, min(12, int(concurrency)))
            self.db.set_setting("concurrency", c)
            self.concurrency = c
        self.settings = self.db.get_settings()
        self._update_rate()

    # ------------------------------------------------------------------ main loop
    def _main(self) -> None:
        stop_reason = "finished"
        try:
            self._begin_run()
            stop_reason = self._loop()
        except Exception as e:
            log.exception("Uploader crashed")
            stop_reason = f"error: {type(e).__name__}: {e}"
            self._set_phase("error", f"Unexpected error: {e}. Progress is saved; press Resume or restart.")
        finally:
            self._finish_run(stop_reason)

    def _begin_run(self) -> None:
        self.started_at = time.time()
        self.settings = self.db.get_settings()
        self.concurrency = int(self.settings.get("concurrency") or config.CONCURRENCY_START)
        if not self.settings.get("concurrency_auto", True):
            self.concurrency = max(1, self.concurrency)
        with self.db.write() as c:
            cur = c.execute("INSERT INTO runs(started_at, mode, account) VALUES (?,?,?)",
                            (now_iso(), "upload", self.account))
            self.run_id = cur.lastrowid
        self.db.event("run_started", f"Upload started (to {self.account or 'Google'})")
        if self.keep_awake:
            self.awake.start()
        self._set_phase("preparing", "Planning albums and checking where we left off")
        # A snapshot before this run's changes (the first hour would otherwise have no backup).
        self.db.backup("run-start", only_if_changed=True)
        try:
            journal.catch_up(self.db, self.journal_path)
        except Exception:
            log.exception("Upload journal catch-up failed")
        # During a scan, keep albums Google already knows about as they are (incremental).
        self._scan_was_active = self.scan_gate() is not None
        planner.plan_albums(self.db, incremental=self._scan_was_active)
        self._last_scan_plan = time.monotonic()
        self._recover()
        try:
            motion.apply(self.db, self.settings)  # Live Photo pairs -> one motion photo each
        except Exception:
            log.exception("Live Photo pairing failed; photos and videos go up separately")
        try:
            fixers.clean_orphans(self.db, self.settings)
        except Exception:
            log.warning("Work-folder cleanup failed", exc_info=True)
        self._update_rate()
        if int(self.settings.get("prepare_ahead_pieces", 2)) > 0:
            self._prep_thread = threading.Thread(target=self._prepare_loop, name="prepare-ahead", daemon=True)
            self._prep_thread.start()

    def _finish_run(self, stop_reason: str) -> None:
        # Make sure nothing is left mid-air in memory: everything is already in the ledger.
        self._abort.set()
        # One shared deadline (joining each worker for 30 s in turn could take many minutes).
        deadline = time.monotonic() + 60
        if self._workers and not self._create_running():
            self.client.reset_connections()  # in-flight byte streams end now, not when the file is sent
        for t in list(self._workers.values()):
            t.join(timeout=max(0.1, deadline - time.monotonic()))
        if self._create_thread is not None:
            self._create_thread.join(timeout=max(5.0, deadline + 60 - time.monotonic()))
        alive = [t.name for t in [*self._workers.values(), self._create_thread] if t is not None and t.is_alive()]
        if alive:
            # Each is waiting on Google with a timeout; its result is recorded when it returns.
            log.warning("Still waiting on Google in %s; the run is recorded as ended", ", ".join(alive))
        if self.keep_awake:
            self.awake.stop()
        with self.db.write() as c:
            c.execute("UPDATE runs SET ended_at=?, bytes_uploaded=?, files_done=?, files_failed=?, requests=?, "
                      "stop_reason=? WHERE id=?",
                      (now_iso(), self.stats["bytes"], self.stats["files_done"], self.stats["files_failed"],
                       self.client.requests_sent, stop_reason, self.run_id))
        msg = (f"Upload run ended ({stop_reason}): {self.stats['files_done']} files, "
               f"{reports.human_bytes(self.stats['bytes'])} uploaded, {self.stats['files_failed']} failed.")
        self.db.event("run_ended", msg, level="info" if stop_reason == "finished" else "warning")
        if stop_reason == "finished":
            self._set_phase("done", msg)
            self.notify("finished", "Photo Mover: upload finished", msg)
        elif self.phase not in ("error",):
            self._set_phase("stopped", msg)
        self.stop_reason = stop_reason
        self.db.backup("run-end")
        if self.on_done is not None:
            try:
                self.on_done(stop_reason)
            except Exception:
                log.exception("on_done failed")

    def _loop(self) -> str:
        last_adapt = time.monotonic()
        while True:
            if self._stop.is_set():
                self._set_phase("stopping", "Stopping: saving progress")
                if self._google_limiting():
                    # Google is refusing new items: don't ask again on the way out. They stay in
                    # the ledger as uploaded and are added on the next run.
                    if self._create_running():
                        self._create_thread.join(timeout=600)  # type: ignore[union-attr]
                else:
                    self._flush_creates(force=True, final=True)
                return self._stop_why
            self._sample_speed()
            self._update_rate()
            self._maybe_flush_creates()
            self._expire_tokens()
            if self._pause.is_set():
                if not self._inflight:
                    self._set_phase("paused", "Paused. Press Resume to continue.")
                else:
                    self._set_phase("pausing", "Pausing: letting current files reach a safe point")
                time.sleep(0.3)
                continue
            if self._handle_waiting():
                time.sleep(0.5)
                continue
            scanning = self._scan_tick()
            if (not self._queue and len(self._inflight) < self.concurrency
                    and time.monotonic() - self._last_refill > 1.0):
                self._last_refill = time.monotonic()
                self._refill()
            started = self._schedule()
            busy = (bool(self._inflight) or self._create_running()
                    or (bool(self._create_q) and not self._big_gated()))
            if not started and not busy:
                if not self._queue and not self._refill():
                    if scanning:
                        # Nothing safe to send yet: the scan is still finding/fingerprinting files.
                        self._flush_creates(force=True)
                        self._set_phase("waiting_scan", "Still looking through your photos; more will start "
                                        "moving as soon as they are ready")
                        time.sleep(1.0)
                        continue
                    if self._only_disconnected_left():
                        if self._big_gated():  # keep adding what's already uploaded meanwhile
                            self._set_phase("pacing", "Adding the large videos that are already uploaded to "
                                            "Google Photos, a little at a time. Reconnect the drive so the "
                                            "remaining files can be uploaded too.")
                            time.sleep(1.0)
                            continue
                        self._wait("drive", 10, "Waiting for the drive to be reconnected")
                        continue
                    if self._not_before:
                        soonest = min(self._not_before.values()) - time.monotonic()
                        self._set_phase("retrying", f"Retrying some files in {max(1, int(soonest))}s")
                        time.sleep(min(2.0, max(0.2, soonest)))
                        if soonest <= 0:
                            self._not_before = {k: v for k, v in self._not_before.items() if v > time.monotonic()}
                        continue
                    if self._big_gated():
                        info = self.pacing_info() or {}
                        self._set_phase("pacing", "Adding the large videos to Google Photos at about "
                                        f"{info.get('rate_gb_per_hour', 0):.0f} GB per hour, so Google keeps "
                                        "accepting them. Nothing to do; it continues by itself.")
                        time.sleep(1.0)
                        continue
                    self._flush_creates(force=True, final=True)
                    if not self._create_q:
                        return "finished"
            if self._inflight and self.phase not in ("uploading",):
                self._set_phase("uploading", "")
                self._announced = None
            self._watchdog()
            if time.monotonic() - last_adapt > 30:
                self._adapt()
                last_adapt = time.monotonic()
            time.sleep(0.2)

    # ------------------------------------------------------------------ phase/waiting
    def _set_phase(self, phase: str, message: str, resume_at: str | None = None) -> None:
        with self._lock:
            changed = phase != self.phase
            self.phase, self.message, self.resume_at = phase, message, resume_at
        if changed:
            log.info("Phase: %s %s", phase, message)

    def _wait(self, kind: str, recheck_s: float, message: str, resume_at: str | None = None) -> None:
        with self._lock:
            first = self._announced != kind
            self._announced = kind
            self._waiting = (kind, time.monotonic() + recheck_s)
        phase = {"quota": "daily_limit", "network": "waiting_network", "drive": "waiting_drive",
                 "auth": "signed_out", "blocked": "blocked", "space": "waiting_space",
                 "google": "waiting_google", "storage": "storage_full"}.get(kind, kind)
        self._set_phase(phase, message, resume_at)
        if first:
            lvl = "warning"
            self.db.event({"quota": "quota_hit", "network": "network_lost", "drive": "drive_disconnected",
                           "auth": "signed_out", "blocked": "blocked", "space": "low_space",
                           "google": "google_problems", "storage": "storage_full"}.get(kind, kind),
                          message, level=lvl)
            if kind in ("quota", "drive", "network", "auth", "blocked", "google", "storage"):
                self.notify(kind, "Photo Mover", message)

    def _handle_waiting(self) -> bool:
        """True while we're waiting for something outside our control."""
        with self._lock:
            w = self._waiting
        if w is None:
            return False
        kind, at = w
        if time.monotonic() < at:
            return True
        ok = True
        if kind == "network":
            ok = self.client.probe_internet()
            if ok:
                self.client.reset_connections()
                self.db.event("network_back", "Internet connection is back; continuing")
            else:
                self._wait("network", 15, "Waiting for the internet connection to come back")
        elif kind == "quota":
            ok = self.quota.remaining(config.QUOTA_RESERVE // 2) > 0
            if not ok:
                self._wait_quota()
        elif kind == "auth":
            try:
                self.client.get_token(True)
                self.db.event("signed_in_again", "Google sign-in works again; continuing")
            except Exception:
                ok = False
                self._wait("auth", 60, "Google sign-in expired. Open Photo Mover > Setup and sign in again.")
        elif kind == "drive":
            self._roots.clear()
            ok = True  # the scheduler re-checks the drives
        elif kind in ("blocked", "space", "google", "storage"):
            ok = True  # retry once per interval
        if ok:
            with self._lock:
                self._waiting = None
        return not ok

    def _wait_quota(self, resume_at: dt.datetime | None = None) -> None:
        from .quota import next_reset
        r = resume_at or next_reset()
        local = r.astimezone()
        secs = max(60.0, (r - dt.datetime.now(r.tzinfo)).total_seconds())
        self._wait("quota", min(secs, 900), f"Daily Google limit reached - resuming automatically at "
                   f"{local.strftime('%a %H:%M')}", resume_at=local.isoformat())

    # ------------------------------------------------------------------ recovery
    def _recover(self) -> None:
        """Bring the ledger's in-between states back to something we can continue from."""
        safe = config.UPLOAD_TOKEN_SAFE_SECONDS
        reset = pend = 0
        for r in self.db.query("SELECT f.*, s.volume_uuid, s.root_relpath AS src_root FROM files f "
                               "JOIN sources s ON s.id=f.source_id WHERE f.status='uploaded_bytes'"):
            # A create that was sent but never confirmed goes through the album-add path even with an
            # old token: if Google says the token is used up, the album is checked before re-uploading.
            if r["upload_token"] and (_iso_age(r["upload_token_at"]) < safe or r["create_attempted_at"]):
                u = self._file_unit(dict(r))
                if u:
                    u.token, u.stage = r["upload_token"], "creating"
                    u.create_tries = 1 if r["create_attempted_at"] else 0
                    self._create_q.append(u)
                    pend += 1
                    continue
            self.db.set_status(r["id"], "queued", upload_token=None, upload_token_at=None,
                               create_attempted_at=None, session_url=None, bytes_sent=0)
            reset += 1
        for p in self.db.query("SELECT * FROM parts WHERE status='uploaded_bytes'"):
            f = self.db.one("SELECT f.*, s.volume_uuid, s.root_relpath AS src_root FROM files f "
                            "JOIN sources s ON s.id=f.source_id WHERE f.id=?", (p["file_id"],))
            if f and p["upload_token"] and (_iso_age(p["upload_token_at"]) < safe or p["create_attempted_at"]):
                u = self._part_unit(dict(f), dict(p))
                u.token, u.stage = p["upload_token"], "creating"
                u.create_tries = 1 if p["create_attempted_at"] else 0
                self._create_q.append(u)
                pend += 1
            else:
                self._upd_part(p["id"], status="pending", upload_token=None, upload_token_at=None,
                               create_attempted_at=None)
                reset += 1
        self._complete_parents()
        if reset or pend:
            self.db.event("recovered", f"Resuming: {pend} item(s) were uploaded but not yet added to the "
                          f"library; {reset} upload(s) restart (their Google token expired).")

    def _complete_parents(self) -> None:
        """A split/re-encoded file is done when all its pieces are."""
        for r in self.db.query(
                "SELECT f.id FROM files f WHERE f.status='uploading' AND EXISTS (SELECT 1 FROM parts p "
                "WHERE p.file_id=f.id) AND NOT EXISTS (SELECT 1 FROM parts p WHERE p.file_id=f.id AND "
                "p.status NOT IN ('done','verified'))"):
            ids = [x[0] for x in self.db.query("SELECT media_item_id FROM parts WHERE file_id=? "
                                                "ORDER BY part_index", (r["id"],))]
            with self.db.write():
                self.db.set_status(r["id"], "uploaded_bytes")
                f = self.db.one("SELECT flags FROM files WHERE id=?", (r["id"],))
                flags = _add_flag(f["flags"] if f else "", "fixed_via_derivatives")
                self.db.set_status(r["id"], "done", media_item_id=None, uploaded_at=now_iso(), flags=flags,
                                   last_error=None, verify_note=f"{len(ids)} piece(s)")
            self.stats["files_done"] += 1

    def _expire_tokens(self) -> None:
        """Tokens are valid for a day; if creation has been stuck that long, re-upload."""
        now = time.monotonic()
        if now - getattr(self, "_last_expire_check", 0) < 300:
            return
        self._last_expire_check = now
        with self._lock:
            keep: deque[Unit] = deque()
            for u in self._create_q:
                if u.token_at and time.time() - u.token_at > config.UPLOAD_TOKEN_SAFE_SECONDS:
                    self._requeue(u, "upload token expired before it could be used")
                else:
                    keep.append(u)
            self._create_q = keep

    # ------------------------------------------------------------------ candidates
    def _root(self, source_id: int) -> Any:
        now = time.monotonic()
        c = self._roots.get(source_id)
        if c and now - c[0] < 10:
            return c[1]
        s = self.db.one("SELECT * FROM sources WHERE id=?", (source_id,))
        root = scanner.source_root(self.db, s) if s else None
        self._roots[source_id] = (now, root)
        return root

    def _connected_sources(self) -> list[int]:
        return [r["id"] for r in self.db.query("SELECT id FROM sources WHERE enabled=1")
                if self._root(r["id"]) is not None]

    def _order_sql(self) -> str:
        if self.settings.get("upload_order") == "by_folder":
            return "f.source_id, f.relpath"
        # Photos first, small to large, then videos (spec). Within each size band, files of the
        # same album go together so album-adds go in full batches of 50 (each call costs a request).
        band = ("CASE WHEN f.size < 1000000 THEN 0 WHEN f.size < 3000000 THEN 1 WHEN f.size < 8000000 THEN 2 "
                "WHEN f.size < 25000000 THEN 3 WHEN f.size < 100000000 THEN 4 WHEN f.size < 1000000000 THEN 5 "
                "ELSE 6 END")
        return f"(f.media_kind='video'), {band}, f.album_id, f.size, f.id"

    def _refill(self) -> bool:
        """Load the next candidates into the in-memory queue. False if there is nothing to do."""
        conn = self._connected_sources()
        if not conn:
            return False
        busy = set(self._inflight) | {u.key for u in self._create_q} | self._skip
        now = time.monotonic()
        ids = ",".join(str(i) for i in conn)
        out: list[Unit] = []
        # 1) pieces of big videos already started
        for r in self.db.query(
                f"SELECT p.*, f.relpath AS f_relpath FROM parts p JOIN files f ON f.id=p.file_id "
                f"JOIN sources s ON s.id=f.source_id WHERE p.status IN ('pending','uploading') "
                f"AND f.status='uploading' AND s.enabled=1 AND f.source_id IN ({ids}) "
                f"{self._scan_filter(parts_only=True)}ORDER BY f.id, p.part_index LIMIT 50"):
            if ("part", r["id"]) in busy or self._not_before.get(("part", r["id"]), 0) > now:
                continue
            f = self.db.one("SELECT f.*, s.volume_uuid, s.root_relpath AS src_root FROM files f "
                            "JOIN sources s ON s.id=f.source_id WHERE f.id=?", (r["file_id"],))
            if f:
                out.append(self._part_unit(dict(f), dict(r)))
        # 2) files
        todo = planner.todo_where(self.settings, include_failed=False)
        scan_sql = self._scan_filter()
        skip_ids = [k[1] for k in busy if k[0] == "file"] + [
            k[1] for k, t in self._not_before.items() if k[0] == "file" and t > now]
        skip_sql = (f"AND f.id NOT IN ({','.join(str(int(i)) for i in skip_ids)}) " if skip_ids else "")
        rows = self.db.query(
            f"SELECT f.*, s.volume_uuid, s.root_relpath AS src_root FROM files f JOIN sources s "
            f"ON s.id=f.source_id WHERE {planner.ACTIVE} AND {todo} AND f.status <> 'uploaded_bytes' "
            f"AND f.source_id IN ({ids}) AND NOT EXISTS (SELECT 1 FROM parts p WHERE p.file_id=f.id "
            f"AND f.status='uploading') {scan_sql}"
            f"{skip_sql}ORDER BY (f.status='uploading') DESC, {self._order_sql()} LIMIT 400")
        for r in rows:
            k = ("file", r["id"])
            if k in busy or self._not_before.get(k, 0) > now:
                continue
            u = self._file_unit(dict(r))
            if u:
                out.append(u)
        with self._lock:
            self._queue = deque(out)
        return bool(out)

    def _scan_filter(self, parts_only: bool = False) -> str:
        """Extra SQL (on alias f) while a scan runs alongside the upload; '' otherwise.

        Safe to upload during a scan: files of sources whose listing is complete, already analyzed,
        and with a size no other file in the ledger has (a duplicate needs the exact same size, so
        such a file can't be one). Same-size files wait for the scan's fingerprint step."""
        pending = self.scan_gate()
        if pending is None:
            return ""
        if self.db.get_kv("journal_replay_pending"):
            return "AND 0 "  # a restored ledger is being reconciled by the scan: wait for it
        sql = (f"AND f.source_id NOT IN ({','.join(str(int(i)) for i in pending)}) " if pending else "")
        if parts_only:
            return sql
        sql += ("AND f.analyzed_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM files g WHERE g.size=f.size "
                "AND g.id<>f.id AND g.missing=0 AND g.is_excluded=0) ")
        if self.settings.get("album_mode") != "flat":
            sql += "AND f.album_id IS NOT NULL "
        return sql

    def _scan_tick(self) -> bool:
        """Keep albums planned while a scan adds files. True while a scan is running."""
        active = self.scan_gate() is not None
        now = time.monotonic()
        # Planning reads the whole ledger (seconds at 400,000 files): at most 1/6 of the time.
        if active and now - self._last_scan_plan > max(10.0, 5 * self._scan_plan_cost):
            self._last_scan_plan = now
            if self.settings.get("album_mode") != "flat" and self.db.scalar(
                    "SELECT 1 FROM files WHERE album_id IS NULL AND status='ready' AND analyzed_at IS NOT NULL "
                    "AND missing=0 AND is_excluded=0 LIMIT 1"):
                planner.plan_albums(self.db, incremental=True)
                self._scan_plan_cost = time.monotonic() - now
                self._last_scan_plan = time.monotonic()
        if active and not self._scan_was_active:
            with self._lock:
                self._queue.clear()  # loaded without the scan's rules
        if self._scan_was_active and not active:
            # The scan just ended: plan the rest and drop the gated queue so everything is eligible.
            log.info("Scan finished during the upload; planning albums for the remaining files")
            planner.plan_albums(self.db, incremental=True)
            with self._lock:
                self._queue.clear()
            self._last_refill = 0.0
        self._scan_was_active = active
        return active

    def _only_disconnected_left(self) -> bool:
        conn = set(self._connected_sources())
        todo = planner.todo_where(self.settings, include_failed=False)
        # Items whose bytes are already with Google (only the "add to library" step is left) don't
        # need the drive: the upload carries on with them while it is unplugged.
        for r in self.db.query(f"SELECT DISTINCT f.source_id FROM files f JOIN sources s ON s.id=f.source_id "
                               f"WHERE {planner.ACTIVE} AND {todo} AND f.status <> 'uploaded_bytes' "
                               "AND NOT (EXISTS (SELECT 1 FROM parts p WHERE p.file_id=f.id) AND NOT EXISTS "
                               "(SELECT 1 FROM parts p WHERE p.file_id=f.id "
                               "AND p.status IN ('pending','uploading','failed')))"):
            if r["source_id"] not in conn:
                return True
        return False

    def _file_unit(self, r: dict[str, Any]) -> Unit | None:
        name = os.path.basename(r["relpath"])
        if motion.PAIR_FLAG in (r.get("flags") or "").split(","):
            name = motion.upload_name(r["relpath"])  # the same name on every run (lost-reply check)
        return Unit("file", r["id"], r["id"], r["source_id"], r["relpath"], name, r["album_id"], r["status"],
                    r, size=int(r["size"]))

    def _part_unit(self, f: dict[str, Any], p: dict[str, Any]) -> Unit:
        name = fixers.part_name(os.path.basename(f["relpath"]), p)
        return Unit("part", p["id"], f["id"], f["source_id"], f["relpath"], name, f["album_id"], p["status"],
                    f, part=p, size=int(p["size"] or 0), path=p["work_path"])

    # ------------------------------------------------------------------ scheduling
    def _schedule(self) -> bool:
        started = False
        if len(self._create_q) > CREATE_QUEUE_CAP:  # Google isn't taking items now; don't pile up tokens
            return False
        while len(self._inflight) < max(1, self.concurrency) and not self._pause.is_set():
            with self._lock:
                if not self._queue:
                    break
                u = self._queue.popleft()
            if u.key in self._inflight or self._not_before.get(u.key, 0) > time.monotonic():
                continue
            if self._root(u.source_id) is None:
                continue
            if u.size >= BIG_CREATE_BYTES and self._big_backlog() >= 2 * self.pace.rate_gb() * 1e9:
                # Enough large videos already wait their turn to be added; uploading more now would
                # only let their upload tokens age (they expire after a day).
                self._defer(u, 300)
                continue
            with self._lock:
                self._inflight[u.key] = u
            t = threading.Thread(target=self._work, args=(u,), name=f"up-{u.kind}-{u.id}", daemon=True)
            self._workers[u.key] = t
            t.start()
            started = True
        # forget finished worker threads
        for k in [k for k, t in self._workers.items() if not t.is_alive()]:
            self._workers.pop(k, None)
        return started

    # ------------------------------------------------------------------ worker
    def _work(self, u: Unit) -> None:
        try:
            self._work_inner(u)
        except Exception as e:  # never let a worker die silently
            if self._abort.is_set():
                log.info("Stopped during %s (%s)", u.label, type(e).__name__)
                return
            log.exception("Worker crashed on %s", u.label)
            self._fail_attempt(u, f"internal error: {type(e).__name__}: {e}")
        finally:
            with self._lock:
                self._inflight.pop(u.key, None)

    def _work_inner(self, u: Unit) -> None:
        root = self._root(u.source_id)
        if root is None:
            self._defer(u, 10)
            return
        src = str(root / u.relpath)
        # The source must still be the file we scanned.
        try:
            st = os.stat(src)
        except FileNotFoundError:
            if self._drive_gone(u):
                return
            self._mark_changed(u, "file is no longer on the drive")
            return
        except OSError as e:
            if self._drive_gone(u):
                return
            self._fail_attempt(u, f"cannot read file info: {e.strerror or e}", reason="unreadable")
            return
        fat = (self.db.scalar("SELECT fs_type FROM sources WHERE id=?", (u.source_id,)) or "").lower()
        if st.st_size != int(u.row["size"]) or not scanner._same_mtime(
                float(u.row["mtime"]), st.st_mtime, any(x in fat for x in ("fat", "msdos"))):
            self._mark_changed(u, "file changed on the drive since the scan")
            return

        if u.kind == "file" and (u.row["status"] == "needs_fix"):
            self._start_big_video(u, src)
            return
        if u.kind == "file" and not u.row.get("upload_path") and self._too_big(u):
            self._skip.add(u.key)
            self.db.event("too_big", f"{u.relpath}: over Google's size limit; not uploading it as is "
                          "(rescan to re-check)", level="warning", file_id=u.id)
            return
        if u.kind == "file":
            self._begin_file(u)
        else:
            self._upd_part(u.id, status="uploading", attempts=int(u.part["attempts"] or 0))

        # What do we upload? the original, a date-fixed copy, or a video piece.
        path = src
        try:
            if u.kind == "part":
                u.stage = "preparing"
                path = self._ensure_piece(u, src)
            elif motion.PAIR_FLAG in (u.row.get("flags") or "").split(","):
                u.stage = "preparing"
                path = self._ensure_motion(u, src, root)
            elif fixers.needs_date_fix(u.row, self.settings):
                u.stage = "preparing"
                path = self._ensure_date_copy(u, src)
        except fixers.NeedSpace as e:
            self._defer(u, 60, back_to_queue=True)
            if not self._inflight or len(self._inflight) <= 1:
                self._wait("space", 60, f"Waiting for disk space on this Mac: {e}")
            return
        except Cancelled:
            self._paused_out(u)
            return
        except fixers.FixError as e:
            if u.kind == "part":
                self._fail_attempt(u, f"could not make the video piece: {e}", reason="fix_failed")
                return
            # The drive may have blinked while exiftool read it: that's not a reason to give up the
            # date for good. Wait for the drive / try once more before uploading the original.
            if self._drive_gone(u):
                return
            try:
                with open(src, "rb") as fh:
                    fh.read(1)
            except OSError as e2:
                log.info("Source not readable after a date-fix failure (%s); trying again later", e2)
                self._defer(u, 30)
                return
            if u.key not in self._datefix_retried:
                self._datefix_retried.add(u.key)
                log.info("Date fix failed for %s (%s); trying once more", u.relpath, e)
                self._defer(u, 20)
                return
            # Date fix failed twice with the drive fine: upload the original, note it.
            log.warning("Date fix failed for %s: %s", u.relpath, e)
            self.db.event("date_fix_failed", f"{u.relpath}: {e} - uploading the original", level="warning",
                          file_id=u.file_id)
            flags = _add_flag(u.row["flags"], "date_fix_skipped")
            with self.db.write() as c:
                c.execute("UPDATE files SET flags=?, upload_path=NULL WHERE id=?", (flags, u.id))
            u.row["flags"], u.row["upload_path"] = flags, None  # keep memory in step with the ledger
            path = src
        u.path = path
        try:
            size = os.path.getsize(path)
        except OSError as e:
            if self._drive_gone(u):
                return
            self._fail_attempt(u, f"cannot read file info: {e.strerror or e}", reason="unreadable")
            return
        u.size = size
        u.stage = "uploading"
        u.transfer = Transfer(last_progress=time.monotonic(), on_bytes=self._on_bytes)
        try:
            token = self._upload_bytes(u, path, size)
        except Cancelled:
            self._paused_out(u)
            return
        except _ChunkPause:
            self._paused_out(u)
            return
        except SourceReadError as e:
            if self._drive_gone(u):
                return
            self._fail_attempt(u, str(e), reason="unreadable")
            return
        except QuotaExhausted as e:
            self._requeue_soft(u)
            self._wait_quota(e.resume_at)
            return
        except AuthError as e:
            self._requeue_soft(u)
            self._on_auth_error(e)
            return
        except ApiError as e:
            if self._abort.is_set():
                self._paused_out(u)  # Stop pressed: not the file's fault
                return
            self._on_api_error(u, e)
            return
        # Got the token: persist it before anything else.
        u.token, u.token_at, u.stage = token, time.time(), "creating"
        with self.db.write():
            if u.kind == "file":
                self.db.set_status(u.id, "uploaded_bytes", upload_token=token, upload_token_at=now_iso(),
                                   session_url=None, session_at=None, bytes_sent=size)
            else:
                self._upd_part(u.id, status="uploaded_bytes", upload_token=token, upload_token_at=now_iso(),
                               session_url=None, session_at=None, bytes_sent=size)
        with self._lock:
            self.stats["bytes"] += size
            self._create_q.append(u)
            self._announced = None
            self._outage.clear()
            self._outage_wait = 0.0
        self._last_progress = time.monotonic()

    # -- upload bytes
    def _upload_bytes(self, u: Unit, path: str, size: int) -> str:
        if size <= config.RESUMABLE_THRESHOLD:
            return self.client.upload_raw(path, size, u.name, u.transfer, self.throttle, self._abort)
        return self._upload_resumable(u, path, size)

    def _upload_resumable(self, u: Unit, path: str, size: int) -> str:
        row = u.part if u.kind == "part" else u.row
        session = row.get("session_url") if row else None
        offset = 0
        gran = 262144
        if session and row.get("session_size") == size and \
                _iso_age(row.get("session_at")) < config.RESUMABLE_SESSION_VALID_SECONDS - 3600:
            try:
                status, received, token = self.client.resumable_query(session)
                if status == "final" and token:
                    return token
                if status == "active":
                    offset = received
                    log.info("Resuming %s at %s of %s", u.label, reports.human_bytes(offset),
                             reports.human_bytes(size))
                else:
                    session = None
            except ApiError as e:
                if e.kind in ("not_found", "client"):
                    session = None  # expired / unknown -> new session
                else:
                    raise
        else:
            session = None
        if session is None:
            session, gran = self.client.resumable_start(size, u.name)
            offset = 0
            self._save_session(u, session, size)
        chunk = max(gran, self._chunk_bytes() // gran * gran)
        u.transfer.sent = offset
        resyncs = 0
        while True:
            if self._chunk_pause.is_set() and offset < size:
                raise _ChunkPause()
            length = min(chunk, size - offset)
            final = offset + length >= size
            try:
                token = self.client.resumable_chunk(session, path, offset, length, final, u.transfer,
                                                    self.throttle, self._abort)
            except ApiError as e:
                if e.kind == "client" and resyncs < 3:
                    # Often just out of sync: ask Google where it is and carry on from there.
                    resyncs += 1
                    try:
                        st, got, tok = self.client.resumable_query(session)
                    except ApiError:
                        raise e from None
                    if tok:
                        return tok
                    if st != "active":
                        raise
                    offset = got
                    u.transfer.sent = offset
                    continue
                raise
            if final:
                assert token is not None
                return token
            offset += length
            self._save_progress(u, offset)

    def _chunk_bytes(self) -> int:
        return int(self.settings.get("chunk_mb", 256)) * 1024 * 1024

    def _save_session(self, u: Unit, url: str, size: int) -> None:
        cols = {"session_url": url, "session_at": now_iso(), "session_size": size, "bytes_sent": 0}
        if u.kind == "file":
            self._upd_file(u.id, **cols)
            u.row.update(cols)
        else:
            self._upd_part(u.id, **cols)
            assert u.part is not None
            u.part.update(cols)

    def _save_progress(self, u: Unit, offset: int) -> None:
        if u.kind == "file":
            self._upd_file(u.id, bytes_sent=offset)
        else:
            self._upd_part(u.id, bytes_sent=offset)

    # -- derived files
    def _ensure_date_copy(self, u: Unit, src: str) -> str:
        p = u.row.get("upload_path")
        if p and os.path.exists(p):
            return str(p)
        copy = fixers.make_date_copy(u.row, src, self.settings, self._abort)
        self._upd_file(u.id, upload_path=copy)
        u.row["upload_path"] = copy
        return copy

    def _ensure_motion(self, u: Unit, src: str, root: Any) -> str:
        """The Live Photo pair as one motion photo; if that can't be made, the photo itself (and the
        video goes back to the queue to go up on its own, as before)."""
        p = u.row.get("upload_path")
        if p and os.path.exists(p):
            return str(p)
        v = motion.partner(self.db, u.id)
        try:
            if v is None:
                raise fixers.FixError("its video is not in the list any more")
            vsrc = str(root / v["relpath"])
            if not os.path.exists(vsrc) or os.path.getsize(vsrc) != int(v["size"]):
                raise fixers.FixError("its video changed on the drive")
            path = motion.make(u.row, src, vsrc, self.settings, self._abort)
        except (fixers.FixError, OSError, ValueError) as e:
            if self._drive_gone(u):
                raise
            log.info("Live Photo %s not merged: %s", u.relpath, e)
            motion.unpair(self.db, u.id, str(e))
            u.row["flags"] = self.db.scalar("SELECT flags FROM files WHERE id=?", (u.id,)) or ""
            u.row["upload_path"] = None
            u.name = os.path.basename(u.relpath)
            self._last_refill = 0.0  # pick the video up soon
            return src
        self._upd_file(u.id, upload_path=path)
        u.row["upload_path"] = path
        return path

    def _ensure_piece(self, u: Unit, src: str) -> str:
        assert u.part is not None
        p = u.part.get("work_path")
        if _piece_ok(p, u.part.get("size")):
            return str(p)
        with _piece_lock:  # one ffmpeg at a time: keeps disk use and CPU sane
            fresh = self.db.one("SELECT work_path, size FROM parts WHERE id=?", (u.id,))
            if fresh and _piece_ok(fresh["work_path"], fresh["size"]):
                u.part.update({"work_path": fresh["work_path"], "size": fresh["size"]})
                return str(fresh["work_path"])
            path = fixers.make_part(u.row, u.part, src, self.settings, self._abort)
        size = os.path.getsize(path)
        # A different piece than a previous session was opened for -> that session is useless.
        self._upd_part(u.id, work_path=path, size=size, session_url=None, session_at=None, bytes_sent=0)
        u.part.update({"work_path": path, "size": size, "session_url": None})
        return path

    def _start_big_video(self, u: Unit, src: str) -> None:
        action = u.row.get("fix_action") or self.settings.get("big_video_action", "split")
        if action == "skip":
            self._skip.add(u.key)
            return
        try:
            n = self._planned_parts(u.id, action) or fixers.plan_parts(self.db, u.row, src, action)
        except fixers.FixError as e:
            self._skip.add(u.key)
            self.db.event("fix_unavailable", f"{u.relpath}: {e}", level="warning", file_id=u.id)
            return
        with self.db.write():
            self.db.set_status(u.id, "queued", reason="too_big_video", fix_action=action)
            self.db.set_status(u.id, "uploading", reason="too_big_video")
        self.db.event("video_fix", f"{u.relpath}: {'splitting into ' + str(n) + ' pieces' if action == 'split' else 're-encoding to HEVC'}",
                      file_id=u.id)

    def _planned_parts(self, fid: int, action: str) -> int:
        """Pieces already planned (by the preparer) for this video with this fix; 0 if none fit."""
        rows = self.db.query("SELECT kind, status, part_count FROM parts WHERE file_id=?", (fid,))
        if not rows or any(r["kind"] != action or r["status"] == "failed" for r in rows):
            return 0
        return int(rows[0]["part_count"]) if len(rows) == int(rows[0]["part_count"]) else 0

    # ------------------------------------------------------------------ preparing big videos ahead
    def _prepare_loop(self) -> None:
        """Split upcoming videos over 10 GB while other files upload, so their pieces are ready when
        it is their turn. At most `prepare_ahead_pieces` finished pieces wait on disk, inside the
        work-folder and free-space limits; when space is short it simply waits (the upload itself
        then makes pieces one at a time as before)."""
        while not self._stop.is_set() and not self._abort.is_set():
            try:
                did = self._prepare_one()
            except Exception:
                log.exception("Preparing a video piece ahead failed")
                did = False
            if not did:
                self.preparing = None
                self._stop.wait(5.0)

    def _prepare_one(self) -> bool:
        if self._pause.is_set() or not fixers.ffmpeg_path():
            return False
        ahead = int(self.settings.get("prepare_ahead_pieces", 2))
        ready = 0
        for r in self.db.query("SELECT work_path, size FROM parts WHERE status='pending' AND work_path IS NOT NULL"):
            ready += 1 if _piece_ok(r["work_path"], r["size"]) else 0
        if ready >= ahead:
            return False
        nxt = self._next_piece_to_prepare()
        if nxt is None:
            return False
        f, part = nxt
        root = self._root(f["source_id"])
        if root is None:
            return False
        src = str(root / f["relpath"])
        try:
            if os.stat(src).st_size != int(f["size"]):
                self._prep_backoff[part["id"]] = time.monotonic() + 3600  # changed: the upload handles it
                return False
        except OSError:
            return False
        video_no, videos = self._big_video_position(f["id"])
        self.preparing = {"name": os.path.basename(f["relpath"]), "piece": part["part_index"],
                          "pieces": part["part_count"], "video": video_no, "videos": videos}
        with _piece_lock:
            cur = self.db.one("SELECT status, work_path, size FROM parts WHERE id=?", (part["id"],))
            if not cur or cur["status"] != "pending" or _piece_ok(cur["work_path"], cur["size"]):
                return True  # the upload got to it first
            try:
                path = fixers.make_part(f, part, src, self.settings, self._abort)
            except fixers.NeedSpace:
                self._prep_backoff[part["id"]] = time.monotonic() + 120
                return False
            except Cancelled:
                return False
            except fixers.FixError as e:
                log.info("Could not prepare %s piece %s ahead (%s); it is made at its turn instead",
                         f["relpath"], part["part_index"], e)
                self._prep_backoff[part["id"]] = time.monotonic() + 1800
                return False
            size = os.path.getsize(path)
            with self.db.write() as c:
                n = c.execute("UPDATE parts SET work_path=?, size=?, session_url=NULL, session_at=NULL, "
                              "bytes_sent=0 WHERE id=? AND status='pending'", (path, size, part["id"])).rowcount
            if not n:
                fixers.remove_work_file(path, self.settings)
                return True
        log.info("Prepared %s piece %s of %s ahead of its turn", f["relpath"], part["part_index"],
                 part["part_count"])
        return True

    def _next_piece_to_prepare(self) -> tuple[dict[str, Any], dict[str, Any]] | None:
        now = time.monotonic()
        conn = self._connected_sources()
        if not conn:
            return None
        ids = ",".join(str(i) for i in conn)
        fsel = ("SELECT f.*, s.volume_uuid, s.root_relpath AS src_root FROM files f JOIN sources s "
                "ON s.id=f.source_id ")

        def first_free(fid: int) -> dict[str, Any] | None:
            for p in self.db.query("SELECT * FROM parts WHERE file_id=? AND status='pending' AND kind='split' "
                                   "ORDER BY part_index", (fid,)):
                if _piece_ok(p["work_path"], p["size"]) or self._prep_backoff.get(p["id"], 0) > now:
                    continue
                if ("part", p["id"]) in self._inflight:
                    continue
                return dict(p)
            return None

        # 1) videos already being uploaded piece by piece
        for f in self.db.query(fsel + f"WHERE f.status='uploading' AND s.enabled=1 AND f.source_id IN ({ids}) "
                               "AND EXISTS (SELECT 1 FROM parts p WHERE p.file_id=f.id AND p.kind='split' "
                               "AND p.status='pending') ORDER BY f.id"):
            p = first_free(f["id"])
            if p:
                return dict(f), p
        # 2) the next videos over 10 GB in upload order (planned now, without changing their status)
        if self.settings.get("big_video_action", "split") != "split":
            return None
        rows = self.db.query(
            fsel + f"WHERE {planner.ACTIVE} AND f.status='needs_fix' AND f.reason='too_big_video' "
            f"AND COALESCE(f.fix_action,'split')='split' AND s.enabled=1 AND f.source_id IN ({ids}) "
            f"{self._scan_filter()}ORDER BY {self._order_sql()} LIMIT 20")
        for f in rows:
            f = dict(f)
            if ("file", f["id"]) in self._skip or ("file", f["id"]) in self._inflight:
                continue
            if not self._planned_parts(f["id"], "split"):
                root = self._root(f["source_id"])
                if root is None:
                    continue
                try:
                    fixers.plan_parts(self.db, f, str(root / f["relpath"]), "split")
                except fixers.FixError:
                    continue  # the upload reports it at the video's turn
            p = first_free(f["id"])
            if p:
                return f, p
        return None

    def _big_video_position(self, fid: int) -> tuple[int, int]:
        """(n, of) for 'Preparing big video n of N': among videos over 10 GB in this library."""
        rows = self.db.query(
            f"SELECT f.id, f.status FROM files f JOIN sources s ON s.id=f.source_id WHERE {planner.ACTIVE} AND f.media_kind='video' "
            f"AND f.size > ? AND (f.status IN ('needs_fix','uploading','done') OR f.reason='too_big_video') "
            f"ORDER BY (f.status='done') DESC, (f.status='uploading') DESC, {self._order_sql()}",
            (config.MAX_VIDEO_BYTES,))
        ids = [r["id"] for r in rows]
        return (ids.index(fid) + 1 if fid in ids else 1), max(1, len(ids))

    def _too_big(self, u: Unit) -> bool:
        size = int(u.row["size"])
        if u.row.get("media_kind") == "video":
            return size > config.MAX_VIDEO_BYTES
        return size > config.MAX_PHOTO_BYTES

    # -- state helpers
    def _begin_file(self, u: Unit) -> None:
        with self.db.write():
            if u.row["status"] in ("ready", "failed"):
                self.db.set_status(u.id, "queued", reason=None)
            if u.row["status"] != "uploading":
                self.db.set_status(u.id, "uploading", run_id=self.run_id)
            else:
                self._upd_file(u.id, run_id=self.run_id)
        u.row["status"] = "uploading"

    def _upd_file(self, fid: int, **cols: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in cols)
        with self.db.write() as c:
            c.execute(f"UPDATE files SET {sets} WHERE id=?", (*cols.values(), fid))

    def _upd_part(self, pid: int, **cols: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in cols)
        with self.db.write() as c:
            c.execute(f"UPDATE parts SET {sets} WHERE id=?", (*cols.values(), pid))

    def _defer(self, u: Unit, seconds: float, back_to_queue: bool = False) -> None:
        self._not_before[u.key] = time.monotonic() + seconds

    def _paused_out(self, u: Unit) -> None:
        """Pause/Stop hit while working on u. Resumable sessions keep their place in the ledger."""
        log.info("Paused/stopped during %s", u.label)

    def _requeue_soft(self, u: Unit) -> None:
        self._defer(u, 5)

    def _requeue(self, u: Unit, why: str) -> None:
        """Start this unit again from scratch (new upload)."""
        log.info("Re-uploading %s: %s", u.label, why)
        if u.kind == "file":
            with self.db.write():
                st = self.db.scalar("SELECT status FROM files WHERE id=?", (u.id,))
                if st == "uploaded_bytes":
                    self.db.set_status(u.id, "queued", upload_token=None, upload_token_at=None,
                                       create_attempted_at=None, session_url=None, bytes_sent=0)
        else:
            self._upd_part(u.id, status="pending", upload_token=None, upload_token_at=None,
                           create_attempted_at=None, session_url=None, bytes_sent=0)

    def _mark_changed(self, u: Unit, why: str) -> None:
        self._skip.add(u.key)
        self._skip.add(("file", u.file_id))
        self.db.event("changed_on_drive", f"{u.relpath}: {why}. Scan again to pick up the change.",
                      level="warning", file_id=u.file_id)
        with self.db.write() as c:
            st = self.db.scalar("SELECT status FROM files WHERE id=?", (u.file_id,))
            back = "needs_fix" if u.row.get("reason") == "too_big_video" else "ready"
            if st in ("uploading", "ready", "needs_fix"):
                if st != "queued":
                    self.db.set_status(u.file_id, "queued", reason=u.row.get("reason"))
                st = "queued"
            if st == "queued":
                self.db.set_status(u.file_id, back, reason=u.row.get("reason") if back == "needs_fix" else None,
                                   last_error=why)
                c.execute("DELETE FROM parts WHERE file_id=? AND status IN ('pending','failed','uploading')",
                          (u.file_id,))

    def _drive_gone(self, u: Unit) -> bool:
        self._roots.pop(u.source_id, None)
        if self._root(u.source_id) is None:
            self._defer(u, 10)
            self._wait("drive", 10, "The drive was disconnected. Reconnect it and the upload continues "
                       "automatically.")
            return True
        return False

    def _fail_attempt(self, u: Unit, error: str, reason: str = "upload_failed",
                      retry_after: float | None = None, cap: int | None = None) -> None:
        maxa = int(self.settings.get("max_attempts", 8))
        if cap is not None:
            maxa = min(maxa, cap)
        self._note_error()
        if u.kind == "file":
            attempts = int(self.db.scalar("SELECT attempts FROM files WHERE id=?", (u.id,)) or 0) + 1
            with self.db.write():
                st = self.db.scalar("SELECT status FROM files WHERE id=?", (u.id,))
                if attempts >= maxa:
                    if st in ("uploaded_bytes", "ready", "needs_fix"):
                        self.db.set_status(u.id, "queued")
                    self.db.set_status(u.id, "failed", reason=reason, attempts=attempts, last_error=error[:500],
                                       upload_token=None, session_url=None)
                    self.stats["files_failed"] += 1
                else:
                    if st in ("uploading", "uploaded_bytes"):
                        self.db.set_status(u.id, "queued", reason=None, attempts=attempts,
                                           last_error=error[:500])
                    else:
                        self._upd_file(u.id, attempts=attempts, last_error=error[:500])
        else:
            attempts = int(self.db.scalar("SELECT attempts FROM parts WHERE id=?", (u.id,)) or 0) + 1
            if attempts >= maxa:
                self._upd_part(u.id, status="failed", attempts=attempts, last_error=error[:500])
                with self.db.write():
                    st = self.db.scalar("SELECT status FROM files WHERE id=?", (u.file_id,))
                    if st == "uploading":
                        self.db.set_status(u.file_id, "failed", reason=reason,
                                           last_error=f"piece {u.part['part_index']}: {error}"[:500])
                        self.stats["files_failed"] += 1
            else:
                self._upd_part(u.id, status="pending", attempts=attempts, last_error=error[:500])
        log.warning("Attempt %d/%d failed for %s: %s", attempts, maxa, u.label, error)
        if attempts < maxa:
            self._defer(u, backoff_seconds(attempts, retry_after))
        else:
            self._skip.add(u.key)
            self.db.event("file_failed", f"{u.label}: {error}", level="error", file_id=u.file_id)

    def _note_error(self) -> None:
        now = time.monotonic()
        self._recent_errors.append(now)
        self._window["errors"] += 1
        self.stats["errors"] += 1
        hour = [t for t in self._recent_errors if now - t < 3600]
        if len(hour) >= 50 and now - self._error_notified > 3600:
            self._error_notified = now
            self.notify("errors", "Photo Mover: many errors", f"{len(hour)} upload errors in the last hour. "
                        "Uploads continue; see the timeline for details.")

    def _on_auth_error(self, e: AuthError) -> None:
        if e.kind == "network":
            self._wait("network", 15, "Can't reach Google (network); retrying")
        else:
            self._wait("auth", 30, f"{e}")

    def _on_api_error(self, u: Unit, e: ApiError) -> None:
        if e.kind == "quota":
            self._requeue_soft(u)
            self._wait_quota(self.quota.mark_exhausted())
            return
        if e.kind == "auth":
            self._requeue_soft(u)
            self._wait("auth", 30, "Google sign-in stopped working. Sign in again in Setup.")
            return
        if e.kind == "storage":
            self._requeue_soft(u)
            self._wait("storage", 1800, "Google storage for this account is full. Free up space or add storage "
                       "(Google Workspace admin), then press Resume. Checking again every 30 minutes.")
            return
        if e.kind == "auth_scope":
            self._requeue_soft(u)
            self._wait("blocked", 300, "Photo Mover is missing a Google permission. Open Google account > "
                       "Sign in again and tick every box, then press Resume.")
            return
        if e.kind in ("permission", "not_enabled"):
            self._requeue_soft(u)
            self._wait("blocked", 300, f"Google refused the upload ({e.args[0][:200]}). Check How to set up Google "
                       "(Photos turned on for the account? Library API enabled?), then press Resume.")
            return
        if e.kind in ("network", "timeout"):
            if not self.client.probe_internet():
                self._requeue_soft(u)
                self._wait("network", 15, "The internet connection dropped. Continuing automatically "
                           "when it's back.")
                return
        if e.kind == "rate":
            # Per-minute limit: slow down. Not the file's fault, so no attempt is counted.
            self.concurrency = max(1, self.concurrency - 1)
            self._requeue_soft(u)
            self._defer(u, max(30.0, e.retry_after or 0))
            return
        if e.kind == "not_found":
            # Resumable session gone: clear it and start again. The first time isn't the file's
            # fault; if it keeps happening it counts as a failed attempt (so it can't loop forever).
            had_session = bool((u.part or u.row).get("session_url"))
            if u.kind == "file":
                self._upd_file(u.id, session_url=None, bytes_sent=0)
            else:
                self._upd_part(u.id, session_url=None, bytes_sent=0)
            if had_session:
                (u.part or u.row)["session_url"] = None
                self._defer(u, 2)
            else:
                self._fail_attempt(u, str(e))
            return
        if e.kind in ("server", "timeout", "network"):
            now = time.monotonic()
            with self._lock:
                self._outage = [x for x in self._outage if now - x[0] < 600] + [(now, u.key)]
                n, files = len(self._outage), len({k for _, k in self._outage})
            if n >= OUTAGE_ERRORS and files >= 2:
                # Many files failing at once: Google's problem. Don't count it against files.
                self._requeue_soft(u)
                self._outage_wait = min(OUTAGE_WAIT_MAX, max(OUTAGE_WAIT_MIN, self._outage_wait * 2))
                self._wait("google", self._outage_wait, f"Google Photos is having problems ({str(e)[:150]}). "
                           f"Nothing is lost; trying again in {int(self._outage_wait // 60)} min.")
                return
        if e.retryable:
            self._fail_attempt(u, str(e), retry_after=e.retry_after)
            return
        # client errors: Google rejected the bytes themselves
        self._fail_attempt(u, str(e), reason="rejected_by_google")

    # ------------------------------------------------------------------ batchCreate
    def _create_running(self) -> bool:
        return self._create_thread is not None and self._create_thread.is_alive()

    def _ready_albums(self) -> set[Any] | None:
        """Albums whose waiting items should be added now (None = all of them).

        Each batchCreate costs one request whatever its size, so items are collected per album
        until there are 50, or the upload has moved on to other albums, or they've waited
        CREATE_MAX_WAIT_S. Everything is sent when the upload is idle, pausing, stopping, near the
        daily limit or holding too many items."""
        with self._lock:
            if not self._create_q:
                self.client.extra_reserve = 0
                return set()
            by_album: dict[Any, list[Unit]] = {}
            for u in self._create_q:
                by_album.setdefault(u.album_id, []).append(u)
            active = {u.album_id for u in self._queue} | {u.album_id for u in self._inflight.values()}
            n = len(self._create_q)
        self.client.extra_reserve = sum(-(-len(v) // config.BATCH_CREATE_MAX_ITEMS) for v in by_album.values())
        if (not self._inflight and not self._queue) or self._pause.is_set() or self._stop.is_set():
            return None
        if n > CREATE_QUEUE_CAP // 2 or self.quota.remaining(config.QUOTA_RESERVE) <= len(by_album):
            return None
        now = time.time()
        ready = set()
        for album, items in by_album.items():
            oldest = min((u.token_at for u in items if u.token_at), default=now)
            if (len(items) >= config.BATCH_CREATE_MAX_ITEMS or album not in active
                    or now - oldest > CREATE_MAX_WAIT_S):
                ready.add(album)
        return ready

    def try_big_now(self) -> bool:
        """'Try now' on the pacing screen: send the next large video without waiting for the pace."""
        with self._lock:
            if not any(u.size >= BIG_CREATE_BYTES for u in self._create_q):
                return False
            self._try_big_now = True
        self.db.event("pace_override", "Try now: adding the next large video without waiting")
        return True

    def _big_gated(self) -> bool:
        """Only large videos are waiting to be added, and this hour's allowance is used up."""
        if self._try_big_now:
            return False
        with self._lock:
            if not self._create_q or any(u.size < BIG_CREATE_BYTES for u in self._create_q):
                return False
            first = min(u.size for u in self._create_q)
        return first > self.pace.allowance() and not self.pace.window_empty()

    def limit_info(self) -> dict[str, Any] | None:
        """While Google limits new items: since when, how often we checked, and the next check."""
        if not self._limit_tries:
            return None
        try:
            since = float(self.db.get_kv("google_limit_since") or self._limit_last)
        except (TypeError, ValueError):
            since = self._limit_last
        return {"since": since, "tries": self._limit_tries, "last_try": self._limit_last,
                "next_try": self._limit_next, "now": time.time()}

    def _big_backlog(self) -> int:
        with self._lock:
            return (sum(u.size for u in self._create_q if u.size >= BIG_CREATE_BYTES)
                    + sum(u.size for u in self._inflight.values() if u.size >= BIG_CREATE_BYTES))

    def pacing_info(self) -> dict[str, Any] | None:
        """For the screen: large videos waiting because of the hourly pace."""
        with self._lock:
            waiting = sum(u.size for u in self._create_q if u.size >= BIG_CREATE_BYTES)
        if not waiting:
            return None
        rate = self.pace.rate_gb()
        gated = self._big_gated()
        return {"rate_gb_per_hour": rate, "waiting_bytes": waiting, "gated": gated,
                "next_at": time.time() + self.pace.next_room_in() if gated else None,
                "eta_s": max(self.pace.next_room_in() if self._big_gated() else 0.0, waiting / (rate * 1e9) * 3600)}

    def _google_limiting(self) -> bool:
        """Google refused new items in this run and hasn't accepted any since."""
        return bool(self._limit_tries or self._create_rate_since)

    def _maybe_flush_creates(self) -> None:
        if self._create_running() or self._big_gated():
            return
        if self._pause.is_set() and self._google_limiting():
            return  # paused means quiet: no more tries until Resume
        ready = self._ready_albums()
        if ready is None or ready:
            self._flush_creates(albums=ready)

    def _flush_creates(self, force: bool = False, final: bool = False, albums: set[Any] | None = None) -> None:
        if self._create_running():
            if final:
                self._create_thread.join(timeout=600)  # type: ignore[union-attr]
            else:
                return
        if not self._create_q:
            return
        if self._waiting and self._waiting[0] in ("auth", "blocked"):
            return
        if self._waiting and self._waiting[0] == "quota" and self.quota.remaining(0) == 0:
            return  # truly out for today (uploads stop early, so creates normally still have room)
        t = threading.Thread(target=self._create_worker, args=(albums,), name="batch-create", daemon=True)
        self._create_thread = t
        t.start()
        if final:
            t.join(timeout=600)

    def _create_worker(self, albums: set[Any] | None = None) -> None:
        """Send waiting items to Google, album by album (only `albums`, or all if None)."""
        while True:
            with self._lock:
                cand = [u for u in self._create_q if albums is None or u.album_id in albums]
                small = [u for u in cand if u.size < BIG_CREATE_BYTES]
                if small:  # photos and small videos are never held back
                    album = small[0].album_id
                    batch = [u for u in small if u.album_id == album][: config.BATCH_CREATE_MAX_ITEMS]
                else:
                    # Large videos are paced by volume (see BigVideoPace) and grouped up to
                    # BIG_BATCH_MAX_BYTES per request, so neither the gigabytes nor the number of
                    # write requests come in bursts.
                    big = [u for u in cand if u.size >= BIG_CREATE_BYTES]
                    if not big:
                        return
                    room = min(self.pace.allowance(), BIG_BATCH_MAX_BYTES)
                    empty = self.pace.window_empty() or self._try_big_now
                    self._try_big_now = False
                    batch, total, album = [], 0, None
                    for u in big:  # in queue order, every item that still fits this hour
                        if batch and (u.album_id != album or len(batch) >= config.BATCH_CREATE_MAX_ITEMS):
                            continue
                        # (an item larger than a whole hour's allowance goes alone once the hour is clear)
                        if total + u.size <= room or (not batch and empty):
                            batch.append(u)
                            total += u.size
                            album = u.album_id
                    if not batch:
                        return  # over this hour's allowance; the main loop says so and tries again
                for u in batch:
                    self._create_q.remove(u)
                self._last_batch = list(batch)
            try:
                ok = self._create_batch(album, batch)
            except Exception as e:
                # Unexpected (disk full, database busy...): keep the items and try again later.
                log.exception("batchCreate worker crashed")
                self._put_back(batch)
                self._create_failed(f"{type(e).__name__}: {e}")
                return
            if not ok:
                return
            big_bytes = sum(u.size for u in batch if u.size >= BIG_CREATE_BYTES)
            if big_bytes:
                self.pace.record(big_bytes)

    def _album_google_id(self, album_id: int | None) -> str | None:
        if album_id is None or self.settings.get("album_mode") == "flat":
            return None
        a = self.db.one("SELECT * FROM albums WHERE id=?", (album_id,))
        if a is None:
            return None
        if a["google_album_id"]:
            return str(a["google_album_id"])
        gid = self.client.create_album(a["title"])
        with self.db.write() as c:
            c.execute("UPDATE albums SET google_album_id=?, created_at=?, last_error=NULL WHERE id=?",
                      (gid, now_iso(), album_id))
        self.db.event("album_created", f"Album created: {a['title']}")
        return gid

    def _create_batch(self, album_id: int | None, batch: list[Unit]) -> bool:
        """Returns False when creation should stop for now (quota/auth/network)."""
        try:
            gid = self._album_google_id(album_id)
        except (ApiError, QuotaExhausted, AuthError) as e:
            if isinstance(e, ApiError) and e.kind == "client":
                # Album can't be made (e.g. bad title): upload without an album rather than fail.
                with self.db.write() as c:
                    c.execute("UPDATE albums SET last_error=? WHERE id=?", (str(e)[:300], album_id))
                self.db.event("album_failed", f"Could not create album {album_id}: {e}; adding items without it",
                              level="warning")
                gid = None
            else:
                self._put_back(batch)
                self._create_error(e)
                return False
        retry_ids = {u.key for u in batch if u.create_tries > 0}
        stamp = now_iso()
        with self.db.write() as c:
            for u in batch:
                tbl = "files" if u.kind == "file" else "parts"
                c.execute(f"UPDATE {tbl} SET create_attempted_at=? WHERE id=?", (stamp, u.id))
        for u in batch:
            u.create_tries += 1
        try:
            results = self.client.batch_create([(u.token or "", u.name) for u in batch], gid)
        except ApiError as e:
            album_gone: bool | None = False
            if e.kind in ("client", "not_found", "permission") and gid is not None and album_id is not None:
                # Was the album deleted in Google Photos during the run? Ask Google rather than guess
                # (a wrong guess would make a duplicate album).
                exists = self.client.album_exists(gid)
                if exists is None:
                    self._put_back(batch)
                    return self._create_failed(str(e))
                album_gone = not exists
            if album_gone:
                # Forget it; the next try creates it again.
                with self.db.write() as c:
                    c.execute("UPDATE albums SET google_album_id=NULL, last_error=? WHERE id=?",
                              (str(e)[:300], album_id))
                self.db.event("album_reset", f"Google refused to add items to album {album_id} ({e}); "
                              "it will be created again", level="warning")
                self._put_back(batch)
                return self._create_failed(str(e))
            if e.kind in ("client", "not_found"):
                # Google rejects the whole batch, usually because of one item. Try the halves with
                # the same upload tokens (no re-upload) until the bad item is on its own.
                unconf = [u for u in batch if u.key in retry_ids]
                if unconf and len(batch) > 1:
                    # Items whose earlier add may have worked are checked all together (one album
                    # search), not one by one as the halving would.
                    rest = [u for u in batch if u.key not in retry_ids]
                    for u in rest:
                        u.create_tries = max(0, u.create_tries - 1)
                    msgs = {u.key: f"Google could not add the item: {e}" for u in unconf}
                    if not self._settle_unconfirmed(album_id, gid, unconf, msgs):
                        self._put_back(rest)
                        return False
                    return self._create_batch(album_id, rest) if rest else True
                if len(batch) > 1:
                    for u in batch:  # the request was refused as a whole: nothing was created
                        u.create_tries = max(0, u.create_tries - 1)
                    half = len(batch) // 2
                    if not self._create_batch(album_id, batch[:half]):
                        self._put_back(batch[half:])
                        return False
                    return self._create_batch(album_id, batch[half:])
                u = batch[0]
                if u.key in retry_ids:
                    # Its earlier album-add may have worked (reply lost): the token is spent now.
                    return self._settle_unconfirmed(album_id, gid, [u], {u.key: f"Google could not add the "
                                                                          f"item: {e}"})
                self._requeue(u, f"Google could not add the item: {e}")
                self._fail_attempt(u, f"Google could not add the item: {e}", reason="rejected_by_google",
                                   cap=REJECT_TRIES)
                return True
            if e.kind == "rate":
                # To the back of the line: the next try sends other items, so one item Google is
                # stuck on can never hold up everything else (and the log shows which one it is).
                with self._lock:
                    self._create_q.extend(batch)
            else:
                self._put_back(batch)
            self._create_error(e)
            return False
        except (QuotaExhausted, AuthError) as e:
            self._put_back(batch)
            self._create_error(e)
            return False
        self._create_fail_streak = 0
        if self._create_rate_since or self.db.get_kv("google_limit_since"):
            began = float(self.db.get_kv("google_limit_since") or time.time())
            self.db.event("google_limit_over", "Google accepts new photos again after "
                          f"{int((time.time() - began) // 60)} min of limits")
            self.db.set_kv("google_limit_since", None)
            # Hours spent blocked are not calm hours: don't let them raise the pace.
            self.db.set_kv("big_video_calm_since", time.time())
        self._create_rate_wait = 0.0
        self._create_rate_since = 0.0
        self._limit_tries = 0
        done_entries = []
        storage_full = False
        unconfirmed: list[Unit] = []
        unconfirmed_msg: dict[Any, str] = {}
        for u, r in zip(batch, results, strict=True):
            if r.ok and r.media_item_id:
                self._mark_done(u, r.media_item_id)
                done_entries.append(self._journal_entry(u, r.media_item_id))
            elif is_storage_message(r.message):
                # The account is full: not the file's fault, so no attempt is counted.
                storage_full = True
                if u.key in retry_ids:
                    self._flag(u, "create_unconfirmed")
                self._requeue(u, f"Google storage is full: {r.message}")
            else:
                msg = f"Google could not add the item: {r.message or 'unknown reason'}"
                temporary = r.code in (4, 8, 10, 13, 14) or r.code is None
                if u.key in retry_ids:
                    # The previous call's reply was lost: Google may have created it then (the token
                    # is now spent). Look in the album before uploading it again.
                    unconfirmed.append(u)
                    unconfirmed_msg[u.key] = msg
                    continue
                self._requeue(u, msg)
                # Counted in the ledger, so a file Google keeps rejecting gives up after a few tries.
                self._fail_attempt(u, msg, reason="rejected_by_google",
                                   cap=MAX_CREATE_TRIES if temporary else REJECT_TRIES)
        journal.append(done_entries, self.journal_path)
        self._last_progress = time.monotonic()
        self._complete_parents()
        if unconfirmed and not self._settle_unconfirmed(album_id, gid, unconfirmed, unconfirmed_msg):
            return False
        if storage_full:
            self._wait("storage", 1800, "Google storage for this account is full. Free up space or add "
                       "storage, then press Resume.")
            return False
        return True

    def _settle_unconfirmed(self, album_id: int | None, gid: str | None, units: list[Unit],
                            msgs: dict[Any, str]) -> bool:
        """Items whose album-add reply was lost earlier: Google may already have them. Look in
        their album (the owner approved this one exception to "never re-list Google Photos") and
        adopt what's there; upload the rest again. Returns False to stop for now."""
        found: list[tuple[Unit, str]] = []
        missing = list(units)
        err: Exception | None = None
        if gid is not None and album_id is not None:
            try:
                found, missing = self._find_in_album(album_id, gid, units)
            except (ApiError, QuotaExhausted, AuthError) as e:
                err = e
        entries = []
        for u, mid in found:
            self._mark_done(u, mid)
            self._flag(u, "create_recovered")
            entries.append(self._journal_entry(u, mid))
        journal.append(entries, self.journal_path)
        if found:
            self.db.event("create_recovered", f"{len(found)} item(s) were already in Google Photos (the reply to "
                          "adding them was lost); they were not uploaded again.", level="warning")
            self._complete_parents()
        if err is not None and not (isinstance(err, ApiError) and not err.retryable
                                    and err.kind not in ("quota", "auth", "storage", "auth_scope")):
            # Couldn't ask Google right now: keep them waiting and ask again later.
            self._put_back(missing)
            self._create_error(err)
            return False
        for u in missing:
            # Not in the album: upload again (flagged, in case Google adds it late).
            self._flag(u, "create_unconfirmed")
            msg = msgs.get(u.key, "Google could not add the item")
            self._requeue(u, msg)
            self._fail_attempt(u, msg, reason="rejected_by_google", cap=MAX_CREATE_TRIES)
        return True

    def _find_in_album(self, album_id: int, gid: str, units: list[Unit]) -> tuple[list[tuple[Unit, str]],
                                                                                  list[Unit]]:
        known = {r[0] for r in self.db.query(
            "SELECT media_item_id FROM files WHERE album_id=? AND media_item_id IS NOT NULL UNION "
            "SELECT p.media_item_id FROM parts p JOIN files f ON f.id=p.file_id WHERE f.album_id=? AND "
            "p.media_item_id IS NOT NULL", (album_id, album_id))}
        want: dict[str, list[Unit]] = {}
        for u in units:
            want.setdefault(u.name, []).append(u)
        found: list[tuple[Unit, str]] = []
        token: str | None = None
        for _ in range(LOOKUP_MAX_PAGES):
            items, token = self.client.album_items_page(gid, token)
            for mid, fname in items:
                lst = want.get(fname)
                if lst and mid not in known:
                    known.add(mid)
                    found.append((lst.pop(0), mid))
                    if not lst:
                        del want[fname]
            if not want or not token:
                break
        log.info("Looked for %d unconfirmed item(s) in album %s: %d already there", len(units), album_id,
                 len(found))
        return found, [u for lst in want.values() for u in lst]

    def _put_back(self, batch: list[Unit]) -> None:
        with self._lock:
            for u in reversed(batch):
                self._create_q.appendleft(u)

    def _create_error(self, e: Exception) -> None:
        if isinstance(e, QuotaExhausted):
            self._wait_quota(e.resume_at)
        elif isinstance(e, AuthError):
            self._on_auth_error(e)
        elif isinstance(e, ApiError):
            if e.kind == "rate":
                # Google: wait at least 30 s after a 429. Ordinary slowdown, not a failure.
                wait = min(CREATE_RATE_MAX, max(CREATE_RATE_MIN, e.retry_after or 0, self._create_rate_wait * 2))
                self._create_rate_wait = wait
                self._limit_tries += 1
                self._limit_last = time.time()
                self._limit_next = time.time() + wait
                busy = "concurrent write" in f"{e.args[0]} {e.detail}".lower()
                if not self._create_rate_since:
                    self._create_rate_since = time.monotonic()
                    ongoing = bool(self.db.get_kv("google_limit_since"))  # kept across restarts
                    if busy and not ongoing:  # a restart mid-episode is not a new episode
                        self.pace.slow_down()
                    if not ongoing:
                        self.db.set_kv("google_limit_since", time.time())
                # Everything Google said, so a long limit can be understood from the log.
                log.warning("Google is limiting new items (HTTP %s, %s: %s); next try in %ds; batch: %s",
                            e.status, e.detail or "no details", e.args[0][:300], wait,
                            ", ".join(f"{u.kind} {u.id} ({u.size / 1e9:.2f} GB)" for u in self._last_batch))
                if wait >= CREATE_RATE_SHOW:
                    # Persistent: say so on screen, and stop sending more bytes meanwhile (their upload
                    # tokens would only age). Items already uploaded stay queued and are added later.
                    at = dt.datetime.now().astimezone() + dt.timedelta(seconds=wait)
                    began = float(self.db.get_kv("google_limit_since") or time.time())
                    mins = int((time.time() - began) // 60)
                    why = ("Google is still busy with earlier uploads (very large videos can keep it busy for "
                           "hours) and is not accepting new photos yet" if busy else
                           "Google is limiting how fast new photos can be added")
                    self._wait("google", wait, f"{why} (for {mins} min so far). Nothing is lost; next try "
                               f"at {at:%H:%M}.", resume_at=at.isoformat())
                self._create_sleep(wait)
                return
            self._create_rate_wait = 0.0
            self._create_rate_since = 0.0
            self._limit_tries = 0
            if e.kind == "storage":
                self._wait("storage", 1800, "Google storage for this account is full. Free up space or add "
                           "storage, then press Resume.")
            elif e.kind == "auth_scope":
                self._wait("blocked", 300, "Photo Mover is missing a Google permission. Sign in again and "
                           "tick every box, then press Resume.")
            elif e.kind == "quota":
                self._wait_quota(self.quota.mark_exhausted())
            elif e.kind == "auth":
                self._wait("auth", 30, "Google sign-in stopped working. Sign in again in Setup.")
            elif e.kind in ("permission", "not_enabled"):
                self._wait("blocked", 300, f"Google refused to add items ({e.args[0][:200]}). Press Resume "
                           "after fixing it.")
            else:
                self._create_failed(str(e), e.retry_after,
                                    outage=e.kind in ("server", "timeout", "network"))

    def _create_failed(self, why: str, retry_after: float | None = None, outage: bool = False) -> bool:
        """A failed album-add that isn't quota/sign-in. Back off; after several in a row, stop
        and ask for attention instead of retrying forever. Always returns False (stop for now)."""
        self._note_error()
        self._create_fail_streak += 1
        log.warning("Adding items to Google Photos failed (%s); attempt %d", why, self._create_fail_streak)
        if self._create_fail_streak >= CREATE_FAIL_BLOCK:
            self._create_fail_streak = 0
            if outage:
                # Google itself is down: wait it out and carry on by itself.
                self._outage_wait = min(OUTAGE_WAIT_MAX, max(OUTAGE_WAIT_MIN, self._outage_wait * 2))
                self._wait("google", self._outage_wait, f"Google Photos is having problems ({why[:150]}). "
                           f"Nothing is lost; trying again in {int(self._outage_wait // 60)} min.")
                return False
            self._wait("blocked", 600, f"Google keeps refusing to add uploaded items to albums ({why[:200]}). "
                       "Retrying every 10 minutes; press Resume to retry now.")
        else:
            self._create_sleep(min(120.0, backoff_seconds(self._create_fail_streak + 1, retry_after)))
        return False

    def _create_sleep(self, seconds: float) -> None:
        """Sleep in the create thread, waking early on Stop (items stay safely queued)."""
        self._stop.wait(seconds)

    def _mark_done(self, u: Unit, media_id: str) -> None:
        # Status, flags and the copy's path change in ONE transaction (a crash in between used to
        # leave "done" without the date_fixed note); the copy is deleted only after the commit.
        copy = u.row.get("upload_path") if u.kind == "file" else None
        with self.db.write():
            if u.kind == "file":
                extra: dict[str, Any] = {}
                if copy:
                    merged = motion.PAIR_FLAG in (u.row.get("flags") or "").split(",")
                    extra = {"upload_path": None,
                             "flags": _add_flag(u.row["flags"], motion.DONE_FLAG if merged else "date_fixed")}
                self.db.set_status(u.id, "done", reason=None, media_item_id=media_id, uploaded_at=now_iso(),
                                   upload_token=None, session_url=None, last_error=None, **extra)
                if copy:
                    u.row["upload_path"], u.row["flags"] = None, extra["flags"]
            else:
                self._upd_part(u.id, status="done", media_item_id=media_id, uploaded_at=now_iso(),
                               upload_token=None, session_url=None, last_error=None)
        if u.kind == "file":
            self.stats["files_done"] += 1
            if copy:
                fixers.remove_work_file(copy, self.settings)
        else:
            self.stats["pieces_done"] += 1
            if u.part and u.part.get("work_path"):
                fixers.remove_work_file(u.part["work_path"], self.settings)
                self._upd_part(u.id, work_path=None)

    def _flag(self, u: Unit, flag: str) -> None:
        cur = self.db.scalar("SELECT flags FROM files WHERE id=?", (u.file_id,)) or ""
        self._upd_file(u.file_id, flags=_add_flag(cur, flag))

    def _journal_entry(self, u: Unit, media_id: str) -> dict[str, Any]:
        e: dict[str, Any] = {"file_id": u.file_id, "volume_uuid": u.row.get("volume_uuid"),
                             "root_relpath": u.row.get("src_root"), "relpath": u.relpath,
                             "size": u.row.get("size"), "hash": u.row.get("hash"), "media_item_id": media_id}
        if u.part:
            e.update({"part_index": u.part["part_index"], "part_kind": u.part["kind"]})
        return e

    # ------------------------------------------------------------------ speed, watchdog, adaptivity
    def _sent_total(self) -> int:
        return self._moved

    def _on_bytes(self, n: int) -> None:
        self._moved += n  # (GIL-atomic enough for a speed gauge)

    def _sample_speed(self) -> None:
        now = time.monotonic()
        if self._speed_samples and now - self._speed_samples[-1][0] < 1.0:
            return
        self._speed_samples.append((now, self._sent_total()))

    def speed(self) -> float:
        s = [x for x in self._speed_samples if time.monotonic() - x[0] <= 30]
        if len(s) < 2:
            return 0.0
        dt_s = s[-1][0] - s[0][0]
        return max(0.0, (s[-1][1] - s[0][1]) / dt_s) if dt_s > 0 else 0.0

    def _update_rate(self) -> None:
        s = self.settings
        limit = float(s.get("bandwidth_limit_mbps") or 0) * 1024 * 1024
        if limit and s.get("night_full_speed", True) and _in_window(dt.datetime.now().time(),
                                                                      str(s.get("night_start", "22:00")),
                                                                      str(s.get("night_end", "07:00"))):
            limit = 0
        if limit != self.throttle.rate:
            self.throttle.set_rate(limit)

    def _watchdog(self) -> None:
        with self._lock:
            transfers = [u.transfer for u in self._inflight.values() if u.stage == "uploading"]
        if not transfers:
            self._last_progress = time.monotonic()
            return
        last = max([self._last_progress] + [t.last_progress for t in transfers])
        if time.monotonic() - last > self.stall_seconds:
            mins = int(self.stall_seconds // 60)
            self.db.event("stalled", f"No upload progress for {mins} min; reconnecting", level="warning")
            self.notify("stalled", "Photo Mover", f"Uploads stalled for {mins} minutes; reconnecting automatically.")
            self.client.reset_connections()
            self._last_progress = time.monotonic()

    def _adapt(self) -> None:
        if not self.settings.get("concurrency_auto", True):
            self.concurrency = int(self.settings.get("concurrency") or config.CONCURRENCY_START)
            return
        w = self._window
        now = time.monotonic()
        sent = self._sent_total()
        rate = (sent - w["bytes0"]) / max(1.0, now - w["t0"])
        errors = w["errors"]
        old = self.concurrency
        if errors >= 2:
            self.concurrency = max(1, self.concurrency - 1)
        elif len(self._inflight) >= self.concurrency and rate > w["prev_rate"] * 1.05 \
                and self.concurrency < config.CONCURRENCY_MAX and self.throttle.rate == 0:
            self.concurrency += 1
        if old != self.concurrency:
            log.info("Concurrency %d -> %d (%.1f MB/s, %d errors)", old, self.concurrency, rate / 1e6, errors)
        self._window = {"t0": now, "bytes0": sent, "errors": 0, "prev_rate": rate}

    # ------------------------------------------------------------------ snapshot for the UI
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            inflight = [{"name": u.name, "path": u.label, "size": u.size, "sent": u.transfer.sent,
                         "stage": u.stage} for u in self._inflight.values()]
            pending = len(self._create_q)
        sp = self.speed()
        self._note_speed(sp)
        return {
            "running": self.running, "phase": self.phase, "message": self.message, "resume_at": self.resume_at,
            "run_id": self.run_id, "started_at": self.started_at, "concurrency": self.concurrency,
            "auto": bool(self.settings.get("concurrency_auto", True)), "limit_bps": self.throttle.rate,
            "speed_bps": sp, "inflight": inflight, "pending_creates": pending, "session": dict(self.stats),
            "quota": self.quota.snapshot(), "kept_awake": self.awake.active,
            "preparing": self.preparing, "pacing": self.pacing_info(), "limit": self.limit_info(),
            "avg_bps": self.avg_bps,
        }

    def _note_speed(self, sp: float) -> None:
        """Keep a slow-moving average of the speed while files are actually uploading."""
        if sp <= 0 or self.phase != "uploading":
            return
        self.avg_bps = sp if self.avg_bps <= 0 else 0.98 * self.avg_bps + 0.02 * sp
        if time.monotonic() - self._avg_saved > 120:
            self._avg_saved = time.monotonic()
            try:
                self.db.set_kv("avg_upload_bps", round(self.avg_bps))
            except Exception:  # noqa: BLE001 - only an estimate
                log.debug("Could not save the average speed", exc_info=True)


class _ChunkPause(Exception):
    pass


_piece_lock = threading.Lock()
# "Too many requests" when adding items: wait 30 s, doubling to at most 10 min (Google asks for
# at least 30 s). From 2 min on, the wait is shown on screen and no more bytes are sent meanwhile.
CREATE_RATE_MIN, CREATE_RATE_MAX, CREATE_RATE_SHOW = 30.0, 600.0, 120.0
# Items this large are added to the library one per request, with a pause after each.
BIG_CREATE_BYTES = 1_000_000_000
BIG_BATCH_MAX_BYTES = 10_000_000_000


class BigVideoPace:
    """How many GB of large videos to add to Google Photos per hour.

    Google has an undocumented per-user limit ("concurrent write request"). In the Windows test
    it hit after ~25 GB of video arrived at once and again after ~45 GB in 20 minutes, and each
    time it lasted hours. So large items are added at a steady pace: start at START_GB per hour,
    halve it whenever Google says that again, and raise it slowly after hours without trouble.
    The pace and the last hour's additions are kept in the ledger, so restarts don't reset them."""

    # Windows test: after the first bursts, Google let in only ~2-8 GB of large video per hour.
    START_GB, MIN_GB, MAX_GB, STEP_GB = 20.0, 2.0, 60.0, 5.0
    CALM_HOURS = 3.0
    WINDOW_S = 3600.0
    # For the time-left estimate only (never for the pace itself): what Google really let in
    # per day over the long run, gaps included. Windows test: ~55 GB in 14.5 h after the first
    # limit. Until our own run has 6 hours of history since its first limit, assume this.
    ESTIMATE_GB_PER_DAY = 80.0
    ESTIMATE_MIN_HOURS = 6.0

    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = threading.Lock()

    def rate_gb(self) -> float:
        try:
            return float(self.db.get_kv("big_video_gb_per_hour") or self.START_GB)
        except (TypeError, ValueError):
            return self.START_GB

    def _recent(self) -> list[list[float]]:
        now = time.time()
        rows = self.db.get_kv("big_video_recent") or []
        return [r for r in rows if isinstance(r, list) and len(r) == 2 and now - float(r[0]) < self.WINDOW_S]

    def window_empty(self) -> bool:
        return not self._recent()

    def allowance(self) -> int:
        """Bytes of large items that may be added right now."""
        used = sum(float(b) for _t, b in self._recent())
        return max(0, int(self.rate_gb() * 1e9 - used))

    def next_room_in(self) -> float:
        """Seconds until the oldest addition leaves the hour window."""
        rec = self._recent()
        return max(0.0, self.WINDOW_S - (time.time() - min(float(t) for t, _b in rec))) if rec else 0.0

    def record(self, nbytes: int) -> None:
        with self._lock:
            rec = self._recent() + [[time.time(), float(nbytes)]]
            self.db.set_kv("big_video_recent", rec)
            if self.db.get_kv("big_video_first_limit"):
                self.db.set_kv("big_video_bytes_since_limit",
                               float(self.db.get_kv("big_video_bytes_since_limit") or 0) + float(nbytes))
            calm_since = float(self.db.get_kv("big_video_calm_since") or time.time())
            if not self.db.get_kv("big_video_calm_since"):
                self.db.set_kv("big_video_calm_since", calm_since)
            rate = self.rate_gb()
            if rate < self.MAX_GB and time.time() - calm_since > self.CALM_HOURS * 3600:
                self.db.set_kv("big_video_gb_per_hour", min(self.MAX_GB, rate + self.STEP_GB))
                self.db.set_kv("big_video_calm_since", time.time())
                log.info("Large videos: Google has kept up for a while; now up to %.0f GB per hour",
                         min(self.MAX_GB, rate + self.STEP_GB))

    def realistic_gb_per_hour(self, now: float | None = None) -> float:
        """Long-run GB per hour of large videos, counting the hours Google blocks them."""
        now = time.time() if now is None else now
        try:
            first = float(self.db.get_kv("big_video_first_limit") or 0)
            done = float(self.db.get_kv("big_video_bytes_since_limit") or 0)
        except (TypeError, ValueError):
            first = done = 0.0
        hours = (now - first) / 3600 if first else 0.0
        if hours >= self.ESTIMATE_MIN_HOURS:
            seen = max(0.5, done / 1e9 / hours)
        else:
            seen = self.ESTIMATE_GB_PER_DAY / 24
        return min(self.rate_gb(), seen)

    def slow_down(self) -> float:
        with self._lock:
            rate = max(self.MIN_GB, self.rate_gb() / 2)
            self.db.set_kv("big_video_gb_per_hour", rate)
            self.db.set_kv("big_video_calm_since", time.time())
            if not self.db.get_kv("big_video_first_limit"):
                self.db.set_kv("big_video_first_limit", time.time())
            log.warning("Large videos: Google asked to slow down; now at most %.0f GB per hour", rate)
            return rate


def _piece_ok(path: Any, size: Any) -> bool:
    """A finished piece: made by us (written under a temporary name, then renamed) and still whole."""
    try:
        return bool(path) and size is not None and os.path.getsize(path) == int(size)
    except OSError:
        return False


def _add_flag(flags: str | None, flag: str) -> str:
    cur = [f for f in (flags or "").split(",") if f]
    if flag not in cur:
        cur.append(flag)
    return ",".join(cur)


def _in_window(now: dt.time, start: str, end: str) -> bool:
    try:
        s = dt.time.fromisoformat(start)
        e = dt.time.fromisoformat(end)
    except ValueError:
        return False
    if s <= e:
        return s <= now < e
    return now >= s or now < e


def time_left(db: Database, progress: dict[str, Any], quota: dict[str, Any],
              upload: dict[str, Any] | None, now: float | None = None) -> dict[str, Any] | None:
    """Overall time left, counting the three things that can hold the upload back:
    the connection speed, Google's pace for large videos (BigVideoPace) and Google's daily
    request limit. The slowest of the three decides. A pause Google is imposing right now has
    no known end, so it is flagged rather than guessed."""
    files, rem = int(progress.get("remaining_files") or 0), int(progress.get("remaining_bytes") or 0)
    if progress.get("done") or files <= 0:
        return None
    now = time.time() if now is None else now
    speed = float((upload or {}).get("speed_bps") or 0)
    if speed <= 0 or (upload or {}).get("phase") != "uploading":
        speed = float((upload or {}).get("avg_bps") or 0)
        if speed <= 0:
            try:
                speed = float(db.get_kv("avg_upload_bps") or 0)
            except (TypeError, ValueError):
                speed = 0.0
    parts: dict[str, float] = {}
    if speed > 0:
        parts["speed"] = rem / speed
    big = int(progress.get("big_remaining_bytes") or 0)
    rate = BigVideoPace(db).realistic_gb_per_hour(now)
    if big:
        parts["pace"] = big / (rate * 1e9) * 3600
    chunk = int(db.get_settings().get("chunk_mb", 256)) * 1024 * 1024
    reqs = files + rem // max(1, chunk) + files // config.BATCH_CREATE_MAX_ITEMS + 1
    left_today = int(quota.get("remaining") or 0)
    limit = max(1, int(quota.get("limit") or config.REQUESTS_PER_DAY) - config.QUOTA_RESERVE)
    if reqs > left_today:
        try:
            reset = dt.datetime.fromisoformat(str(quota.get("resets_at"))).timestamp()
        except ValueError:
            reset = now + 86400
        extra_days = -(-(reqs - left_today) // limit) - 1
        parts["quota"] = max(0.0, reset - now) + extra_days * 86400
    if not parts:
        return None
    by = max(parts, key=lambda k: parts[k])
    secs = parts[by]
    return {"seconds": round(secs), "finish_at": now + secs, "by": by,
            "rate_gb_per_hour": rate, "big_bytes": big, "quota_days": round(reqs / limit, 1),
            "google_pause": bool(upload and (upload.get("phase") == "waiting_google" or upload.get("limit")))
            or bool(db.get_kv("google_limit_since"))}


def eta_seconds(remaining_bytes: int, speed_bps: float) -> float | None:
    if speed_bps <= 0:
        return None
    return remaining_bytes / speed_bps


def _pieces_done(db: Database, min_size: int = 0) -> int:
    """Bytes of split videos' pieces already in Google, for files not finished yet."""
    try:
        return int(db.scalar(
            "SELECT COALESCE(SUM(p.size),0) FROM parts p JOIN files f ON f.id=p.file_id "
            "WHERE p.status IN ('done','verified') AND f.size >= ? "
            f"AND f.status IN ({','.join(repr(x) for x in reports.REMAINING_STATES + ('needs_fix',))})",
            (min_size,)) or 0)
    except Exception:  # noqa: BLE001 - only an estimate
        return 0


def _big_remaining(db: Database, s: dict[str, Any]) -> int:
    """Bytes of large items still to add: a split video's pieces already in Google don't count."""
    big = int(s.get("big_remaining", {}).get("bytes", 0))
    if not big:
        return 0
    return max(0, big - _pieces_done(db, 1000000000))


def progress_numbers(db: Database, summary: dict[str, Any] | None = None) -> dict[str, Any]:
    """Overall progress by bytes for the big bar (all runs, whole library)."""
    s = summary if summary is not None else reports.summary(db)
    up, rem = s["uploaded"], s["remaining"]
    nf = s["needs_fix"]
    total = up["bytes"] + rem["bytes"] + nf["bytes"]
    # A split video still counts as one file to go, but its pieces already in Google are done bytes
    # (tester: "Still to go: 28.0 GB" when only 13.9 GB of pieces were left).
    pieces = _pieces_done(db)
    # Files whose bytes are already with Google, waiting only to be added to their album (items
    # are added 50 at a time): count their bytes as moved, so the ring moves during an upload
    # (real Mac: it sat at 2.4% for a whole short run).
    try:
        pieces += int(db.scalar("SELECT COALESCE(SUM(size),0) FROM files WHERE status='uploaded_bytes' "
                                "AND id NOT IN (SELECT file_id FROM parts)") or 0)
    except Exception:  # noqa: BLE001 - only a progress figure
        pass
    pieces = min(pieces, rem["bytes"] + nf["bytes"])
    done_bytes = up["bytes"] + pieces
    pct = (100.0 * done_bytes / total) if total else 0.0
    return {"uploaded_bytes": done_bytes, "uploaded_files": up["count"],
            "remaining_bytes": rem["bytes"] + nf["bytes"] - pieces,
            "remaining_files": rem["count"] + nf["count"], "total_bytes": total,
            "big_remaining_bytes": _big_remaining(db, s),
            "percent": round(pct, 2) if total else 0.0,
            # Big videos still waiting to be split count as left to do (e.g. ffmpeg was missing and
            # has been installed since), unless the user chose to skip them.
            "done": total > 0 and rem["count"] == 0 and (
                nf["count"] == 0 or db.get_settings().get("big_video_action") == "skip")}

