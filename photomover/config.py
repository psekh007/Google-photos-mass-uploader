"""Constants, limits, quotas and paths.

Google limits were checked on 2026-12-17 against:
  * Photos Library API discovery document, revision 20261216
    https://photoslibrary.googleapis.com/$discovery/rest?version=v1
    - batchCreate: "Maximum 50 media items per call."
    - batchGet / batchAddMediaItems: "maximum ... in one call is 50"
    - "Each album can contain up to 20,000 media items."
    - Scopes: photoslibrary.appendonly, photoslibrary.readonly.appcreateddata,
      photoslibrary.edit.appcreateddata
  * https://developers.google.com/photos/library/guides/api-limits-quotas
    - 10,000 Library API requests per project per day (uploads + batchCreate count).
    - 75,000 media-byte requests per day (not used by this app).
  * https://developers.google.com/photos/library/guides/upload-media
    - "upload token is valid for one day after being created"
    - photos max 200 MB (server error text cites 209,715,200 bytes = 200 MiB)
    - recommendation: keep images under 50 MB for performance
  * https://developers.google.com/photos/library/guides/resumable-uploads
    - resumable session URL expires after 7 days
  * https://support.google.com/photos/answer/6193313  (consumer upload limits)
    - photos up to 200 MB / 200 MP, videos up to 10 GB, larger than 256x256.
"""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "Photo Mover"
APP_VERSION = "0.1.0"

# --------------------------------------------------------------------------- paths


def home_dir() -> Path:
    """Root folder for everything the app writes. Never on the source drive."""
    override = os.environ.get("PHOTOMOVER_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / "PhotoMover").resolve()


def db_path() -> Path:
    return home_dir() / "ledger.sqlite3"


def logs_dir() -> Path:
    return home_dir() / "logs"


def backups_dir() -> Path:
    return home_dir() / "backups"


def reports_dir() -> Path:
    return home_dir() / "reports"


def work_dir_default() -> Path:
    return home_dir() / "work"


def diagnostics_dir() -> Path:
    return home_dir() / "diagnostics"


def selftest_dir() -> Path:
    return home_dir() / "selftest"


def lock_path() -> Path:
    return home_dir() / "app.lock"


def ensure_dirs() -> None:
    for d in (home_dir(), logs_dir(), backups_dir(), reports_dir(), diagnostics_dir()):
        d.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- Google limits

MAX_PHOTO_BYTES = 200 * 1024 * 1024  # 209,715,200 bytes, matching Google's error text
MAX_PHOTO_PIXELS = 200_000_000  # 200 MP
# 10 GB. We use the decimal (smaller) reading so a borderline video is split
# (fixable, Milestone 4) rather than rejected by Google mid-upload.
MAX_VIDEO_BYTES = 10_000_000_000
MIN_DIMENSION = 256  # "larger than 256 x 256"; applied only when dimensions are known
RECOMMENDED_PHOTO_BYTES = 50 * 1024 * 1024

ALBUM_MAX_ITEMS = 20_000
BATCH_CREATE_MAX_ITEMS = 50
BATCH_GET_MAX_ITEMS = 50
REQUESTS_PER_DAY = 10_000
UPLOAD_TOKEN_VALID_SECONDS = 24 * 3600
# Re-upload a little before the documented day so we never send a stale token.
UPLOAD_TOKEN_SAFE_SECONDS = 20 * 3600
RESUMABLE_SESSION_VALID_SECONDS = 7 * 24 * 3600
FILENAME_MAX_CHARS = 255

SCOPES = [
    "https://www.googleapis.com/auth/photoslibrary.appendonly",
    "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata",
    "https://www.googleapis.com/auth/photoslibrary.edit.appcreateddata",
]
OPTIONAL_SCOPES = ["https://www.googleapis.com/auth/drive.metadata.readonly"]

# --------------------------------------------------------------------------- file types

PHOTO_EXTS = frozenset(
    {".jpg", ".jpeg", ".jpe", ".heic", ".heif", ".png", ".webp", ".gif", ".avif"}
)
# Google's "most RAW formats". Common camera RAW extensions.
RAW_EXTS = frozenset(
    {
        ".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2",
        ".orf", ".rw2", ".raf", ".pef", ".srw", ".3fr", ".erf", ".kdc", ".mrw",
        ".mos", ".rwl", ".iiq", ".x3f",
    }
)
# Listed by Google but frequently fail: uploaded, but flagged "may fail".
MAY_FAIL_PHOTO_EXTS = frozenset({".tif", ".tiff", ".bmp", ".ico"})

VIDEO_EXTS = frozenset(
    {
        ".mpg", ".mpeg", ".mod", ".mmv", ".tod", ".wmv", ".asf", ".avi", ".divx",
        ".mov", ".m4v", ".3gp", ".3g2", ".mp4", ".m2t", ".m2ts", ".mts", ".mkv",
    }
)
# Media that people expect to upload, but Google Photos won't accept.
UNSUPPORTED_MEDIA_EXTS = frozenset(
    {
        ".psd", ".psb", ".svg", ".jxl", ".jp2", ".j2k", ".xcf", ".eps", ".ai",
        ".webm", ".flv", ".f4v", ".ogv", ".vob", ".rm", ".rmvb", ".swf", ".dv", ".lrv",
    }
)
SIDECAR_EXTS = frozenset({".aae", ".xmp"})

LIVE_PHOTO_STILL_EXTS = frozenset({".heic", ".heif", ".jpg", ".jpeg"})
LIVE_PHOTO_VIDEO_EXTS = frozenset({".mov", ".mp4"})

# Hidden/system entries never recorded.
SKIP_NAMES = frozenset(
    {
        ".DS_Store", ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
        ".DocumentRevisions-V100", ".PKInstallSandboxManager", ".apdisk",
        "System Volume Information", "$RECYCLE.BIN", "Thumbs.db", "desktop.ini",
        ".localized",
    }
)

# --------------------------------------------------------------------------- scanning

SCAN_COMMIT_EVERY = 2000
UNREADABLE_WARNING_THRESHOLD = 20
PARTIAL_HASH_BYTES = 1024 * 1024  # head + tail chunk for the cheap duplicate pre-check
HASH_CHUNK = 4 * 1024 * 1024
EXIFTOOL_BATCH = 64
EXIFTOOL_TIMEOUT_S = 120
BACKUP_KEEP = 24
BACKUP_INTERVAL_S = 3600

DEFAULT_SETTINGS: dict[str, object] = {
    "hash_all_files": False,  # False = only hash files that share a size (much faster, same result)
    "use_mtime_fallback": False,  # treat file modified time as the capture date when nothing else
    "min_dimension": MIN_DIMENSION,
    "work_dir": "",  # empty = default ~/PhotoMover/work
}
