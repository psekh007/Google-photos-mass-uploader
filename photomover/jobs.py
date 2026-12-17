"""One background job at a time (scan, self-test, export), with progress and cancel."""

from __future__ import annotations

import logging
import threading
import time
import traceback
from collections.abc import Callable
from typing import Any

from .scanner import Cancelled, DriveDisconnected, Progress

log = logging.getLogger("photomover.jobs")


class JobBusy(RuntimeError):
    pass


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.kind: str | None = None
        self.progress = Progress()
        self.cancel_event = threading.Event()
        self.last: dict[str, Any] | None = None  # {kind, ok, message, result, finished_at}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, kind: str, fn: Callable[[threading.Event, Progress], Any],
              on_done: Callable[[dict[str, Any]], None] | None = None) -> None:
        with self._lock:
            if self.running:
                raise JobBusy(f"Already busy: {self.kind}")
            self.kind = kind
            self.cancel_event = threading.Event()
            self.progress = Progress()
            self.progress.set(phase="starting", started_at=time.time())
            cancel, progress = self.cancel_event, self.progress

            def runner() -> None:
                t0 = time.time()
                outcome: dict[str, Any] = {"kind": kind, "ok": False, "message": "", "result": None}
                try:
                    outcome["result"] = fn(cancel, progress)
                    outcome["ok"] = True
                    outcome["message"] = f"{kind} finished in {time.time() - t0:.0f}s"
                except Cancelled:
                    outcome["message"] = f"{kind} stopped. Progress is saved; start again to continue."
                except DriveDisconnected as e:
                    outcome["message"] = f"The drive was disconnected ({e}). Reconnect it and start again."
                except Exception as e:
                    log.exception("Job %s crashed", kind)
                    outcome["message"] = f"{kind} failed: {type(e).__name__}: {e}"
                    outcome["traceback"] = traceback.format_exc()[-4000:]
                finally:
                    outcome["finished_at"] = time.time()
                    progress.set(phase="idle", current="")
                    self.last = outcome
                    log.info("Job %s ended: %s", kind, outcome["message"])
                    if on_done:
                        try:
                            on_done(outcome)
                        except Exception:
                            log.exception("on_done handler failed")

            self._thread = threading.Thread(target=runner, name=f"job-{kind}", daemon=True)
            self._thread.start()

    def cancel(self) -> bool:
        if self.running:
            self.cancel_event.set()
            return True
        return False

    def join(self, timeout: float | None = None) -> None:
        t = self._thread
        if t is not None:
            t.join(timeout)

    def snapshot(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "kind": self.kind if self.running else None,
            "cancelling": self.running and self.cancel_event.is_set(),
            "progress": self.progress.snapshot(),
            "last": {k: v for k, v in (self.last or {}).items() if k != "result"} or None,
        }
