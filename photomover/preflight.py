"""Pre-flight rules: decide ready / skipped / needs_fix / duplicate for every file.

Everything here is pure (no I/O) so every rule is unit-tested in isolation.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from . import config
from .dates import parse_filename_date, parse_folder_date

PHOTO = "photo"
VIDEO = "video"
OTHER = "other"


def ext_of(name: str) -> str:
    # "IMG_1.jpg " (trailing space) is still a JPEG.
    return os.path.splitext(name.rstrip())[1].lower()


def media_kind(ext: str) -> str:
    if ext in config.PHOTO_EXTS or ext in config.RAW_EXTS or ext in config.MAY_FAIL_PHOTO_EXTS:
        return PHOTO
    if ext in config.VIDEO_EXTS:
        return VIDEO
    return OTHER


@dataclass
class Decision:
    status: str
    reason: str | None = None
    flags: set[str] = field(default_factory=set)

    def flags_str(self) -> str:
        return ",".join(sorted(self.flags))


def classify_basic(ext: str, size: int) -> Decision | None:
    """Rules decidable from the directory listing alone (no file reads).

    Returns a final Decision for files that can never upload, or None when the file
    needs metadata analysis before deciding.
    """
    if ext in config.SIDECAR_EXTS:
        return Decision("skipped", "sidecar")
    if ext in config.UNSUPPORTED_MEDIA_EXTS:
        return Decision("skipped", "unsupported_type")
    kind = media_kind(ext)
    if kind == OTHER:
        return Decision("skipped", "not_media")
    if size == 0:
        return Decision("skipped", "zero_bytes")
    if kind == VIDEO and size > config.MAX_VIDEO_BYTES:
        return Decision("needs_fix", "too_big_video")
    if kind == PHOTO and size > config.MAX_PHOTO_BYTES:
        return Decision("skipped", "too_big_photo")
    return None


def classify_full(f: Mapping[str, Any], settings: Mapping[str, Any] | None = None) -> Decision:
    """Final decision for one file after metadata is known (duplicates handled separately).

    `f` needs: ext, size, media_kind, width, height, date_source, and optionally
    unreadable (bool) and metadata_error (str).
    """
    settings = settings or config.DEFAULT_SETTINGS
    ext = f["ext"]
    size = int(f["size"])
    basic = classify_basic(ext, size)
    if basic is not None:
        return basic
    if f.get("unreadable"):
        return Decision("skipped", "unreadable")
    kind = f["media_kind"]
    flags: set[str] = set()
    w, h = f.get("width"), f.get("height")
    min_dim = int(settings.get("min_dimension", config.MIN_DIMENSION) or 0)
    if kind == PHOTO and w and h:
        if w * h > config.MAX_PHOTO_PIXELS:
            return Decision("skipped", "too_big_photo")
        if min_dim and (w < min_dim or h < min_dim):
            return Decision("skipped", "too_small")
    if kind == PHOTO and size > config.RECOMMENDED_PHOTO_BYTES:
        flags.add("large_photo")
    if ext in config.MAY_FAIL_PHOTO_EXTS:
        flags.add("may_fail_type")
    if f.get("metadata_error") and not (w and h):
        flags.add("metadata_error")
    ds = f.get("date_source") or "none"
    if ds == "filename":
        flags.add("date_from_filename")
    elif ds == "folder":
        flags.add("date_from_folder")
    elif ds == "mtime":
        flags.add("date_from_mtime")
    elif ds == "none":
        flags.add("no_date")
    return Decision("ready", None, flags)


# --------------------------------------------------------------------------- dates


def resolve_date(
    embedded: tuple[str, str] | None,
    filename: str,
    dir_relpath: str,
    root_name: str,
    mtime: float | None,
    use_mtime: bool,
) -> tuple[str | None, str, str | None]:
    """Pick the capture date. Returns (iso_date, date_source, precision)."""
    import datetime as dt

    if embedded:
        return embedded[0], "exif", embedded[1]
    got = parse_filename_date(filename)
    if got:
        return got[0], "filename", got[1]
    got = parse_folder_date(dir_relpath, root_name)
    if got:
        return got[0], "folder", got[1]
    if use_mtime and mtime:
        try:
            return dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%dT%H:%M:%S"), "mtime", "second"
        except (OverflowError, OSError, ValueError):
            pass
    return None, "none", None


# --------------------------------------------------------------------------- duplicates

_DATE_RANK = {"exif": 0, "filename": 1, "folder": 2, "mtime": 3, "none": 4, None: 5}


def keeper_sort_key(f: Mapping[str, Any]) -> tuple[Any, ...]:
    """Lower is better: best date info, then shortest path, then oldest record."""
    return (_DATE_RANK.get(f.get("date_source"), 5), len(f["relpath"]), f["relpath"], f["id"])


def plan_duplicates(groups: Iterable[list[Mapping[str, Any]]]) -> dict[int, int]:
    """Given groups of files with identical content, return {duplicate_id: keeper_id}.

    If a group already contains an uploaded/done item, that one is the keeper so we never
    upload the same content twice.
    """
    from .db import UPLOAD_STATES

    out: dict[int, int] = {}
    for g in groups:
        if len(g) < 2:
            continue
        uploaded = [f for f in g if f.get("status") in UPLOAD_STATES]
        pool = uploaded or list(g)
        keeper = min(pool, key=keeper_sort_key)
        for f in g:
            if f["id"] != keeper["id"] and f.get("status") not in UPLOAD_STATES:
                out[f["id"]] = keeper["id"]
    return out


# --------------------------------------------------------------------------- live photos & sidecars


def _stem_key(relpath: str) -> str:
    base = relpath.rsplit("/", 1)
    d = base[0] if len(base) == 2 else ""
    name = base[-1]
    stem, ext = os.path.splitext(name)
    if ext.lower() in config.SIDECAR_EXTS:
        inner, inner_ext = os.path.splitext(stem)  # IMG_1234.JPG.xmp -> IMG_1234
        if inner and media_kind(inner_ext.lower()) != OTHER:
            stem = inner
    return f"{d}/{stem}".lower()


def find_live_pairs_and_sidecars(
    files: Iterable[Mapping[str, Any]],
) -> tuple[set[int], set[int]]:
    """Return (ids that are part of a Live Photo pair, ids of media that have a sidecar)."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for f in files:
        groups.setdefault(_stem_key(f["relpath"]), []).append(f)
    live: set[int] = set()
    with_sidecar: set[int] = set()
    for g in groups.values():
        if len(g) < 2:
            continue
        stills = [f for f in g if f["ext"] in config.LIVE_PHOTO_STILL_EXTS]
        vids = [f for f in g if f["ext"] in config.LIVE_PHOTO_VIDEO_EXTS]
        if stills and vids:
            for f in stills + vids:
                live.add(f["id"])
        if any(f["ext"] in config.SIDECAR_EXTS for f in g):
            for f in g:
                if f["ext"] not in config.SIDECAR_EXTS and media_kind(f["ext"]) != OTHER:
                    with_sidecar.add(f["id"])
    return live, with_sidecar
