"""Summaries (for UI/CLI) and CSV / HTML report exports."""

from __future__ import annotations

import csv
import datetime as dt
import html
import logging
from pathlib import Path
from typing import Any

from . import config
from .db import FLAGS, REASONS, Database

log = logging.getLogger("photomover.reports")

UPLOADED_STATES = ("done", "verified")
REMAINING_STATES = ("ready", "queued", "uploading", "uploaded_bytes", "failed")
WONT_STATES = ("skipped", "needs_fix")
FLAG_REPORT = ("no_date", "date_from_filename", "date_from_folder", "date_from_mtime", "may_fail_type",
               "live_photo", "has_sidecar", "changed_since_upload", "metadata_error", "large_photo")


def human_bytes(n: float | int | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def human_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "-"
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min"
    d, h = divmod(h, 24)
    return f"{d} d {h} h"


_ACTIVE = "f.missing=0 AND f.is_excluded=0 AND s.enabled=1"
_JOIN = "files f JOIN sources s ON s.id=f.source_id"


def summary(db: Database) -> dict[str, Any]:
    """Totals for the UI/CLI/reports in three table passes (fast enough for 400k files)."""
    by_status: dict[str, dict[str, int]] = {}
    kinds: dict[str, dict[str, int]] = {}
    total_n = total_b = media_n = media_b = pending = excl_n = excl_b = missing = 0
    big_n = big_b = 0  # still to go and 1 GB or more: Google adds these at a limited pace
    countable = {"ready", "queued", "uploading", "uploaded_bytes", "done", "verified", "failed"}
    for r in db.query(
        "SELECT f.status, f.media_kind, f.is_excluded, f.missing, (f.analyzed_at IS NULL) AS pend, "
        "(f.size >= 1000000000) AS big, "
        f"COUNT(*) n, COALESCE(SUM(f.size),0) b FROM {_JOIN} WHERE s.enabled=1 "
        "GROUP BY f.status, f.media_kind, f.is_excluded, f.missing, pend, big"
    ):
        n, b = int(r["n"]), int(r["b"])
        if r["missing"]:
            missing += n
            continue
        if r["is_excluded"]:
            excl_n += n
            excl_b += b
            continue
        total_n += n
        total_b += b
        if r["big"] and r["status"] in REMAINING_STATES + ("needs_fix",):
            big_n += n
            big_b += b
        st = by_status.setdefault(r["status"], {"count": 0, "bytes": 0})
        st["count"] += n
        st["bytes"] += b
        if r["media_kind"] != "other":
            media_n += n
            media_b += b
            if r["pend"]:
                pending += n
        if r["status"] in countable:
            k = kinds.setdefault(r["media_kind"], {"count": 0, "bytes": 0})
            k["count"] += n
            k["bytes"] += b

    def agg(states: tuple[str, ...]) -> dict[str, int]:
        return {
            "count": sum(by_status.get(s, {}).get("count", 0) for s in states),
            "bytes": sum(by_status.get(s, {}).get("bytes", 0) for s in states),
        }

    by_reason = [
        {"reason": r["reason"], "status": r["status"],
         "label": REASONS.get(r["reason"] or "") or r["reason"] or r["status"],
         "count": r["n"], "bytes": r["b"] or 0}
        for r in db.query(
            f"SELECT f.reason, f.status, COUNT(*) n, SUM(f.size) b FROM {_JOIN} WHERE {_ACTIVE} "
            "AND f.status IN ('skipped','needs_fix') GROUP BY f.reason, f.status ORDER BY n DESC"
        )
    ]
    cols = ", ".join(
        f"SUM(CASE WHEN instr(','||f.flags||',', ',{fl},')>0 THEN 1 ELSE 0 END) AS \"{fl}\"" for fl in FLAG_REPORT
    )
    frow = db.one(
        f"SELECT {cols} FROM {_JOIN} WHERE {_ACTIVE} AND f.flags<>'' "
        "AND f.status NOT IN ('skipped','duplicate')"
    )
    flag_counts = {fl: int(frow[fl] or 0) for fl in FLAG_REPORT if frow is not None and frow[fl]}
    # Videos over 10 GB are split (or shrunk) and uploaded unless the setting says skip: they
    # belong under "will be split", not "won't upload".
    big_action = db.get_settings().get("big_video_action", "split")
    will_fix = {"count": 0, "bytes": 0, "action": big_action}
    if big_action != "skip":
        for r in by_reason:
            if r["status"] == "needs_fix" and r["reason"] == "too_big_video":
                will_fix["count"] += r["count"]
                will_fix["bytes"] += r["bytes"]
                r["will_fix"] = True
                r["label"] = ("Video over 10 GB: will be split into pieces" if big_action == "split"
                              else "Video over 10 GB: will be shrunk (re-encoded)")
    wont = agg(WONT_STATES)
    wont = {"count": wont["count"] - will_fix["count"], "bytes": wont["bytes"] - will_fix["bytes"]}
    # Live Photo videos travel inside their photo (one motion photo): not "won't upload".
    in_motion = {"count": 0, "bytes": 0}
    for r in by_reason:
        if r["reason"] == "in_motion_photo":
            in_motion["count"] += r["count"]
            in_motion["bytes"] += r["bytes"]
            r["in_motion"] = True
    wont = {"count": wont["count"] - in_motion["count"], "bytes": wont["bytes"] - in_motion["bytes"]}
    return {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "total_files": total_n, "total_bytes": total_b,
        "media_files": media_n, "media_bytes": media_b,
        "by_status": by_status,
        "uploaded": agg(UPLOADED_STATES),
        "remaining": agg(REMAINING_STATES),
        "ready": agg(("ready",)),
        "duplicates": agg(("duplicate",)),
        "wont_upload": wont,
        "will_fix": will_fix,
        "in_motion_photo": in_motion,
        "needs_fix": agg(("needs_fix",)),
        "big_remaining": {"count": big_n, "bytes": big_b},
        "by_reason": by_reason,
        "flags": {k: {"count": v, "label": FLAGS.get(k, k)} for k, v in flag_counts.items()},
        "analysis_pending": pending,
        "excluded": {"count": excl_n, "bytes": excl_b},
        "missing": missing,
        "kinds": kinds,
    }


def full_path(row: Any) -> str:
    mount = row["last_mount_point"] or f"/Volumes/{row['volume_name_at_add']}"
    parts = [mount.rstrip("/")]
    if row["root_relpath"]:
        parts.append(row["root_relpath"])
    parts.append(row["relpath"])
    return "/".join(parts)


def list_files(
    db: Database, category: str, limit: int = 100, offset: int = 0
) -> tuple[list[dict[str, Any]], int]:
    """Files for a report category: 'wont', 'duplicate', 'no_date', 'flag:<name>', 'reason:<code>', 'missing'."""
    where = _ACTIVE
    params: list[Any] = []
    if category == "wont":
        where += (" AND f.status IN ('skipped','needs_fix') "
                  "AND COALESCE(f.reason,'') NOT IN ('not_media','in_motion_photo')")
    elif category == "wont_all":
        where += " AND f.status IN ('skipped','needs_fix')"
    elif category == "duplicate":
        where += " AND f.status='duplicate'"
    elif category == "missing":
        where = "f.missing=1 AND s.enabled=1"
    elif category.startswith("reason:"):
        where += " AND f.reason=?"
        params.append(category[7:])
    elif category.startswith("status:") and category[7:] in ("failed", "done", "verified", "queued", "uploading"):
        where += " AND f.status=?"
        params.append(category[7:])
    elif category.startswith("flag:"):
        where += " AND f.status NOT IN ('skipped','duplicate') AND (','||f.flags||',') LIKE ?"
        params.append(f"%,{category[5:]},%")
    else:
        raise ValueError(f"unknown category {category}")
    total = int(db.scalar(f"SELECT COUNT(*) FROM {_JOIN} WHERE {where}", params) or 0)
    rows = db.query(
        f"SELECT f.*, s.last_mount_point, s.volume_name_at_add, s.root_relpath, "
        f"d.relpath AS dup_relpath FROM {_JOIN} LEFT JOIN files d ON d.id=f.duplicate_of "
        f"WHERE {where} ORDER BY f.status, f.reason, f.size DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    )
    out = []
    for r in rows:
        out.append({
            "id": r["id"], "path": full_path(r), "relpath": r["relpath"], "size": r["size"],
            "size_h": human_bytes(r["size"]), "status": r["status"], "reason": r["reason"],
            "reason_label": REASONS.get(r["reason"] or "", r["reason"] or ""),
            "flags": [f for f in (r["flags"] or "").split(",") if f], "media_kind": r["media_kind"],
            "capture_date": r["capture_date"], "date_source": r["date_source"],
            "width": r["width"], "height": r["height"], "duration": r["duration"],
            "duplicate_of": r["dup_relpath"], "last_error": r["last_error"],
        })
    return out, total


# --------------------------------------------------------------------------- exports

CSV_COLUMNS = ["status", "reason", "explanation", "flags", "full_path", "size_bytes", "size",
               "kind", "capture_date", "date_source", "width", "height", "duration_s",
               "duplicate_of", "missing", "excluded", "last_error", "google_media_item_id", "google_photos_link"]


def _report_rows(db: Database):  # type: ignore[no-untyped-def]
    """Every file worth a human look: not ready, flagged, missing or excluded."""
    sql = (
        "SELECT f.*, s.last_mount_point, s.volume_name_at_add, s.root_relpath, d.relpath AS dup_relpath "
        "FROM files f JOIN sources s ON s.id=f.source_id LEFT JOIN files d ON d.id=f.duplicate_of "
        "WHERE s.enabled=1 AND (f.status NOT IN ('ready','done','verified') OR f.flags<>'' OR f.missing=1 "
        "OR f.is_excluded=1) ORDER BY f.missing, f.is_excluded, f.status, f.reason, f.source_id, f.relpath"
    )
    cur = db.conn.execute(sql)
    while True:
        batch = cur.fetchmany(2000)
        if not batch:
            break
        yield from batch


def _csv_row(r: Any) -> list[Any]:
    expl = REASONS.get(r["reason"] or "", "")
    flags = [f for f in (r["flags"] or "").split(",") if f]
    if not expl and flags:
        expl = "; ".join(FLAGS.get(f, f) for f in flags)
    dup = ""
    if r["dup_relpath"]:
        dup = r["dup_relpath"]
    return [r["status"], r["reason"] or "", expl, ";".join(flags), full_path(r), r["size"],
            human_bytes(r["size"]), r["media_kind"], r["capture_date"] or "", r["date_source"] or "",
            r["width"] or "", r["height"] or "", f"{r['duration']:.1f}" if r["duration"] else "",
            dup, r["missing"], r["is_excluded"], r["last_error"] or "", r["media_item_id"] or "",
            google_link(r["media_item_id"])]


def google_link(media_item_id: str | None) -> str:
    """Where an uploaded item opens in Google Photos (same form as the API's productUrl)."""
    return f"https://photos.google.com/lr/photo/{media_item_id}" if media_item_id else ""


def export_csv(db: Database, dest: Path | None = None) -> Path:
    config.reports_dir().mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = dest or config.reports_dir() / f"photomover-report-{stamp}.csv"
    tmp = dest.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8-sig") as fh:  # BOM so Excel/Numbers read UTF-8
        w = csv.writer(fh)
        w.writerow(CSV_COLUMNS)
        for r in _report_rows(db):
            w.writerow(_csv_row(r))
    tmp.replace(dest)
    log.info("CSV report written to %s", dest)
    return dest


HTML_SECTION_LIMIT = 2000


def export_html(db: Database, dest: Path | None = None) -> Path:
    config.reports_dir().mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = dest or config.reports_dir() / f"photomover-report-{stamp}.html"
    s = summary(db)
    e = html.escape
    out: list[str] = []
    out.append(
        "<!doctype html><html><head><meta charset='utf-8'><title>Photo Mover report</title><style>"
        "body{font:14px -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;margin:32px;color:#1d1d1f;max-width:1200px}"
        "h1{font-weight:600}h2{margin-top:32px;font-weight:600}table{border-collapse:collapse;width:100%}"
        "td,th{padding:6px 8px;border-bottom:1px solid #e5e5ea;text-align:left;vertical-align:top}"
        "th{background:#f5f5f7}.num{text-align:right;white-space:nowrap}.path{font-family:ui-monospace,Menlo,monospace;font-size:12px;word-break:break-all}"
        ".muted{color:#6e6e73}@media(prefers-color-scheme:dark){body{background:#1c1c1e;color:#f2f2f7}th{background:#2c2c2e}td,th{border-color:#3a3a3c}}"
        "</style></head><body>"
    )
    out.append(f"<h1>Photo Mover report</h1><p class='muted'>Generated {e(s['generated_at'])}</p>")
    out.append("<h2>Sources</h2><table><tr><th>Drive</th><th>Folder</th><th>Volume UUID</th><th>Last scan</th></tr>")
    for src in db.query("SELECT * FROM sources WHERE enabled=1 ORDER BY id"):
        out.append(f"<tr><td>{e(src['volume_name_at_add'])}</td><td class='path'>{e('/' + src['root_relpath'])}</td>"
                   f"<td class='path'>{e(src['volume_uuid'])}</td><td>{e(src['last_scan_completed_at'] or 'never')}</td></tr>")
    out.append("</table><h2>Totals</h2><table><tr><th>Category</th><th class='num'>Files</th><th class='num'>Size</th></tr>")
    rows = [("All files found", s["total_files"], s["total_bytes"]),
            ("Photos and videos", s["media_files"], s["media_bytes"]),
            ("Ready to upload", s["ready"]["count"], s["ready"]["bytes"]),
            ("Already uploaded", s["uploaded"]["count"], s["uploaded"]["bytes"]),
            ("Duplicates (skipped, saves space)", s["duplicates"]["count"], s["duplicates"]["bytes"]),
            ("Videos over 10 GB that will be split/shrunk and uploaded", s["will_fix"]["count"],
             s["will_fix"]["bytes"]),
            ("Won't upload", s["wont_upload"]["count"], s["wont_upload"]["bytes"]),
            ("Excluded folders", s["excluded"]["count"], s["excluded"]["bytes"])]
    for label, n, b in rows:
        out.append(f"<tr><td>{e(label)}</td><td class='num'>{n:,}</td><td class='num'>{human_bytes(b)}</td></tr>")
    out.append(f"<tr><td>Missing from drive since last scan</td><td class='num'>{s['missing']:,}</td><td></td></tr>")
    if s["analysis_pending"]:
        out.append(f"<tr><td>Still being analyzed</td><td class='num'>{s['analysis_pending']:,}</td><td></td></tr>")
    out.append("</table>")
    if s["by_reason"]:
        out.append("<h2>Why files won't upload</h2><table><tr><th>Reason</th><th>Status</th><th class='num'>Files</th><th class='num'>Size</th></tr>")
        for r in s["by_reason"]:
            out.append(f"<tr><td>{e(str(r['label']))}</td><td>{e(r['status'])}</td><td class='num'>{r['count']:,}</td>"
                       f"<td class='num'>{human_bytes(r['bytes'])}</td></tr>")
        out.append("</table>")
    if s["flags"]:
        out.append("<h2>Notes on files that will upload</h2><table><tr><th>Note</th><th class='num'>Files</th></tr>")
        for _k, v in s["flags"].items():
            out.append(f"<tr><td>{e(v['label'])}</td><td class='num'>{v['count']:,}</td></tr>")
        out.append("</table>")

    out.append(f"<h2>File details</h2><p class='muted'>Up to {HTML_SECTION_LIMIT:,} files per section; the CSV export has every file.</p>")
    current: tuple[Any, ...] | None = None
    shown = 0
    for r in _report_rows(db):
        if r["missing"]:
            key: tuple[Any, ...] = ("Missing from drive",)
        elif r["is_excluded"]:
            key = ("In excluded folders",)
        elif r["status"] in ("skipped", "needs_fix", "duplicate"):
            key = (REASONS.get(r["reason"] or "", r["reason"] or r["status"]),)
        else:
            key = ("Will upload, with notes",)
        if key != current:
            if current is not None:
                out.append("</table>")
            current = key
            shown = 0
            out.append(f"<h3>{e(key[0])}</h3><table><tr><th>Path</th><th class='num'>Size</th><th>Date</th><th>Details</th></tr>")
        if shown >= HTML_SECTION_LIMIT:
            if shown == HTML_SECTION_LIMIT:
                out.append("<tr><td colspan=4 class='muted'>... more in the CSV export</td></tr>")
                shown += 1
            continue
        shown += 1
        flags = [FLAGS.get(f, f) for f in (r["flags"] or "").split(",") if f]
        detail = "; ".join(flags)
        if r["dup_relpath"]:
            detail = f"duplicate of {r['dup_relpath']}"
        if r["last_error"]:
            detail = (detail + "; " if detail else "") + r["last_error"]
        date = (r["capture_date"] or "")[:10]
        if date and r["date_source"] and r["date_source"] != "exif":
            date += f" ({r['date_source']})"
        out.append(f"<tr><td class='path'>{e(full_path(r))}</td><td class='num'>{human_bytes(r['size'])}</td>"
                   f"<td>{e(date)}</td><td>{e(detail)}</td></tr>")
    if current is not None:
        out.append("</table>")
    runs = db.query("SELECT * FROM runs ORDER BY id DESC LIMIT 50")
    if runs:
        out.append("<h2>Run history</h2><table><tr><th>Started</th><th>Ended</th><th>Mode</th><th>Stop reason</th></tr>")
        for r in runs:
            out.append(f"<tr><td>{e(r['started_at'])}</td><td>{e(r['ended_at'] or '')}</td><td>{e(r['mode'])}</td>"
                       f"<td>{e(r['stop_reason'] or '')}</td></tr>")
        out.append("</table>")
    out.append("</body></html>")
    tmp = dest.with_suffix(".tmp")
    tmp.write_text("\n".join(out), encoding="utf-8")
    tmp.replace(dest)
    log.info("HTML report written to %s", dest)
    return dest


def folder_tree(db: Database, source_id: int) -> list[dict[str, Any]]:
    """Per-folder aggregates (direct files only); the UI builds the tree from paths."""
    rows = db.query(
        "SELECT dir_relpath, COUNT(*) n, COALESCE(SUM(size),0) b, "
        "SUM(CASE WHEN media_kind<>'other' THEN 1 ELSE 0 END) m, MAX(is_excluded) ex "
        "FROM files WHERE source_id=? AND missing=0 GROUP BY dir_relpath ORDER BY dir_relpath",
        (source_id,),
    )
    return [{"dir": r["dir_relpath"], "files": r["n"], "bytes": r["b"], "media": r["m"], "excluded": bool(r["ex"])}
            for r in rows]
