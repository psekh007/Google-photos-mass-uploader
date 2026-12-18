"""A fake Google (OAuth + Photos Library API + Drive about) for tests and the self-test.

Runs in-process on 127.0.0.1 with stdlib http.server, so faults can be injected at the
socket level: 429s, 5xx, hangs (timeouts), connections dropped mid-upload, daily quota
exhaustion, per-item batchCreate rejections and "created but the reply was lost".

Faults are scheduled per endpoint with `fake.inject(endpoint, *faults)`; each request to that
endpoint consumes one fault from the queue (None = behave normally). Endpoints:
"upload" (raw uploads + resumable start), "chunk" (resumable upload commands), "query",
"batchCreate", "batchGet", "albums", "token".
Fault values: "429", "429day", "500", "503", "401", "hang", "drop" (close the socket before
replying), "drop_mid" (close after reading half the body), "lost_reply" (do the work, then drop),
"429bare" (a 429 with no Retry-After header), "403scope" (a permission was not granted).

Account-wide conditions (attributes): `outage_until` (every Photos call fails with `outage_code`
until that time.time()), `storage_full` ("upload": uploads refused with a 403; "item": batchCreate
items fail with a storage status), `dedupe` (same bytes uploaded again return the existing item,
as Google does), `preexisting` (sha256 of files already in the library from another app: Google
returns their id but this app may not read them) and `delete_album(id, code)`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import socket
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

log = logging.getLogger("photomover.fakeapi")


@dataclass
class Upload:
    size: int
    sha256: str
    name: str
    used: bool = False
    data: bytes | None = None  # kept for small uploads so tests can inspect them


@dataclass
class Session:
    size: int
    name: str
    received: int = 0
    hasher: Any = field(default_factory=hashlib.sha256)
    token: str | None = None


@dataclass
class Item:
    id: str
    filename: str
    sha256: str
    size: int
    album_id: str | None
    created: float
    data: bytes | None = None
    other_albums: set[str] = field(default_factory=set)  # added later with batchAddMediaItems


class FakeGoogle:
    def __init__(self, email: str = "tester@example.org", granularity: int = 1024,
                 quota_limit: int | None = None, video_state: str = "READY",
                 storage_limit: int | None = 100 * 10**12, storage_usage: int = 10**12,
                 hang_seconds: float = 5.0, scopes: list[str] | None = None) -> None:
        self.email = email
        self.granularity = granularity
        self.quota_limit = quota_limit
        self.video_state = video_state
        self.storage_limit = storage_limit
        self.storage_usage = storage_usage
        self.hang_seconds = hang_seconds
        self.granted_scopes = scopes
        self.lock = threading.RLock()
        self.faults: dict[str, deque[str | None]] = defaultdict(deque)
        self.uploads: dict[str, Upload] = {}
        self.sessions: dict[str, Session] = {}
        self.items: dict[str, Item] = {}
        self.albums: dict[str, dict[str, Any]] = {}
        self.access_tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.codes: set[str] = set()
        self.requests: dict[str, int] = defaultdict(int)
        self.photos_requests = 0
        self.reject_names: set[str] = set()  # batchCreate per-item failure for these file names
        self.drive_disabled = False
        self.photos_disabled = False
        self.outage_until = 0.0
        self.outage_code = 503
        self.storage_full: str | None = None
        self.dedupe = False
        self.preexisting: set[str] = set()
        self.hidden_items: dict[str, Item] = {}  # in the library but not created by this app
        self.deleted_albums: dict[str, int] = {}
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    # -- control
    @property
    def url(self) -> str:
        assert self.httpd is not None
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def start(self) -> FakeGoogle:
        fake = self

        class Handler(_Handler):
            pass

        Handler.fake = fake
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="fake-google", daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()

    def __enter__(self) -> FakeGoogle:
        return self.start()

    def __exit__(self, *a: Any) -> None:
        self.stop()

    def inject(self, endpoint: str, *faults: str | None) -> None:
        with self.lock:
            self.faults[endpoint].extend(faults)

    def next_fault(self, endpoint: str) -> str | None:
        with self.lock:
            q = self.faults.get(endpoint)
            return q.popleft() if q else None

    def issue_refresh_token(self) -> str:
        t = "1//fake-refresh-" + secrets.token_urlsafe(8)
        with self.lock:
            self.refresh_tokens.add(t)
        return t

    def revoke_all(self) -> None:
        with self.lock:
            self.access_tokens.clear()
            self.refresh_tokens.clear()

    def expire_access_tokens(self) -> None:
        with self.lock:
            self.access_tokens.clear()

    def delete_album(self, album_id: str, code: int = 400) -> None:
        """Simulate the user deleting an album in Google Photos; later calls get `code`."""
        with self.lock:
            self.albums.pop(album_id, None)
            self.deleted_albums[album_id] = code

    def items_by_name(self) -> dict[str, list[Item]]:
        out: dict[str, list[Item]] = defaultdict(list)
        with self.lock:
            for it in self.items.values():
                out[it.filename].append(it)
        return out


def _jwt(payload: dict[str, Any]) -> str:
    def b64(d: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{b64({'alg': 'none'})}.{b64(payload)}.sig"


class _Handler(BaseHTTPRequestHandler):
    fake: FakeGoogle
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        log.debug("fake: " + fmt, *args)

    # -- helpers
    def _send(self, code: int, body: bytes | str | dict[str, Any] = b"", headers: dict[str, str] | None = None,
              ctype: str | None = None) -> None:
        if isinstance(body, dict):
            data = json.dumps(body).encode()
            ctype = ctype or "application/json"
        elif isinstance(body, str):
            data = body.encode()
            ctype = ctype or "text/plain"
        else:
            data = body
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, code: int, status: str, message: str, headers: dict[str, str] | None = None) -> None:
        self._send(code, {"error": {"code": code, "status": status, "message": message}}, headers)

    def _drop(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _read_body(self, limit_fraction: float | None = None) -> bytes | None:
        n = int(self.headers.get("Content-Length") or 0)
        if limit_fraction is not None:
            self.rfile.read(int(n * limit_fraction))
            self._drop()
            return None
        chunks = []
        left = n
        while left > 0:
            c = self.rfile.read(min(65536, left))
            if not c:
                return None
            chunks.append(c)
            left -= len(c)
        return b"".join(chunks)

    def _apply_fault(self, fault: str | None) -> bool:
        """Return True if the fault fully handled the request."""
        if fault is None or fault == "lost_reply":
            return False
        if fault == "403scope":
            self._read_body()
            self._error(403, "PERMISSION_DENIED", "Request had insufficient authentication scopes.")
            return True
        if fault == "429bare":
            self._read_body()
            self._error(429, "RESOURCE_EXHAUSTED", "Too many requests")
            return True
        if fault in ("429", "429day"):
            self._read_body()
            msg = ("Quota exceeded for quota metric 'All requests' and limit 'All requests per day'"
                   if fault == "429day" else "Too many requests per minute")
            self._error(429, "RESOURCE_EXHAUSTED", msg, {"Retry-After": "1"})
            return True
        if fault in ("500", "503"):
            self._read_body()
            self._error(int(fault), "UNAVAILABLE" if fault == "503" else "INTERNAL", "Backend error")
            return True
        if fault == "401":
            self._read_body()
            self._error(401, "UNAUTHENTICATED", "Request had invalid authentication credentials.")
            return True
        if fault == "hang":
            time.sleep(self.fake.hang_seconds)
            self._drop()
            return True
        if fault == "drop":
            self._drop()
            return True
        if fault == "drop_mid":
            self._read_body(limit_fraction=0.5)
            return True
        return False

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization") or ""
        tok = auth.removeprefix("Bearer ").strip()
        with self.fake.lock:
            ok = tok in self.fake.access_tokens
        if not ok:
            self._read_body()
            self._error(401, "UNAUTHENTICATED", "Request had invalid authentication credentials.")
        return ok

    def _photos_counted(self) -> bool:
        """Count a Photos request; reply 429 (daily) when over the fake's quota."""
        with self.fake.lock:
            self.fake.photos_requests += 1
            over = self.fake.quota_limit is not None and self.fake.photos_requests > self.fake.quota_limit
        if over:
            self._read_body()
            self._error(429, "RESOURCE_EXHAUSTED",
                        "Quota exceeded for quota metric 'All requests' and limit 'All requests per day'")
            return False
        if time.time() < self.fake.outage_until:
            self._read_body()
            code = self.fake.outage_code
            self._error(code, {500: "INTERNAL", 502: "BAD_GATEWAY", 503: "UNAVAILABLE",
                               504: "DEADLINE_EXCEEDED"}.get(code, "UNKNOWN"), "The service is currently unavailable.")
            return False
        if self.fake.photos_disabled:
            self._read_body()
            self._error(403, "PERMISSION_DENIED", "Google Photos is turned off for this account.")
            return False
        return True

    # -- routing
    def do_GET(self) -> None:  # noqa: N802
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        f = self.fake
        f.requests["GET " + u.path] += 1
        if u.path == "/generate_204":
            self._send(204)
        elif u.path == "/auth":
            # Auto-approve consent: redirect straight back with a code.
            code = "fake-code-" + secrets.token_urlsafe(6)
            with f.lock:
                f.codes.add(code)
            redirect = q.get("redirect_uri", [""])[0]
            state = q.get("state", [""])[0]
            sep = "&" if "?" in redirect else "?"
            loc = f"{redirect}{sep}{urllib.parse.urlencode({'code': code, 'state': state, 'scope': ' '.join(q.get('scope', ['']))})}"
            self._send(302, b"", {"Location": loc})
        elif u.path == "/userinfo":
            if self._authorized():
                self._send(200, {"email": f.email, "email_verified": True, "sub": "1234"})
        elif u.path == "/drive/v3/about":
            if not self._authorized():
                return
            if f.drive_disabled:
                self._error(403, "PERMISSION_DENIED", "Google Drive API has not been used in project 1 "
                            "before or it is disabled. accessNotConfigured")
                return
            sq: dict[str, str] = {"usage": str(f.storage_usage)}
            if f.storage_limit is not None:
                sq["limit"] = str(f.storage_limit)
            self._send(200, {"storageQuota": sq, "user": {"emailAddress": f.email}})
        elif u.path == "/v1/albums":
            if not self._authorized() or not self._photos_counted():
                return
            if self._apply_fault(f.next_fault("albums")):
                return
            with f.lock:
                albums = [{"id": k, "title": v["title"], "mediaItemsCount": str(v["count"])}
                          for k, v in list(f.albums.items())[: int(q.get("pageSize", ["20"])[0])]]
            self._send(200, {"albums": albums} if albums else {})
        elif u.path.startswith("/v1/albums/"):
            if not self._authorized() or not self._photos_counted():
                return
            if self._apply_fault(f.next_fault("albums")):
                return
            aid = urllib.parse.unquote(u.path.rsplit("/", 1)[1])
            with f.lock:
                a = f.albums.get(aid)
                code = f.deleted_albums.get(aid, 400)
            if a is None:
                self._album_error(code)
            else:
                self._send(200, {"id": aid, "title": a["title"], "mediaItemsCount": str(a["count"]),
                                 "isWriteable": True})
        elif u.path == "/v1/mediaItems:batchGet":
            if not self._authorized() or not self._photos_counted():
                return
            fault = f.next_fault("batchGet")
            if self._apply_fault(fault):
                return
            ids = q.get("mediaItemIds", [])
            if len(ids) > 50:
                self._error(400, "INVALID_ARGUMENT", "Request must contain at most 50 media item IDs.")
                return
            if len(set(ids)) != len(ids):
                self._error(400, "INVALID_ARGUMENT", "Request contains duplicate media item IDs.")
                return
            results = []
            with f.lock:
                for i in ids:
                    it = f.items.get(i)
                    if it is None:
                        results.append({"status": {"code": 3, "message": "Invalid media item ID."}})
                        continue
                    meta: dict[str, Any] = {"creationTime": "2020-01-01T00:00:00Z"}
                    if it.filename.lower().endswith((".mov", ".mp4", ".m4v", ".avi", ".mkv", ".mts")):
                        meta["video"] = {"status": f.video_state}
                    else:
                        meta["photo"] = {}
                    results.append({"mediaItem": {"id": it.id, "filename": it.filename, "mediaMetadata": meta}})
            self._send(200, {"mediaItemResults": results})
        else:
            self._error(404, "NOT_FOUND", f"no route {u.path}")

    def do_POST(self) -> None:  # noqa: N802
        u = urllib.parse.urlsplit(self.path)
        f = self.fake
        f.requests["POST " + u.path] += 1
        if u.path == "/token":
            self._token()
        elif u.path == "/revoke":
            self._read_body()
            self._send(200, {})
        elif u.path == "/v1/uploads":
            if not self._authorized() or not self._photos_counted():
                return
            if (self.headers.get("X-Goog-Upload-Protocol") or "").lower() == "resumable" and \
                    (self.headers.get("X-Goog-Upload-Command") or "").lower() == "start":
                self._resumable_start()
            else:
                self._raw_upload()
        elif u.path.startswith("/upload-session/"):
            if not self._photos_counted():
                return
            self._resumable_command(u.path.rsplit("/", 1)[1])
        elif u.path == "/v1/mediaItems:batchCreate":
            if not self._authorized() or not self._photos_counted():
                return
            self._batch_create()
        elif u.path == "/v1/mediaItems:search":
            if not self._authorized() or not self._photos_counted():
                return
            if self._apply_fault(f.next_fault("search")):
                return
            f.requests["search"] += 1
            body = json.loads(self._read_body() or b"{}")
            aid = body.get("albumId")
            size = min(100, int(body.get("pageSize") or 25))
            start = int(body.get("pageToken") or 0)
            with f.lock:
                if aid and aid not in f.albums:
                    self._album_error(f.deleted_albums.get(aid, 400))
                    return
                found = sorted((it for it in f.items.values() if not aid or it.album_id == aid),
                               key=lambda it: it.created)
            page = found[start:start + size]
            out: dict[str, Any] = {"mediaItems": [{"id": it.id, "filename": it.filename} for it in page]}
            if start + size < len(found):
                out["nextPageToken"] = str(start + size)
            self._send(200, out if page else {})
        elif u.path.startswith("/v1/albums/") and u.path.endswith(":batchAddMediaItems"):
            if not self._authorized() or not self._photos_counted():
                return
            if self._apply_fault(f.next_fault("albums")):
                return
            aid = u.path[len("/v1/albums/"):-len(":batchAddMediaItems")]
            body = json.loads(self._read_body() or b"{}")
            ids = list(body.get("mediaItemIds") or [])
            with f.lock:
                if aid not in f.albums:
                    self._album_error(f.deleted_albums.get(aid, 400))
                    return
                if not ids or len(ids) > 50 or len(set(ids)) != len(ids):
                    self._error(400, "INVALID_ARGUMENT", "Request contains an invalid argument.")
                    return
                if any(i not in f.items for i in ids):  # e.g. an item the app didn't create
                    self._error(400, "INVALID_ARGUMENT", "Request contains an invalid media item id.")
                    return
                for i in ids:
                    it = f.items[i]
                    if it.album_id != aid and aid not in it.other_albums:
                        it.other_albums.add(aid)
                        f.albums[aid]["count"] += 1
            self._send(200, {})
        elif u.path == "/v1/albums":
            if not self._authorized() or not self._photos_counted():
                return
            fault = f.next_fault("albums")
            if self._apply_fault(fault):
                return
            body = json.loads(self._read_body() or b"{}")
            aid = "album-" + secrets.token_hex(6)
            title = str(((body.get("album") or {}).get("title")) or "")
            with f.lock:
                f.albums[aid] = {"title": title, "count": 0}
            self._send(200, {"id": aid, "title": title})
        else:
            self._read_body()
            self._error(404, "NOT_FOUND", f"no route {u.path}")

    # -- endpoints
    def _token(self) -> None:
        f = self.fake
        fault = f.next_fault("token")
        if self._apply_fault(fault):
            return
        form = urllib.parse.parse_qs((self._read_body() or b"").decode())
        grant = form.get("grant_type", [""])[0]
        scopes = f.granted_scopes
        if grant == "authorization_code":
            code = form.get("code", [""])[0]
            with f.lock:
                ok = code in f.codes
                f.codes.discard(code)
            if not ok:
                self._send(400, {"error": "invalid_grant", "error_description": "Bad code"})
                return
            refresh = f.issue_refresh_token()
        elif grant == "refresh_token":
            refresh = form.get("refresh_token", [""])[0]
            with f.lock:
                ok = refresh in f.refresh_tokens
            if not ok:
                self._send(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
                return
        else:
            self._send(400, {"error": "unsupported_grant_type"})
            return
        access = "ya29.fake-" + secrets.token_urlsafe(10)
        with f.lock:
            f.access_tokens.add(access)
        from . import config
        scope_list = scopes if scopes is not None else (config.SCOPES + config.OPTIONAL_SCOPES +
                                                        config.IDENTITY_SCOPES)
        out: dict[str, Any] = {"access_token": access, "expires_in": 3599, "token_type": "Bearer",
                               "scope": " ".join(scope_list)}
        if grant == "authorization_code":
            out["refresh_token"] = refresh
            out["id_token"] = _jwt({"email": f.email, "email_verified": True, "sub": "1234"})
        self._send(200, out)

    def _album_error(self, code: int) -> None:
        if code == 403:
            self._error(403, "PERMISSION_DENIED", "No permission to add media items to this album.")
        elif code == 404:
            self._error(404, "NOT_FOUND", "Requested entity was not found.")
        else:
            self._error(400, "INVALID_ARGUMENT", "Invalid album id")

    def _storage_refused(self) -> bool:
        if self.fake.storage_full == "upload":
            self._read_body()
            self._error(403, "RESOURCE_EXHAUSTED", "The user's Drive storage quota has been exceeded.")
            return True
        return False

    def _raw_upload(self) -> None:
        f = self.fake
        fault = f.next_fault("upload")
        if self._apply_fault(fault):
            return
        if self._storage_refused():
            return
        data = self._read_body()
        if data is None:
            self._drop()
            return
        tok = "upload-token-" + secrets.token_urlsafe(12)
        name = urllib.parse.unquote(self.headers.get("X-Goog-Upload-File-Name") or "")
        with f.lock:
            f.uploads[tok] = Upload(len(data), hashlib.sha256(data).hexdigest(), name,
                                    data=data if len(data) <= 2 * 1024 * 1024 else None)
        if fault == "lost_reply":
            self._drop()
            return
        self._send(200, tok)

    def _resumable_start(self) -> None:
        f = self.fake
        fault = f.next_fault("upload")
        if self._apply_fault(fault):
            return
        if self._storage_refused():
            return
        self._read_body()
        sid = secrets.token_hex(8)
        size = int(self.headers.get("X-Goog-Upload-Raw-Size") or 0)
        name = urllib.parse.unquote(self.headers.get("X-Goog-Upload-File-Name") or "")
        with f.lock:
            f.sessions[sid] = Session(size=size, name=name)
        host = self.headers.get("Host") or "127.0.0.1"
        self._send(200, b"", {"X-Goog-Upload-URL": f"http://{host}/upload-session/{sid}",
                               "X-Goog-Upload-Chunk-Granularity": str(f.granularity),
                               "X-Goog-Upload-Status": "active"})

    def _resumable_command(self, sid: str) -> None:
        f = self.fake
        cmd = (self.headers.get("X-Goog-Upload-Command") or "").lower()
        with f.lock:
            s = f.sessions.get(sid)
        if s is None:
            self._read_body()
            self._error(404, "NOT_FOUND", "Upload session not found or expired")
            return
        if cmd == "query":
            fault = f.next_fault("query")
            if self._apply_fault(fault):
                return
            self._read_body()
            status = "final" if s.token else "active"
            self._send(200, s.token or b"", {"X-Goog-Upload-Status": status,
                                             "X-Goog-Upload-Size-Received": str(s.received)})
            return
        fault = f.next_fault("chunk")
        if self._apply_fault(fault):
            return
        offset = int(self.headers.get("X-Goog-Upload-Offset") or -1)
        data = self._read_body()
        if data is None:
            self._drop()
            return
        finalize = "finalize" in cmd
        with f.lock:
            if offset != s.received:
                self._error(400, "INVALID_ARGUMENT", f"offset {offset} != received {s.received}")
                return
            if not finalize and len(data) % f.granularity:
                self._error(400, "INVALID_ARGUMENT", "chunk not a multiple of the granularity")
                return
            s.hasher.update(data)
            s.received += len(data)
            if finalize:
                if s.received != s.size:
                    self._error(400, "INVALID_ARGUMENT", "size mismatch at finalize")
                    return
                tok = "upload-token-" + secrets.token_urlsafe(12)
                f.uploads[tok] = Upload(s.size, s.hasher.hexdigest(), s.name)
                s.token = tok
        if fault == "lost_reply":
            self._drop()
            return
        if finalize:
            self._send(200, s.token or "", {"X-Goog-Upload-Status": "final"})
        else:
            self._send(200, b"", {"X-Goog-Upload-Status": "active",
                                  "X-Goog-Upload-Size-Received": str(s.received)})

    def _batch_create(self) -> None:
        f = self.fake
        fault = f.next_fault("batchCreate")
        if self._apply_fault(fault):
            return
        body = json.loads(self._read_body() or b"{}")
        items = body.get("newMediaItems") or []
        album_id = body.get("albumId")
        if len(items) > 50:
            self._error(400, "INVALID_ARGUMENT", "Too many media items (max 50)")
            return
        with f.lock:
            if album_id and album_id not in f.albums:
                self._album_error(f.deleted_albums.get(album_id, 400))
                return
            results = []
            for it in items:
                smi = it.get("simpleMediaItem") or {}
                tok = smi.get("uploadToken") or ""
                name = smi.get("fileName") or ""
                up = f.uploads.get(tok)
                if up is None or up.used:
                    results.append({"uploadToken": tok, "status": {"code": 3, "message": "Failed: There was "
                                    "an error while trying to create this media item."}})
                    continue
                if name in f.reject_names:
                    results.append({"uploadToken": tok, "status": {"code": 3,
                                    "message": "Failed: Unsupported file type"}})
                    continue
                if album_id and f.albums[album_id]["count"] >= 20000:
                    results.append({"uploadToken": tok, "status": {"code": 3, "message": "Album is full"}})
                    continue
                if f.storage_full == "item":
                    results.append({"uploadToken": tok, "status": {
                        "code": 8, "message": "Failed: The user's storage quota has been exceeded."}})
                    continue
                up.used = True
                if up.sha256 in f.preexisting:
                    # Already in the library from another app: Google returns that item, which this
                    # app is not allowed to read back.
                    mid = "media-pre-" + up.sha256[:12]
                    f.hidden_items[mid] = Item(mid, name, up.sha256, up.size, None, time.time())
                    results.append({"uploadToken": tok, "status": {"message": "Success"},
                                    "mediaItem": {"id": mid, "filename": name}})
                    continue
                if f.dedupe:
                    same = next((x for x in f.items.values() if x.sha256 == up.sha256), None)
                    if same is not None:
                        if album_id and same.album_id != album_id:
                            f.albums[album_id]["count"] += 1
                        results.append({"uploadToken": tok, "status": {"message": "Success"},
                                        "mediaItem": {"id": same.id, "filename": same.filename}})
                        continue
                mid = "media-" + secrets.token_hex(8)
                f.items[mid] = Item(mid, name, up.sha256, up.size, album_id, time.time(), up.data)
                if album_id:
                    f.albums[album_id]["count"] += 1
                results.append({"uploadToken": tok, "status": {"message": "Success"},
                                "mediaItem": {"id": mid, "filename": name}})
        if fault == "lost_reply":
            self._drop()
            return
        self._send(200, {"newMediaItemResults": results})


def main() -> None:  # pragma: no cover - manual use
    import argparse
    ap = argparse.ArgumentParser(description="Run the fake Google server for manual testing")
    ap.add_argument("--email", default="tester@example.org")
    a = ap.parse_args()
    fake = FakeGoogle(email=a.email, granularity=262144).start()
    print(f"Fake Google running at {fake.url}  (Ctrl+C to stop)", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        fake.stop()


if __name__ == "__main__":  # pragma: no cover
    main()


# ---------------------------------------------------------------------------- test helpers


class MemorySecretStore:
    """Stand-in for the Keychain in tests and the self-test (never touches the real Keychain)."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def get(self, client_id: str) -> str | None:
        return self.data.get(client_id)

    def set(self, client_id: str, token: str) -> None:
        self.data[client_id] = token

    def delete(self, client_id: str) -> None:
        self.data.pop(client_id, None)


FAKE_CLIENT = {"installed": {
    "client_id": "123456-fake.apps.googleusercontent.com",
    "client_secret": "fake-secret",
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
    "redirect_uris": ["http://localhost"],
}}


def write_fake_client(path: Any = None) -> None:
    from . import config
    p = path or config.client_secret_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(FAKE_CLIENT))


def sign_in_with_fake(auth: Any, fake: FakeGoogle, confirm: bool = True) -> str:
    """Drive the real OAuth code path against the fake server (no browser)."""
    import httpx
    url = auth.begin("http://127.0.0.1:9/oauth/callback")
    r = httpx.get(url, follow_redirects=False, timeout=10)
    loc = urllib.parse.urlsplit(r.headers["location"])
    q = urllib.parse.parse_qs(loc.query)
    email = auth.complete(q["state"][0], q["code"][0])
    if confirm:
        auth.confirm(email)
    return str(email)
