"""Pre-flight checklist before uploading (spec 6.7): each item ok / warn / fail with a fix.

Warnings never block; failures do (e.g. not signed in, drive missing).
"""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import asdict, dataclass
from typing import Any

from . import fixers, mac, media
from .db import Database

log = logging.getLogger("photomover.checklist")

_wifi_cache: tuple[float, dict[str, Any]] | None = None


@dataclass
class Item:
    key: str
    label: str
    state: str  # ok | warn | fail
    detail: str = ""


def _wifi() -> dict[str, Any]:
    global _wifi_cache
    if _wifi_cache and time.time() - _wifi_cache[0] < 300:
        return _wifi_cache[1]
    w = mac.wifi_status()
    _wifi_cache = (time.time(), w)
    return w


def build(db: Database, auth: Any, sources: list[dict[str, Any]], client: Any = None,
          quota: Any = None) -> list[dict[str, Any]]:
    items: list[Item] = []
    st = auth.status() if auth else {}
    if st.get("signed_in") and st.get("confirmed"):
        dom_note = "" if st.get("domain_ok", True) else f" - note: not an @{st.get('expected_domain')} address"
        items.append(Item("account", "Google account confirmed", "ok" if st.get("domain_ok", True) else "warn",
                          f"Uploading to {st.get('email')}{dom_note}"))
    elif st.get("signed_in"):
        items.append(Item("account", "Google account confirmed", "fail",
                          f"Confirm that {st.get('email')} is the right account (Setup)."))
    else:
        items.append(Item("account", "Signed in to Google", "fail",
                          st.get("client_error") or st.get("error") or "Sign in on the Setup screen."))
    if st.get("missing_scopes"):
        items.append(Item("scopes", "Google permissions", "fail", "Sign in again and tick every box."))

    if not sources:
        items.append(Item("drive", "Photo drive connected", "fail", "Add folders on the Sources screen."))
    else:
        bad = [s for s in sources if not s["connected"]]
        unread = [s for s in sources if s["connected"] and not s["readable"]]
        if bad:
            items.append(Item("drive", "Photo drive connected", "warn",
                              f"{len(bad)} source(s) not connected; their files wait until it's plugged in."))
        elif unread:
            items.append(Item("drive", "Photo drive readable", "fail", unread[0]["message"]))
        else:
            items.append(Item("drive", "Photo drive connected", "ok", ", ".join(s["path"] for s in sources)[:200]))

    items.append(Item("awake", "Mac stays awake while uploading",
                      "ok" if shutil.which("caffeinate") or not mac.IS_MAC else "warn",
                      "Uses macOS 'caffeinate' only while uploading; nothing is changed permanently."))
    pw = mac.power_status()
    if pw.get("on_battery"):
        items.append(Item("power", "Power adapter", "warn",
                          "Running on battery. Plug in the charger: a multi-day upload will drain it."))
    elif pw.get("on_battery") is False:
        items.append(Item("power", "Power adapter", "ok", "Plugged in"))
    if pw.get("low_power_mode"):
        items.append(Item("lowpower", "Low Power Mode", "warn",
                          "Low Power Mode is on; it can slow uploads. Turn it off in System Settings > Battery."))
    lid = mac.lid_closed()
    if lid:
        items.append(Item("lid", "Lid open", "warn",
                          "The lid is closed. Without an external display and power, the Mac sleeps anyway. "
                          "Keep the lid open."))
    if mac.IS_MAC:
        w = _wifi()
        dbm = w.get("signal_dbm")
        if dbm is not None:
            state = "ok" if dbm >= -67 else "warn"
            items.append(Item("wifi", "Wi-Fi signal", state,
                              f"{dbm} dBm" + ("" if state == "ok" else " - weak. Move closer to the router if you can.")))
    if client is not None:
        online = client.probe_internet()
        items.append(Item("internet", "Internet connection", "ok" if online else "fail",
                          "Google is reachable" if online else "Can't reach Google. Check Wi-Fi."))
    settings = db.get_settings()
    try:
        wd = fixers.work_dir(settings)
        free = shutil.disk_usage(wd).free
        need = int(settings.get("min_free_gb", 15)) * 10**9
        items.append(Item("disk", "Free space on this Mac", "ok" if free > need * 2 else "warn",
                          f"{free / 1e9:.0f} GB free (work folder {wd})"))
    except OSError as e:
        items.append(Item("disk", "Free space on this Mac", "warn", str(e)))
    tools = []
    if not media.exiftool_path():
        tools.append("exiftool (date fixes)")
    if not fixers.ffmpeg_path():
        tools.append("ffmpeg (videos over 10 GB)")
    items.append(Item("tools", "Helper tools", "ok" if not tools else "warn",
                      "exiftool and ffmpeg found" if not tools else
                      "Missing: " + ", ".join(tools) + ". Quit and start Photo Mover again while online; it installs them automatically."))
    if quota is not None:
        q = quota.snapshot()
        items.append(Item("quota", "Google daily limit", "ok" if q["remaining"] > 0 else "warn",
                          f"{q['used']:,} of {q['limit']:,} requests used today"
                          + ("" if q["remaining"] > 0 else " - uploads resume after the daily reset")))
    return [asdict(i) for i in items]


def apply_pmset(db: Database) -> tuple[bool, str]:
    """Optional: disk sleep off for the run (admin prompt); previous value remembered."""
    if db.get_kv("pmset_previous") is not None:
        return True, "already applied"
    prev = mac.pmset_value("disksleep")
    if prev is None:
        return False, "pmset not available"
    ok, err = mac.pmset_admin("disksleep", "0")
    if ok:
        db.set_kv("pmset_previous", {"disksleep": prev})
        db.event("pmset", f"Disk sleep turned off for the upload (was {prev}); restored when it ends")
    return ok, err


def restore_pmset(db: Database) -> tuple[bool, str]:
    prev = db.get_kv("pmset_previous")
    if not prev:
        return True, "nothing to restore"
    ok, err = mac.pmset_admin("disksleep", str(prev.get("disksleep", "10")))
    if ok:
        db.set_kv("pmset_previous", None)
        db.event("pmset", f"Disk sleep restored to {prev.get('disksleep')}")
    return ok, err
