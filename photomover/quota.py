"""Daily Google API request counter, kept in the ledger.

Google counts Library API requests per project per day and resets at midnight Pacific
time. Uploads (every chunk) and batchCreate/batchGet/album calls all count. We count every
request *before* sending it, so after a crash we over-count rather than under-count.
"""

from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from . import config
from .db import Database, now_iso

log = logging.getLogger("photomover.quota")


def pacific_now() -> dt.datetime:
    return dt.datetime.now(ZoneInfo(config.QUOTA_TIMEZONE))


def quota_day(now: dt.datetime | None = None) -> str:
    n = now or pacific_now()
    return n.astimezone(ZoneInfo(config.QUOTA_TIMEZONE)).date().isoformat()


def next_reset(now: dt.datetime | None = None) -> dt.datetime:
    """Next midnight Pacific (+5 minutes of slack), as an aware datetime."""
    n = (now or pacific_now()).astimezone(ZoneInfo(config.QUOTA_TIMEZONE))
    midnight = dt.datetime.combine(n.date() + dt.timedelta(days=1), dt.time(0, 5),
                                   tzinfo=ZoneInfo(config.QUOTA_TIMEZONE))
    return midnight


class QuotaExhausted(RuntimeError):
    def __init__(self, resume_at: dt.datetime, message: str = "") -> None:
        super().__init__(message or f"Daily Google limit reached; resuming at {resume_at.isoformat()}")
        self.resume_at = resume_at


class QuotaCounter:
    def __init__(self, db: Database, limit: int | None = None) -> None:
        self.db = db
        self._limit = limit

    @property
    def limit(self) -> int:
        if self._limit is not None:
            return self._limit
        return int(self.db.get_settings().get("daily_request_limit", config.REQUESTS_PER_DAY))

    def used_today(self) -> int:
        return int(self.db.scalar("SELECT requests FROM quota WHERE day=?", (quota_day(),)) or 0)

    def exhausted_today(self) -> bool:
        return bool(self.db.scalar("SELECT exhausted_at FROM quota WHERE day=?", (quota_day(),)))

    def remaining(self, reserve: int = 0) -> int:
        if self.exhausted_today():
            return 0
        return max(0, self.limit - reserve - self.used_today())

    def use(self, n: int = 1, reserve: int = 0) -> None:
        """Count n requests, or raise QuotaExhausted if that would pass today's limit."""
        day = quota_day()
        with self.db.write() as c:
            row = c.execute("SELECT requests, exhausted_at FROM quota WHERE day=?", (day,)).fetchone()
            used = row["requests"] if row else 0
            if (row and row["exhausted_at"]) or used + n > self.limit - reserve:
                raise QuotaExhausted(next_reset())
            c.execute("INSERT INTO quota(day, requests) VALUES(?, ?) "
                      "ON CONFLICT(day) DO UPDATE SET requests = requests + ?", (day, n, n))

    def mark_exhausted(self) -> dt.datetime:
        """Google told us the daily quota is used up (whatever our own count says)."""
        day = quota_day()
        with self.db.write() as c:
            c.execute("INSERT INTO quota(day, requests, exhausted_at) VALUES(?, 0, ?) "
                      "ON CONFLICT(day) DO UPDATE SET exhausted_at=excluded.exhausted_at", (day, now_iso()))
        return next_reset()

    def snapshot(self) -> dict[str, object]:
        used = self.used_today()
        return {"day": quota_day(), "used": used, "limit": self.limit,
                "remaining": self.remaining(), "exhausted": self.exhausted_today(),
                "resets_at": next_reset().isoformat()}
