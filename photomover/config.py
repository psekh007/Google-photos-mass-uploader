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
    for d in (home_dir(), logs_dir(), backups_dir(), reports_dir(), diagnostics_dir(), journal_dir()):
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

SCOPE_APPEND = "https://www.googleapis.com/auth/photoslibrary.appendonly"
SCOPE_READ_APP = "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata"
SCOPE_EDIT_APP = "https://www.googleapis.com/auth/photoslibrary.edit.appcreateddata"
SCOPE_DRIVE_META = "https://www.googleapis.com/auth/drive.metadata.readonly"
SCOPES = [SCOPE_APPEND, SCOPE_READ_APP, SCOPE_EDIT_APP]
OPTIONAL_SCOPES = [SCOPE_DRIVE_META]  # storage quota only
# Needed to show which Google account will receive the uploads (spec safety rule 6).
IDENTITY_SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
REQUIRED_SCOPES = frozenset({SCOPE_APPEND, SCOPE_READ_APP})

# Google's daily quotas reset at midnight Pacific time.
QUOTA_TIMEZONE = "America/Los_Angeles"
# Stop a little below the limit so verification/album calls still have room.
QUOTA_RESERVE = 100

# --------------------------------------------------------------------------- endpoints


def api_endpoints() -> dict[str, str]:
    """Google endpoints. PHOTOMOVER_FAKE_GOOGLE=<url> points everything at the built-in fake
    server (self-test / tests only); the real account is never touched then."""
    fake = os.environ.get("PHOTOMOVER_FAKE_GOOGLE", "").rstrip("/")
    if fake:
        return fake_endpoints(fake)
    return {
        "photos": "https://photoslibrary.googleapis.com/v1",
        "token": "https://oauth2.googleapis.com/token",
        "auth": "https://accounts.google.com/o/oauth2/auth",
        "userinfo": "https://openidconnect.googleapis.com/v1/userinfo",
        "drive_about": "https://www.googleapis.com/drive/v3/about",
        "revoke": "https://oauth2.googleapis.com/revoke",
        "probe": "https://www.google.com/generate_204",
    }


def fake_endpoints(fake: str) -> dict[str, str]:
    fake = fake.rstrip("/")
    return {
        "photos": fake + "/v1",
        "token": fake + "/token",
        "auth": fake + "/auth",
        "userinfo": fake + "/userinfo",
        "drive_about": fake + "/drive/v3/about",
        "revoke": fake + "/revoke",
        "probe": fake + "/generate_204",
    }


def client_secret_path() -> Path:
    return home_dir() / "client_secret.json"


def journal_dir() -> Path:
    return home_dir() / "journal"


KEYCHAIN_SERVICE = "Photo Mover (Google)"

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
# Photo library packages: inside, only these folders hold the originals; the rest are previews,
# thumbnails and edited renders that would upload every photo two or three times.
LIBRARY_SUFFIXES = (".photoslibrary", ".photolibrary", ".migratedphotolibrary", ".aplibrary")
LIBRARY_ORIGINALS = frozenset({"originals", "Masters"})
# Lightroom preview caches: never originals.
SKIP_DIR_SUFFIXES = (".lrdata",)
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

# --------------------------------------------------------------------------- uploads

RESUMABLE_THRESHOLD = 50 * 1024 * 1024  # spec: resumable protocol for files over ~50 MB
READ_BLOCK = 256 * 1024
CONCURRENCY_START = 3
CONCURRENCY_MAX = 6
STALL_SECONDS = 600  # spec: no bytes for 10 minutes -> reconnect
SPLIT_TARGET_BYTES = 9_500_000_000  # spec: <= 9.5 GB segments
ALBUM_SAFE_ITEMS = 19_500  # stay under Google's 20,000 with room for split-video pieces

DEFAULT_SETTINGS: dict[str, object] = {
    "hash_all_files": False,  # False = only hash files that share a size (much faster, same result)
    "use_mtime_fallback": False,  # treat file modified time as the capture date when nothing else
    "min_dimension": MIN_DIMENSION,
    "work_dir": "",  # empty = default ~/PhotoMover/work
    # Start uploading files the scan has finished with while it keeps going (off = scan first).
    "upload_during_scan": False,
    # After Photo Mover was interrupted mid-upload (power cut, restart, crash), continue by itself
    # the next time it starts (after a short countdown that can be cancelled).
    "auto_resume": True,
    # Photo Mover.app only: start in the background at login when an upload was interrupted.
    "start_at_login": True,
    # albums & order
    "album_mode": "folders",  # folders | flat
    "upload_order": "small_first",  # small_first (photos small->large, then videos) | by_folder
    # speed
    "concurrency_auto": True,
    "concurrency": CONCURRENCY_START,  # start value (auto) or fixed value
    "bandwidth_limit_mbps": 0,  # MB/s cap during the day; 0 = no cap
    "night_full_speed": True,
    "night_start": "22:00",
    "night_end": "07:00",
    "chunk_mb": 256,  # resumable chunk size; each chunk is one API request
    "max_attempts": 8,
    "daily_request_limit": REQUESTS_PER_DAY,
    # fixes
    # as_is (default): files go up byte-identical, so Google recognizes ones already in the library.
    # fix: write a date found in the file/folder name into a copy (a new file to Google).
    "date_fix": "as_is",
    # iPhone Live Photos (photo + short .MOV): upload each pair as ONE Google motion photo (built in
    # the work folder; the originals are never touched). Off = photo and video go up separately.
    "motion_photos": True,
    "write_year_only_dates": True,
    "big_video_action": "split",  # split | reencode | skip
    "prepare_ahead_pieces": 2,  # video pieces split ahead of their turn (0 = only at their turn)
    "reencode_quality": 60,
    "work_dir_max_gb": 40,
    "min_free_gb": 15,
    # notifications
    "notify_mac": True,
    "ntfy_topic": "",
    "ntfy_server": "https://ntfy.sh",
    # mac
    "pmset_disksleep": False,
    "expected_domain": "",
}

SETTING_CHOICES: dict[str, tuple[str, ...]] = {
    "album_mode": ("folders", "flat"),
    "upload_order": ("small_first", "by_folder"),
    "date_fix": ("fix", "as_is"),
    "big_video_action": ("split", "reencode", "skip"),
}
SETTING_RANGES: dict[str, tuple[int, int]] = {
    "min_dimension": (0, 10000),
    "concurrency": (1, 12),
    "prepare_ahead_pieces": (0, 10),
    "bandwidth_limit_mbps": (0, 10000),
    "chunk_mb": (8, 4096),
    "max_attempts": (1, 50),
    "daily_request_limit": (100, 10_000_000),
    "reencode_quality": (1, 100),
    "work_dir_max_gb": (2, 100000),
    "min_free_gb": (1, 100000),
}
SETTING_PATTERNS: dict[str, str] = {
    "night_start": r"([01]\d|2[0-3]):[0-5]\d",
    "night_end": r"([01]\d|2[0-3]):[0-5]\d",
    "ntfy_topic": r"[A-Za-z0-9_\-]{0,64}",
    "ntfy_server": r"https://[A-Za-z0-9.\-]+(:\d+)?/?",
    "expected_domain": r"[A-Za-z0-9.\-]{0,253}",
}
# Settings that change pre-flight decisions (reclassify from the ledger when they change).
PREFLIGHT_SETTINGS = frozenset({"min_dimension", "use_mtime_fallback"})
