"""Thin Google Photos Library API client (httpx, explicit timeouts, pooled connections).

Every request to the Library API is counted against the daily quota *before* it is sent.
Errors are classified into a small set of kinds the uploader knows how to handle.
Never logs tokens, upload tokens or session URLs.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx

from . import config
from .media import open_source

log = logging.getLogger("photomover.api")

# ---------------------------------------------------------------------------- errors

RETRYABLE_KINDS = frozenset({"network", "timeout", "server", "rate"})


class ApiError(Exception):
    """kind: auth | quota | rate | server | network | timeout | client | not_found |
    permission | not_enabled | cancelled | source"""

    def __init__(self, kind: str, message: str, status: int | None = None,
                 retry_after: float | None = None, detail: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        self.detail = detail  # Google's status and reasons (e.g. "RESOURCE_EXHAUSTED RATE_LIMIT_EXCEEDED ...")

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE_KINDS

    def __str__(self) -> str:
        s = f" (HTTP {self.status})" if self.status else ""
        return f"{self.kind}: {self.args[0]}{s}"


class Cancelled(Exception):
    """The upload was paused/stopped by the user while bytes were moving."""


class SourceReadError(Exception):
    """Reading the source file failed (drive unplugged, I/O error)."""


def _error_message(resp: httpx.Response) -> tuple[str, str]:
    """(status-text, message) from a Google JSON error body; tolerant of anything else."""
    try:
        j = resp.json()
    except ValueError:
        return "", (resp.text or "").strip()[:300]
    err = j.get("error") if isinstance(j, dict) else None
    if isinstance(err, dict):
        status = str(err.get("status") or "")
        msg = str(err.get("message") or "")
        reasons = " ".join(str(d.get("reason", "")) for d in err.get("errors", []) if isinstance(d, dict))
        for d in err.get("details", []) or []:
            if isinstance(d, dict) and d.get("reason"):
                reasons += " " + str(d["reason"])
            md = d.get("metadata") if isinstance(d, dict) else None
            if isinstance(md, dict):
                reasons += " " + " ".join(str(v) for v in md.values())
        return f"{status} {reasons}".strip(), msg[:500]
    if isinstance(err, str):  # OAuth style {"error": "invalid_grant", "error_description": ...}
        return err, str(j.get("error_description") or err)[:300]
    return "", str(j)[:300]


def is_storage_message(msg: str | None) -> bool:
    """Google's account storage is full (as opposed to a request quota)."""
    low = (msg or "").lower()
    return "storage" in low and any(k in low for k in ("quota", "full", "exceeded", "limit", "space"))


def classify_response(resp: httpx.Response) -> ApiError:
    code = resp.status_code
    status, msg = _error_message(resp)
    low = f"{status} {msg}".lower()
    ra = resp.headers.get("retry-after")
    retry_after = float(ra) if ra and ra.replace(".", "", 1).isdigit() else None
    if code == 401:
        return ApiError("auth", msg or "Not signed in", code)
    # Google storage full: never a rate limit. Needs the user to free space or buy storage.
    if is_storage_message(low):
        return ApiError("storage", msg or "Google storage is full", code)
    if "insufficient authentication scopes" in low or "access_token_scope_insufficient" in low:
        return ApiError("auth_scope", msg or "Missing permission", code)
    if code == 429 or "resource_exhausted" in low or "ratelimitexceeded" in low or (
            "quota" in low and code in (403, 429)):
        daily = any(k in low for k in ("per day", "perday", "daily", "per-day"))
        return ApiError("quota" if daily else "rate", msg or "Too many requests", code, retry_after, status)
    if code == 403:
        if any(k in low for k in ("accessnotconfigured", "service_disabled", "has not been used",
                                  "is disabled", "api has not been")):
            return ApiError("not_enabled", f"{msg} ({status})" if status else msg, code)
        return ApiError("permission", msg or "Permission denied", code)
    if code == 404:
        return ApiError("not_found", msg or "Not found", code)
    if code == 408:
        return ApiError("timeout", msg or "Request timeout", code)
    if code >= 500:
        return ApiError("server", msg or f"Google server error {code}", code, retry_after)
    return ApiError("client", msg or f"HTTP {code}", code)


