"""iPhone Live Photos (a photo + a short .MOV) -> one Google motion photo.

Google Photos can't link the two halves of a Live Photo after upload, and the Library API has
no way to pair them. A *motion photo* can carry both in one file: a JPEG with the clip (as real
MP4) appended after it, described by Google's GCamera/Container XMP. The owner proved that one
uploaded through uploads + batchCreate plays as a motion photo.

Rules (owner, 2026-12-19): on by default (setting `motion_photos`); originals are never touched
(the merged file is made in the work folder and deleted once Google confirms it); photos that
already are motion photos are left alone; anything that can't be merged safely goes up as two
files, exactly as before.

Ledger: the still gets flag `motion_pair` (uploads as "<stem>.MP.jpg"); its video becomes
`skipped` / reason `in_motion_photo` with `duplicate_of` = the still's id. After Google confirms,
the still's flag becomes `motion_photo`. A failed merge sets `motion_failed` on the still and
puts the video back to `ready`.
"""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import threading
from typing import Any

from . import fixers, media, preflight
from .db import UPLOAD_STATES, Database

log = logging.getLogger("photomover.motion")

PAIR_FLAG = "motion_pair"
DONE_FLAG = "motion_photo"
FAILED_FLAG = "motion_failed"
REASON = "in_motion_photo"
STILL_EXTS = frozenset({".heic", ".heif", ".jpg", ".jpeg"})
VIDEO_EXTS = frozenset({".mov", ".mp4"})
MAX_CLIP_BYTES = 100 * 1024 * 1024  # Live Photo clips are ~3 s and a few MB
MAX_CLIP_SECONDS = 10.0
JPEG_QUALITY = 95  # with 4:4:4 chroma: visually lossless; 100 would ~double the size for nothing

XMP_NS = b"http://ns.adobe.com/xap/1.0/\x00"
XMP_EXT_NS = b"http://ns.adobe.com/xmp/extension/\x00"


def _flags(s: str | None) -> set[str]:
    return {f for f in (s or "").split(",") if f}


def _join(flags: set[str]) -> str:
    return ",".join(sorted(flags))


def upload_name(relpath: str) -> str:
    return os.path.splitext(os.path.basename(relpath))[0] + ".MP.jpg"


# ---------------------------------------------------------------------------- pairing (ledger)


def apply(db: Database, settings: dict[str, Any]) -> dict[str, int]:
    """Bring the ledger's Live Photo pairs in line with the setting. Run when an upload starts
    (nothing is in flight then). Never touches a file Google already has or may have."""
    on = bool(settings.get("motion_photos", True))
    exts = tuple(sorted(STILL_EXTS | VIDEO_EXTS))
    rows = db.query(
        f"SELECT id, source_id, relpath, ext, size, status, reason, flags, duplicate_of, session_url, "
        f"bytes_sent, upload_path FROM files WHERE missing=0 AND is_excluded=0 "
        f"AND lower(ext) IN ({','.join('?' * len(exts))})", exts)
    groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault((r["source_id"], preflight._stem_key(r["relpath"])), []).append(dict(r))
    out = {"paired": 0, "unpaired": 0}

    def fresh(r: dict[str, Any]) -> bool:  # not started: safe to change how it goes up
        return (r["status"] in ("ready", "queued") and not r["session_url"]
                and not int(r["bytes_sent"] or 0) and not r["upload_path"])

    with db.write():
        for g in groups.values():
            stills = [r for r in g if r["ext"].lower() in STILL_EXTS]
            vids = [r for r in g if r["ext"].lower() in VIDEO_EXTS]
            if len(stills) != 1 or len(vids) != 1:
                continue
            s, v = stills[0], vids[0]
            sf = _flags(s["flags"])
            linked = v["status"] == "skipped" and v["reason"] == REASON
            if sf & {PAIR_FLAG, DONE_FLAG} and (s["status"] in UPLOAD_STATES or s["status"] == "failed"):
                # The motion photo is (or may be) with Google: the video must never go up on its own.
                if not linked and fresh(v):
                    _skip_video(db, v, s["id"])
                continue
            if on and fresh(s) and FAILED_FLAG not in sf and int(v["size"] or 0) <= MAX_CLIP_BYTES and (
                    fresh(v) or linked):
                if not linked:
                    _skip_video(db, v, s["id"])
                if PAIR_FLAG not in sf:
                    db.conn.execute("UPDATE files SET flags=? WHERE id=?", (_join(sf | {PAIR_FLAG}), s["id"]))
                    out["paired"] += 1
                continue
            if (not on or FAILED_FLAG in sf) and fresh(s):
                if PAIR_FLAG in sf:
                    db.conn.execute("UPDATE files SET flags=? WHERE id=?", (_join(sf - {PAIR_FLAG}), s["id"]))
                if linked:
                    db.set_status(v["id"], "ready", reason=None, duplicate_of=None)
                    out["unpaired"] += 1
    if out["paired"] or out["unpaired"]:
        log.info("Live Photos: %d will go up as motion photos, %d back to separate files",
                 out["paired"], out["unpaired"])
    return out


