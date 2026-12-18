"""Help undo date-fixed copies: gather them in one Google Photos album.

A date-fixed copy is a new file to Google, so when the original was already in the library the
user ends up with two. Photo Mover never deletes anything from Google Photos (spec rule 2): it
only puts the copies it uploaded into one album, where the user can look at them, select them all
and move them to the trash themselves.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from . import config
from .db import Database
from .photos_api import ApiError, PhotosClient
from .scanner import Cancelled, Progress

log = logging.getLogger("photomover.cleanup")

ALBUM_TITLE = "Photo Mover - date-fixed copies"
ALBUM_KEY = "fixed_copies_album_id"
DONE_FLAG = "in_fixed_copies_album"

# Copies this app uploaded (so Google lets it add them to an album) and hasn't gathered yet.
_WHERE = ("status IN ('done','verified') AND media_item_id IS NOT NULL AND (','||flags||',') LIKE '%,date_fixed,%' "
          "AND (','||flags||',') NOT LIKE '%,matched_existing,%'")


def counts(db: Database) -> dict[str, int]:
    total = int(db.scalar(f"SELECT COUNT(*) FROM files WHERE {_WHERE}") or 0)
    gathered = int(db.scalar(f"SELECT COUNT(*) FROM files WHERE {_WHERE} AND (','||flags||',') LIKE ?",
                             (f"%,{DONE_FLAG},%",)) or 0)
    return {"date_fixed_uploaded": total, "gathered": gathered, "to_gather": total - gathered}


def _album(db: Database, client: PhotosClient) -> str:
    aid = db.get_kv(ALBUM_KEY)
    if aid and client.album_exists(aid) is not False:
        return str(aid)
    aid = client.create_album(ALBUM_TITLE)
    db.set_kv(ALBUM_KEY, aid)
    db.event("fixed_album_created", f'Created the album "{ALBUM_TITLE}" in Google Photos')
    return aid


def _mark(db: Database, ids: list[int]) -> None:
    with db.write() as c:
        for fid in ids:
            c.execute(
                "UPDATE files SET flags=CASE WHEN COALESCE(flags,'')='' THEN ? ELSE flags||','||? END "
                "WHERE id=? AND (','||COALESCE(flags,'')||',') NOT LIKE ?",
                (DONE_FLAG, DONE_FLAG, fid, f"%,{DONE_FLAG},%"))


def gather_fixed_copies(db: Database, client: PhotosClient, cancel: threading.Event | None = None,
                        progress: Progress | None = None) -> dict[str, Any]:
    """Add every uploaded date-fixed copy to one album. Safe to run again: it continues."""
    progress = progress or Progress()
    rows = db.query(f"SELECT id, media_item_id FROM files WHERE {_WHERE} AND (','||flags||',') NOT LIKE ? "
                    "ORDER BY id", (f"%,{DONE_FLAG},%",))
    result: dict[str, Any] = {"added": 0, "refused": 0, "album_title": ALBUM_TITLE, "message": ""}
    progress.set(phase="gather", message="Gathering date-fixed copies into one album", done=0, total=len(rows))
    if not rows:
        result["message"] = "No date-fixed copies to gather."
        return result
    album = _album(db, client)
    step = config.BATCH_CREATE_MAX_ITEMS

    def add(batch: list[Any]) -> None:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        try:
            client.add_to_album(album, [r["media_item_id"] for r in batch])
        except ApiError as e:
            if e.kind != "client":
                raise
            # One id Google won't accept spoils the whole call: find it by halves.
            if len(batch) == 1:
                result["refused"] += 1
                log.info("Google refused to add file %s to the album: %s", batch[0]["id"], e)
                progress.add(done=1)
                return
            mid = len(batch) // 2
            add(batch[:mid])
            add(batch[mid:])
            return
        _mark(db, [r["id"] for r in batch])
        result["added"] += len(batch)
        progress.add(done=len(batch))

    for i in range(0, len(rows), step):
        add(rows[i:i + step])
    result["message"] = (f'{result["added"]} date-fixed copies are in the album "{ALBUM_TITLE}" in Google Photos.'
                         + (f' {result["refused"]} could not be added.' if result["refused"] else ""))
    db.event("fixed_album_filled", result["message"])
    return result