# ---------------------------------------------------------------------------- throttle


class Throttle:
    """Shared token bucket for upload bandwidth. rate=0 means unlimited."""

    def __init__(self, rate_bytes_per_s: float = 0) -> None:
        self._lock = threading.Lock()
        self.rate = float(rate_bytes_per_s)
        self._allowance = 0.0
        self._last = time.monotonic()

    def set_rate(self, rate_bytes_per_s: float) -> None:
        with self._lock:
            self.rate = float(rate_bytes_per_s)

    def consume(self, n: int, stop: threading.Event | None = None) -> None:
        while True:
            with self._lock:
                if self.rate <= 0:
                    return
                now = time.monotonic()
                self._allowance = min(self.rate, self._allowance + (now - self._last) * self.rate)
                self._last = now
                if self._allowance >= n or self._allowance >= self.rate:
                    self._allowance -= n
                    return
                wait = (n - self._allowance) / self.rate
            if stop is not None and stop.wait(min(wait, 0.5)):
                return
            if stop is None:
                time.sleep(min(wait, 0.5))


# ---------------------------------------------------------------------------- results


@dataclass
class CreateResult:
    upload_token: str
    ok: bool
    media_item_id: str | None
    code: int | None
    message: str


@dataclass
class GetResult:
    media_item_id: str
    found: bool
    processed: bool  # photos: True; videos: video.status == READY
    state: str  # READY / PROCESSING / FAILED / UNSPECIFIED / NOT_FOUND / ERROR
    message: str = ""


MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jpe": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif",
    ".avif": "image/avif", ".tif": "image/tiff", ".tiff": "image/tiff", ".bmp": "image/bmp",
    ".ico": "image/x-icon", ".mov": "video/quicktime", ".mp4": "video/mp4", ".m4v": "video/x-m4v",
    ".avi": "video/x-msvideo", ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".wmv": "video/x-ms-wmv",
    ".asf": "video/x-ms-asf", ".3gp": "video/3gpp", ".3g2": "video/3gpp2", ".mkv": "video/x-matroska",
    ".mts": "video/mp2t", ".m2ts": "video/mp2t", ".m2t": "video/mp2t", ".mod": "video/mpeg",
    ".tod": "video/mpeg", ".mmv": "video/mpeg", ".divx": "video/x-msvideo", ".dng": "image/x-adobe-dng",
}


RAW_MIME = {
    ".cr2": "image/x-canon-cr2", ".cr3": "image/x-canon-cr3", ".crw": "image/x-canon-crw",
    ".nef": "image/x-nikon-nef", ".nrw": "image/x-nikon-nrw", ".arw": "image/x-sony-arw",
    ".srf": "image/x-sony-srf", ".sr2": "image/x-sony-sr2", ".orf": "image/x-olympus-orf",
    ".rw2": "image/x-panasonic-rw2", ".raf": "image/x-fuji-raf", ".pef": "image/x-pentax-pef",
    ".srw": "image/x-samsung-srw", ".rwl": "image/x-leica-rwl", ".3fr": "image/x-hasselblad-3fr",
    ".erf": "image/x-epson-erf", ".kdc": "image/x-kodak-kdc", ".dcr": "image/x-kodak-dcr",
    ".mrw": "image/x-minolta-mrw", ".mos": "image/x-leaf-mos", ".x3f": "image/x-sigma-x3f",
}


def mime_for(name: str) -> str | None:
    """The real MIME type, or None when there isn't a standard one (then the header is left out
    and Google detects the type from the bytes, as other uploaders such as rclone do)."""
    ext = os.path.splitext(name)[1].lower()
    return MIME.get(ext) or RAW_MIME.get(ext)


def header_filename(name: str) -> str:
    """HTTP headers are ASCII: percent-encode the name (Google decodes it)."""
    import urllib.parse
    return urllib.parse.quote(safe_filename(name), safe="")


def safe_filename(name: str) -> str:
    name = name.replace("/", "_").replace("\x00", "")
    if len(name) <= config.FILENAME_MAX_CHARS:
        return name
    stem, ext = os.path.splitext(name)
    return stem[: config.FILENAME_MAX_CHARS - len(ext)] + ext