def _skip_video(db: Database, v: dict[str, Any], still_id: int) -> None:
    if v["status"] == "queued":
        db.set_status(v["id"], "ready")
    db.set_status(v["id"], "skipped", reason=REASON, duplicate_of=still_id)


def unpair(db: Database, still_id: int, why: str) -> None:
    """A merge failed: photo and video go up separately (as before this feature)."""
    with db.write():
        cur = db.scalar("SELECT flags FROM files WHERE id=?", (still_id,)) or ""
        db.conn.execute("UPDATE files SET flags=?, upload_path=NULL WHERE id=?",
                        (_join((_flags(cur) - {PAIR_FLAG}) | {FAILED_FLAG}), still_id))
        for r in db.query("SELECT id FROM files WHERE duplicate_of=? AND status='skipped' AND reason=?",
                          (still_id, REASON)):
            db.set_status(r["id"], "ready", reason=None, duplicate_of=None)
    db.event("motion_failed", f"Live Photo not merged ({why}); the photo and its video go up separately",
             level="info", file_id=still_id)


def partner(db: Database, still_id: int) -> dict[str, Any] | None:
    r = db.one("SELECT * FROM files WHERE duplicate_of=? AND status='skipped' AND reason=?", (still_id, REASON))
    return dict(r) if r else None


# ---------------------------------------------------------------------------- making the file


def _xmp(mp4_len: int, ts_us: int) -> bytes:
    x = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:GCamera="http://ns.google.com/photos/1.0/camera/" '
        'xmlns:Container="http://ns.google.com/photos/1.0/container/" '
        'xmlns:Item="http://ns.google.com/photos/1.0/container/item/" '
        f'GCamera:MotionPhoto="1" GCamera:MotionPhotoVersion="1" GCamera:MotionPhotoPresentationTimestampUs="{ts_us}" '
        f'GCamera:MicroVideo="1" GCamera:MicroVideoVersion="1" GCamera:MicroVideoOffset="{mp4_len}" '
        f'GCamera:MicroVideoPresentationTimestampUs="{ts_us}">'
        '<Container:Directory><rdf:Seq>'
        '<rdf:li rdf:parseType="Resource"><Container:Item Item:Mime="image/jpeg" Item:Semantic="Primary" '
        'Item:Length="0" Item:Padding="0"/></rdf:li>'
        '<rdf:li rdf:parseType="Resource"><Container:Item Item:Mime="video/mp4" Item:Semantic="MotionPhoto" '
        f'Item:Length="{mp4_len}" Item:Padding="0"/></rdf:li>'
        '</rdf:Seq></Container:Directory></rdf:Description></rdf:RDF></x:xmpmeta>'
    )
    packet = ('<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>' + x + '<?xpacket end="w"?>').encode()
    return XMP_NS + packet


