"""Notifications: macOS banners and (optionally) phone push via ntfy.

ntfy topics are readable by anyone who knows the name, so messages sent there never contain
file paths, names or account details: only counts and states.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

import httpx

from . import mac
from .db import Database

log = logging.getLogger("photomover.notify")

# Events worth a notification (spec 6.10) and whether they may go to the phone.
KINDS = {"finished", "stalled", "drive", "quota", "errors", "network", "auth", "blocked", "verify", "test",
         "google", "storage"}
GENERIC = {
    "finished": "Upload finished.",
    "stalled": "Uploads stalled; reconnecting automatically.",
    "drive": "The photo drive was disconnected. Reconnect it to continue.",
    "quota": "Daily Google limit reached; resuming automatically after the reset.",
    "errors": "Many upload errors in the last hour. Check Photo Mover.",
    "network": "Internet connection lost; will resume automatically.",
    "auth": "Google sign-in expired. Open Photo Mover and sign in again.",
    "blocked": "Google refused uploads. Open Photo Mover for details.",
    "verify": "Verification finished.",
    "google": "Google Photos is having problems; retrying automatically.",
    "storage": "Google storage is full. Free up space, then press Resume in Photo Mover.",
    "test": "Test notification from Photo Mover.",
}
_COUNTS = re.compile(r"\b(\d[\d,]*\s+(files?|failed|uploaded|GB|MB|TB|missing|confirmed))\b")


class Notifier:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def __call__(self, kind: str, title: str, message: str) -> dict[str, Any]:
        return self.send(kind, title, message)

    def send(self, kind: str, title: str, message: str, force: bool = False) -> dict[str, Any]:
        s = self.db.get_settings()
        out: dict[str, Any] = {"mac": False, "ntfy": None}
        with self._lock:
            # Don't repeat the same kind of alert more than every 10 minutes.
            if not force and time.monotonic() - self._last.get(kind, -1e9) < 600:
                return out
            self._last[kind] = time.monotonic()
        if s.get("notify_mac", True):
            mac.notify(title, message[:200])
            out["mac"] = True
        topic = str(s.get("ntfy_topic") or "").strip()
        if topic:
            out["ntfy"] = self._ntfy(str(s.get("ntfy_server") or "https://ntfy.sh"), topic, kind, message)
        return out

    @staticmethod
    def phone_text(kind: str, message: str) -> str:
        base = GENERIC.get(kind, "Photo Mover needs attention.")
        counts = ", ".join(m.group(1) for m in _COUNTS.finditer(message))[:120]
        return f"{base} {counts}".strip() if kind in ("finished", "verify") and counts else base

    def _ntfy(self, server: str, topic: str, kind: str, message: str) -> str:
        url = server.rstrip("/") + "/" + topic
        try:
            r = httpx.post(url, content=self.phone_text(kind, message).encode("utf-8"),
                           headers={"Title": "Photo Mover", "Tags": "camera"}, timeout=15)
            if r.status_code >= 400:
                log.warning("ntfy answered %s", r.status_code)
                return f"error {r.status_code}"
            return "sent"
        except httpx.HTTPError as e:
            log.warning("ntfy failed: %s", type(e).__name__)
            return f"error {type(e).__name__}"