# ---------------------------------------------------------------------------- body streaming


@dataclass
class Transfer:
    """Shared progress for one upload; read by the UI ("Now uploading")."""
    sent: int = 0
    last_progress: float = 0.0
    on_bytes: Callable[[int], None] | None = None

    def add(self, n: int) -> None:
        self.sent += n
        self.last_progress = time.monotonic()
        if self.on_bytes is not None:
            self.on_bytes(n)


def file_body(path: str, offset: int, length: int, transfer: Transfer | None = None,
              throttle: Throttle | None = None, stop: threading.Event | None = None,
              block: int = config.READ_BLOCK) -> Iterator[bytes]:
    """Yield file bytes [offset, offset+length) read-only. Raises Cancelled when stop is set
    (which aborts the HTTP request) and SourceReadError on I/O errors."""
    try:
        fh = open_source(path)
    except OSError as e:
        raise SourceReadError(f"cannot open source file: {e.strerror or e}") from e
    try:
        try:
            fh.seek(offset)
        except OSError as e:
            raise SourceReadError(f"seek error: {e.strerror or e}") from e
        left = length
        while left > 0:
            if stop is not None and stop.is_set():
                raise Cancelled()
            n = min(block, left)
            if throttle is not None:
                throttle.consume(n, stop)
            try:
                chunk = fh.read(n)
            except OSError as e:
                raise SourceReadError(f"read error: {e.strerror or e}") from e
            if not chunk:
                raise SourceReadError("file got shorter while uploading")
            left -= len(chunk)
            if transfer is not None:
                transfer.add(len(chunk))
            yield chunk
    finally:
        fh.close()


# ---------------------------------------------------------------------------- client

def _shutdown_sockets(client: httpx.Client) -> None:
    """Wake every request still waiting on Google through this client. Closing a client does
    not interrupt a read blocked in another thread (a Quit then waited for each in-flight upload
    to time out); shutting the socket down does, and the request fails at once."""
    try:
        conns = list(client._transport._pool.connections)  # type: ignore[attr-defined]
    except Exception:
        return
    for c in conns:
        try:
            stream = getattr(getattr(c, "_connection", None), "_network_stream", None)
            sock = getattr(stream, "_sock", None)
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            log.debug("socket shutdown failed", exc_info=True)


TokenProvider = Callable[[bool], str]  # force_refresh -> access token