def _segments(jpeg: bytes) -> tuple[list[tuple[int, bytes]], int]:
    """The APPn/COM segments right after SOI, and where the rest of the file starts."""
    if jpeg[:2] != b"\xff\xd8":
        raise fixers.FixError("the photo is not a JPEG")
    i, segs = 2, []
    while i + 4 <= len(jpeg) and jpeg[i] == 0xFF:
        m = jpeg[i + 1]
        if not (0xE0 <= m <= 0xEF or m == 0xFE):
            break
        n = int.from_bytes(jpeg[i + 2:i + 4], "big")
        if n < 2 or i + 2 + n > len(jpeg):
            raise fixers.FixError("the photo's JPEG header is damaged")
        segs.append((m, jpeg[i + 4:i + 2 + n]))
        i += 2 + n
    return segs, i


def is_motion_photo(jpeg_head: bytes) -> bool:
    try:
        segs, _ = _segments(jpeg_head)
    except fixers.FixError:
        return False
    return any(m == 0xE1 and b.startswith(XMP_NS) and (b"MotionPhoto" in b or b"MicroVideo" in b)
               for m, b in segs)


def with_xmp(jpeg: bytes, xmp_payload: bytes) -> bytes:
    """The JPEG with its own XMP replaced by ours (placed after APP0 / Exif), else unchanged."""
    segs, rest = _segments(jpeg)
    kept = [(m, b) for m, b in segs if not (m == 0xE1 and (b.startswith(XMP_NS) or b.startswith(XMP_EXT_NS)))]
    at = 0
    for k, (m, b) in enumerate(kept):
        if m == 0xE0 or (m == 0xE1 and b.startswith(b"Exif\x00\x00")):
            at = k + 1
    kept.insert(at, (0xE1, xmp_payload))
    out = bytearray(b"\xff\xd8")
    for m, b in kept:
        if len(b) + 2 > 0xFFFF:
            raise fixers.FixError("the photo's metadata is too large")
        out += bytes((0xFF, m)) + (len(b) + 2).to_bytes(2, "big") + b
    return bytes(out) + jpeg[rest:]


def heic_to_jpeg(src: str) -> bytes:
    """Full resolution, quality 95, 4:4:4, with the ICC profile and all EXIF (date, GPS...)."""
    try:
        import pillow_heif
        from PIL import Image

        pillow_heif.register_heif_opener()
        with open(src, "rb") as fh:  # read-only
            im = Image.open(io.BytesIO(fh.read()))
            im.load()
    except Exception as e:
        raise fixers.FixError(f"could not read the HEIC photo ({type(e).__name__})") from e
    exif = im.getexif()
    exif[0x0112] = 1  # the decoder already turned the pixels upright
    icc = im.info.get("icc_profile")
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    buf = io.BytesIO()
    kw: dict[str, Any] = {"quality": JPEG_QUALITY, "subsampling": 0, "optimize": True, "exif": exif.tobytes()}
    if icc:
        kw["icc_profile"] = icc
    try:
        im.save(buf, "JPEG", **kw)
    except Exception as e:
        raise fixers.FixError(f"could not write the photo as JPEG ({type(e).__name__})") from e
    return buf.getvalue()


