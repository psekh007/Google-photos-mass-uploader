"""Logging: rotating file log + console, token redaction, crash hooks.

Logs contain paths, sizes, statuses and error messages only. A redaction filter
scrubs anything that looks like an OAuth token as a last line of defence.
"""

from __future__ import annotations

import logging
import logging.handlers
import re
import sys
import threading
from pathlib import Path

from . import config

_TOKEN_PATTERNS = [
    re.compile(r"ya29\.[0-9A-Za-z_\-\.]+"),  # Google access tokens
    re.compile(r"1//[0-9A-Za-z_\-]{20,}"),  # Google refresh tokens
    re.compile(r"(?i)(bearer\s+)[0-9A-Za-z_\-\.=]+"),
    re.compile(r"(?i)((?:access|refresh)_token[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"(?i)(client_secret[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"(?i)((?<![A-Za-z_])(?:id_token|code_verifier|code|upload_id|state)[\"']?\s*[:=]\s*[\"']?)[^\s\"',}&]+"),
    re.compile(r"eyJ[0-9A-Za-z_\-]+\.[0-9A-Za-z_\-]+\.[0-9A-Za-z_\-]*"),  # JWTs (id tokens)
]

_configured = False
LOG_FILE_NAME = "photomover.log"


def redact(text: str) -> str:
    for pat in _TOKEN_PATTERNS:
        if pat.groups:
            text = pat.sub(lambda m: m.group(1) + "[REDACTED]", text)
        else:
            text = pat.sub("[REDACTED]", text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # bad format args: keep the raw template
            msg = str(record.msg)
        red = redact(msg)
        if red != msg or record.args:
            record.msg = red
            record.args = None
        return True


def log_file() -> Path:
    return config.logs_dir() / LOG_FILE_NAME


def setup(verbose: bool = False, console: bool = True) -> None:
    global _configured
    if _configured:
        return
    config.ensure_dirs()
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s")

    fh = logging.handlers.RotatingFileHandler(
        log_file(), maxBytes=10 * 1024 * 1024, backupCount=10, encoding="utf-8"
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    fh.addFilter(RedactingFilter())
    root.addHandler(fh)

    if console:
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(logging.DEBUG if verbose else logging.WARNING)
        ch.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        ch.addFilter(RedactingFilter())
        root.addHandler(ch)

    # These libraries log request URLs/bodies (OAuth codes, token responses, upload session URLs)
    # at DEBUG/INFO. They never reach the log; our own code logs what matters.
    for noisy in ("PIL", "uvicorn.access", "asyncio", "multipart", "requests_oauthlib", "oauthlib",
                  "urllib3", "httpx", "httpcore", "google_auth_oauthlib", "google.auth", "keyring"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    def _excepthook(exc_type, exc, tb):  # type: ignore[no-untyped-def]
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logging.getLogger("photomover.crash").critical("Uncaught exception", exc_info=(exc_type, exc, tb))

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        logging.getLogger("photomover.crash").critical(
            "Uncaught exception in thread %s",
            args.thread.name if args.thread else "?",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),  # type: ignore[arg-type]
        )

    sys.excepthook = _excepthook
    threading.excepthook = _thread_hook
    _configured = True
    logging.getLogger("photomover").info(
        "=== %s %s starting; python %s; platform %s ===",
        config.APP_NAME, config.APP_VERSION, sys.version.split()[0], sys.platform,
    )


def tail(lines: int = 200) -> list[str]:
    """Last N lines of the current log file (for the diagnostics screen)."""
    p = log_file()
    if not p.exists():
        return []
    try:
        with p.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            data = f.read().decode("utf-8", "replace")
        return data.splitlines()[-lines:]
    except OSError:
        return []