class PhotosClient:
    def __init__(self, token_provider: TokenProvider, quota: Any = None,
                 endpoints: dict[str, str] | None = None, timeout_read: float = 180.0) -> None:
        self.ep = endpoints or config.api_endpoints()
        self.get_token = token_provider
        # Set by the uploader: one request per album with items waiting to be added, so uploads
        # always leave enough of today's quota to add what was already uploaded.
        self.extra_reserve = 0
        self.quota = quota
        self._timeout_read = timeout_read
        self._lock = threading.Lock()
        self._client = self._new_client()
        self.requests_sent = 0

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=httpx.Timeout(connect=30.0, read=self._timeout_read, write=120.0, pool=120.0),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=30),
            headers={"User-Agent": f"PhotoMover/{config.APP_VERSION}"},
            follow_redirects=False,
        )

    def reset_connections(self) -> None:
        """Tear down every pooled connection (stall watchdog / network change)."""
        with self._lock:
            old, self._client = self._client, self._new_client()
        _shutdown_sockets(old)
        try:
            old.close()
        except Exception:
            log.debug("closing old http client failed", exc_info=True)

    def close(self) -> None:
        self._client.close()

    # -- core request with auth refresh + classification
    def _request(self, method: str, url: str, *, counted: bool = True, auth: bool = True,
                 body_factory: Callable[[], Any] | None = None, timeout: Any = None, reserve: int = 0,
                 **kw: Any) -> httpx.Response:
        base_headers = dict(kw.pop("headers", {}) or {})
        resp: httpx.Response | None = None
        for attempt in (0, 1):
            if counted and self.quota is not None:
                self.quota.use(1, reserve)
            self.requests_sent += int(counted)
            headers = dict(base_headers)
            if auth:
                headers["Authorization"] = "Bearer " + self.get_token(attempt == 1)
            send_kw = dict(kw)
            if body_factory is not None:
                send_kw["content"] = body_factory()
            if timeout is not None:
                send_kw["timeout"] = timeout
            try:
                with self._lock:
                    client = self._client
                resp = client.request(method, url, headers=headers, **send_kw)
            except (Cancelled, SourceReadError):
                raise
            except httpx.TimeoutException as e:
                raise ApiError("timeout", f"{type(e).__name__}: network timed out") from e
            except httpx.TransportError as e:
                cause = e.__context__ or e.__cause__
                if isinstance(cause, (Cancelled, SourceReadError)):
                    raise cause from None
                raise ApiError("network", f"{type(e).__name__}: {e}"[:300]) from e
            except RuntimeError as e:
                # httpx wraps generator errors in some versions; unwrap ours.
                cause = e.__context__ or e.__cause__
                if isinstance(cause, (Cancelled, SourceReadError)):
                    raise cause from None
                if "client has been closed" in str(e):
                    # reset_connections() (stall watchdog / Stop) closed the pool under us.
                    raise ApiError("network", "connection was reset") from e
                raise
            if resp.status_code == 401 and auth and attempt == 0:
                log.info("Access token rejected; refreshing once")
                continue
            return resp
        assert resp is not None
        return resp

    def _json(self, method: str, url: str, **kw: Any) -> dict[str, Any]:
        resp = self._request(method, url, **kw)
        if resp.status_code >= 400:
            raise classify_response(resp)
        try:
            data = resp.json() if resp.content else {}
        except ValueError as e:
            raise ApiError("server", "Google sent an unreadable reply", resp.status_code) from e
        return data if isinstance(data, dict) else {}

    # -- uploads: simple (one request)
    def upload_raw(self, path: str, size: int, upload_name: str, transfer: Transfer | None = None,
                   throttle: Throttle | None = None, stop: threading.Event | None = None) -> str:
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
            "X-Goog-Upload-Protocol": "raw",
            "X-Goog-Upload-File-Name": header_filename(upload_name),
        }
        if mime_for(upload_name):
            headers["X-Goog-Upload-Content-Type"] = str(mime_for(upload_name))

        def body() -> Any:
            if transfer is not None:
                transfer.sent = 0
            return file_body(path, 0, size, transfer, throttle, stop)

        resp = self._request("POST", self.ep["photos"] + "/uploads", headers=headers, body_factory=body,
                             reserve=config.QUOTA_RESERVE + self.extra_reserve)
        if resp.status_code >= 400:
            raise classify_response(resp)
        token = resp.text.strip()
        if not token:
            raise ApiError("server", "Google returned an empty upload token", resp.status_code)
        return token

    # -- uploads: resumable
    def resumable_start(self, size: int, upload_name: str) -> tuple[str, int]:
        headers = {
            "Content-Length": "0",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-File-Name": header_filename(upload_name),
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Raw-Size": str(size),
        }
        if mime_for(upload_name):
            headers["X-Goog-Upload-Content-Type"] = str(mime_for(upload_name))
        resp = self._request("POST", self.ep["photos"] + "/uploads", headers=headers,
                             reserve=config.QUOTA_RESERVE + self.extra_reserve)
        if resp.status_code >= 400:
            raise classify_response(resp)
        url = resp.headers.get("x-goog-upload-url")
        if not url:
            raise ApiError("server", "Google did not return a resumable upload URL", resp.status_code)
        gran = resp.headers.get("x-goog-upload-chunk-granularity") or "262144"
        try:
            g = max(1, int(gran))
        except ValueError:
            g = 262144
        return url, g

    def resumable_query(self, session_url: str) -> tuple[str, int, str | None]:
        """-> (status 'active'|'final'|'cancelled', bytes received, upload token if final)."""
        headers = {"Content-Length": "0", "X-Goog-Upload-Command": "query"}
        resp = self._request("POST", session_url, headers=headers)
        if resp.status_code >= 400:
            raise classify_response(resp)
        status = (resp.headers.get("x-goog-upload-status") or "").lower()
        try:
            received = int(resp.headers.get("x-goog-upload-size-received") or 0)
        except ValueError:
            received = 0
        token = resp.text.strip() if status == "final" and resp.text.strip() else None
        return status or "active", received, token

    def resumable_chunk(self, session_url: str, path: str, offset: int, length: int, finalize: bool,
                        transfer: Transfer | None = None, throttle: Throttle | None = None,
                        stop: threading.Event | None = None) -> str | None:
        """Send one chunk. Returns the upload token after the final chunk, else None."""
        headers = {
            "Content-Length": str(length),
            "X-Goog-Upload-Command": "upload, finalize" if finalize else "upload",
            "X-Goog-Upload-Offset": str(offset),
        }

        def body() -> Any:
            if transfer is not None:
                transfer.sent = offset
            return file_body(path, offset, length, transfer, throttle, stop)

        # Google may take a while to answer the final chunk of a multi-GB video.
        to = httpx.Timeout(connect=30.0, read=600.0 if finalize else self._timeout_read, write=120.0,
                           pool=120.0)
        resp = self._request("POST", session_url, headers=headers, body_factory=body, timeout=to,
                             reserve=config.QUOTA_RESERVE // 2 + self.extra_reserve)
        if resp.status_code >= 400:
            raise classify_response(resp)
        if finalize:
            token = resp.text.strip()
            if not token:
                raise ApiError("server", "Google returned an empty upload token", resp.status_code)
            return token
        return None

    # -- media items
    def batch_create(self, items: list[tuple[str, str]], album_id: str | None = None) -> list[CreateResult]:
        """items: [(upload_token, file_name)] (max 50)."""
        if not items:
            return []
        if len(items) > config.BATCH_CREATE_MAX_ITEMS:
            raise ValueError("batchCreate takes at most 50 items")
        body: dict[str, Any] = {"newMediaItems": [
            {"simpleMediaItem": {"uploadToken": tok, "fileName": safe_filename(name)}} for tok, name in items
        ]}
        if album_id:
            body["albumId"] = album_id
        data = self._json("POST", self.ep["photos"] + "/mediaItems:batchCreate", json=body,
                          timeout=httpx.Timeout(connect=30.0, read=300.0, write=60.0, pool=120.0))
        by_token: dict[str, CreateResult] = {}
        for r in data.get("newMediaItemResults", []) or []:
            tok = str(r.get("uploadToken") or "")
            st = r.get("status") or {}
            code = st.get("code")
            mi = r.get("mediaItem") or {}
            ok = bool(mi.get("id")) and (code in (None, 0))
            by_token[tok] = CreateResult(tok, ok, mi.get("id"), code, str(st.get("message") or ""))
        out = []
        for tok, _name in items:
            out.append(by_token.get(tok) or CreateResult(tok, False, None, None,
                                                        "Google did not report a result for this item"))
        return out

    def batch_get(self, ids: list[str]) -> list[GetResult]:
        if not ids:
            return []
        if len(ids) > config.BATCH_GET_MAX_ITEMS:
            raise ValueError("batchGet takes at most 50 ids")
        # Google refuses the whole request if an id is repeated (two files with identical bytes
        # get the same media item): ask once, answer for every copy.
        uniq = list(dict.fromkeys(ids))
        data = self._json("GET", self.ep["photos"] + "/mediaItems:batchGet",
                          params=[("mediaItemIds", i) for i in uniq])
        results = data.get("mediaItemResults", []) or []
        by_id = {mid: (results[i] if i < len(results) else {}) for i, mid in enumerate(uniq)}
        out: list[GetResult] = []
        for mid in ids:
            r = by_id.get(mid) or {}
            mi = r.get("mediaItem") if isinstance(r, dict) else None
            if mi and mi.get("id"):
                meta = mi.get("mediaMetadata") or {}
                video = meta.get("video")
                if video is not None:
                    raw = video.get("status")
                    state = str(raw or "").upper()
                    if state == "PROCESSING":
                        log.info("batchGet: video %s still processing (fields: %s)", mid[:12], ",".join(sorted(video)))
                    if state in ("PROCESSING", "FAILED", "READY"):
                        out.append(GetResult(mid, True, state == "READY", state))
                    else:
                        # Google returned the item but no processing status (or an unknown one).
                        # The video is in the library; only an explicit PROCESSING/FAILED holds it back.
                        log.info("batchGet: video %s has status %r (fields: %s); counting it as present",
                                 mid[:12], raw, ",".join(sorted(video)))
                        out.append(GetResult(mid, True, True, "READY"))
                else:
                    out.append(GetResult(mid, True, True, "READY"))
            else:
                st = (r.get("status") or {}) if isinstance(r, dict) else {}
                code = st.get("code")
                msg = str(st.get("message") or "")
                # 5 = NOT_FOUND. 3 = INVALID_ARGUMENT "Invalid media item ID": Google gives this
                # for ids this app can't see, e.g. when Google matched our upload to a copy that
                # was already in the library (identical bytes) and returned that item's id.
                if code == 5 or "not found" in msg.lower():
                    out.append(GetResult(mid, False, False, "NOT_FOUND", msg))
                elif code in (3, 7):
                    out.append(GetResult(mid, False, False, "NOT_VISIBLE", msg))
                else:
                    out.append(GetResult(mid, False, False, "ERROR", msg or "no result"))
        return out

    # -- albums
    def create_album(self, title: str) -> str:
        data = self._json("POST", self.ep["photos"] + "/albums", json={"album": {"title": title[:500]}})
        aid = data.get("id")
        if not aid:
            raise ApiError("server", "Google did not return an album id")
        return str(aid)

    def add_to_album(self, album_id: str, media_item_ids: list[str]) -> None:
        """Add items this app created to an album this app created (max 50 per call).
        Google refuses the whole call if any id isn't one of the app's own items."""
        if not media_item_ids:
            return
        if len(media_item_ids) > config.BATCH_CREATE_MAX_ITEMS:
            raise ValueError("batchAddMediaItems takes at most 50 items")
        self._json("POST", self.ep["photos"] + "/albums/" + album_id + ":batchAddMediaItems",
                   json={"mediaItemIds": list(dict.fromkeys(media_item_ids))})

    def album_exists(self, album_id: str) -> bool | None:
        """True/False if Google answers clearly, None if we can't tell (network etc.)."""
        try:
            self._json("GET", self.ep["photos"] + "/albums/" + album_id)
            return True
        except ApiError as e:
            if e.kind in ("not_found", "client", "permission"):
                return False
            return None

    def album_items_page(self, album_id: str, page_token: str | None = None
                         ) -> tuple[list[tuple[str, str]], str | None]:
        """One page (up to 100) of the items this app added to one album: [(id, filename)], next token.
        Only used to check, after a lost reply, whether Google already created some items
        (so they aren't uploaded twice). Never used to decide what to upload."""
        body: dict[str, Any] = {"albumId": album_id, "pageSize": 100}
        if page_token:
            body["pageToken"] = page_token
        data = self._json("POST", self.ep["photos"] + "/mediaItems:search", json=body)
        items = [(str(m.get("id")), str(m.get("filename") or "")) for m in data.get("mediaItems") or []
                 if isinstance(m, dict) and m.get("id")]
        return items, (str(data["nextPageToken"]) if data.get("nextPageToken") else None)

    def probe(self) -> dict[str, Any]:
        """Cheap permission check (1 request): lists at most one app-created album.
        Never used to decide what is uploaded."""
        return self._json("GET", self.ep["photos"] + "/albums", params={"pageSize": 1})

    # -- non-Photos helpers (not counted against the Photos quota)
    def userinfo(self) -> dict[str, Any]:
        return self._json("GET", self.ep["userinfo"], counted=False)

    def storage_quota(self) -> dict[str, Any]:
        data = self._json("GET", self.ep["drive_about"], counted=False, params={"fields": "storageQuota,user"})
        return data.get("storageQuota") or {}

    def probe_internet(self) -> bool:
        try:
            r = self._client.get(self.ep["probe"], timeout=10.0)
            return r.status_code < 500
        except httpx.HTTPError:
            return False