def _probe(exe: str, src: str) -> dict[str, Any]:
    try:
        r = subprocess.run([exe, "-v", "error", "-show_entries",
                            "stream=index,codec_type,codec_name,codec_tag_string:format=duration",
                            "-of", "json", src], capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
        return json.loads(r.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise fixers.FixError(f"could not read the video ({type(e).__name__})") from e


def still_time_us(exe: str, src: str, info: dict[str, Any]) -> int:
    """Apple's still-image-time track holds one sample at the moment the photo was taken."""
    for s in info.get("streams") or []:
        if s.get("codec_type") != "data" or s.get("codec_tag_string") != "mebx":
            continue
        try:
            r = subprocess.run([exe, "-v", "error", "-select_streams", str(s["index"]), "-show_entries",
                                "packet=pts_time", "-of", "csv=p=0", src],
                               capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
            pts = [x for x in r.stdout.decode().split() if x and x != "N/A"]
            if len(pts) == 1:
                return max(0, int(float(pts[0]) * 1_000_000))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
    return -1  # "not specified": Google picks


def _content_ids(still: str, video: str) -> tuple[str | None, str | None]:
    exe = media.exiftool_path()
    if not exe:
        return None, None
    try:
        r = subprocess.run([exe, "-j", "-n", "-ContentIdentifier", still, video], capture_output=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        data = json.loads(r.stdout.decode("utf-8", "replace") or "[]")
        ids = [str(d["ContentIdentifier"]) if d.get("ContentIdentifier") else None for d in data]
        return (ids + [None, None])[0], (ids + [None, None])[1]
    except (OSError, ValueError, subprocess.TimeoutExpired, KeyError, TypeError):
        return None, None


def make(row: dict[str, Any], still: str, video: str, settings: dict[str, Any],
         cancel: threading.Event | None = None) -> str:
    """Build <work>/motion/<id>_<stem>.MP.jpg from a Live Photo pair. Sources are only read."""
    ff, fp = fixers.ffmpeg_path(), media.ffprobe_path()
    if not ff or not fp:
        raise fixers.FixError("ffmpeg is not installed")
    vsize = os.path.getsize(video)
    if vsize > MAX_CLIP_BYTES:
        raise fixers.FixError("the video is too long for a Live Photo")
    info = _probe(fp, video)
    streams = info.get("streams") or []
    vs = [s for s in streams if s.get("codec_type") == "video"]
    if not vs:
        raise fixers.FixError("the video has no picture track")
    try:
        dur = float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    if dur > MAX_CLIP_SECONDS:
        raise fixers.FixError("the video is too long for a Live Photo")
    a, b = _content_ids(still, video)
    if a and b and a != b:
        raise fixers.FixError("the photo and video are not the same Live Photo")
    ext = os.path.splitext(still)[1].lower()
    if ext in (".jpg", ".jpeg"):
        with open(still, "rb") as fh:
            jpeg = fh.read()
        if is_motion_photo(jpeg[:262144]):
            raise fixers.FixError("the photo already is a motion photo")
    else:
        jpeg = heic_to_jpeg(still)

    dest_dir = fixers.work_dir(settings) / "motion"
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = upload_name(row["relpath"])
    dest = dest_dir / f"{row['id']}_{name}"
    need = len(jpeg) * 2 + vsize * 3 + 10**6
    fixers.reserve_space(settings, need)
    mp4 = fixers._tmp_name(dest_dir, row["id"], "clip.mp4")
    tmp = fixers._tmp_name(dest_dir, row["id"], name)
    try:
        audio = [s for s in streams if s.get("codec_type") == "audio"]
        cmd = [ff, "-nostdin", "-y", "-v", "error", "-i", video, "-map", "0:v:0"]
        if audio:
            cmd += ["-map", "0:a:0", "-c:a", "copy" if audio[0].get("codec_name") == "aac" else "aac"]
            if audio[0].get("codec_name") != "aac":
                cmd += ["-b:a", "128k"]
        cmd += ["-c:v", "copy"]  # the picture is never re-encoded
        if vs[0].get("codec_name") == "hevc":
            cmd += ["-tag:v", "hvc1"]
        cmd += ["-map_metadata", "0", "-movflags", "+faststart", "-f", "mp4", str(mp4)]
        fixers._run(cmd, timeout=120, cancel=cancel)
        clip = mp4.read_bytes()
        if len(clip) < 16 or clip[4:8] != b"ftyp" or clip[8:12] == b"qt  ":
            raise fixers.FixError("could not turn the video into MP4")
        ts = still_time_us(fp, video, info)
        tmp.write_bytes(with_xmp(jpeg, _xmp(len(clip), ts)) + clip)
        tmp.replace(dest)
        return str(dest)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    finally:
        mp4.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
        fixers.release_space(need)


