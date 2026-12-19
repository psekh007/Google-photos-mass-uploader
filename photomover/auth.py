"""Google sign-in (installed-app loopback flow) with the refresh token in the macOS Keychain.

* The OAuth client comes from ~/PhotoMover/client_secret.json (a "Desktop app" client).
* google-auth-oauthlib builds the consent URL (with PKCE) and exchanges the code.
* The refresh token is stored ONLY in the Keychain (keyring). The access token lives in memory.
* Before the first upload the account email must be confirmed explicitly (safety rule 6);
  the confirmation is tied to that exact email.
"""

from __future__ import annotations

import base64
import contextlib
import http.server
import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from . import config
from .db import Database, now_iso

log = logging.getLogger("photomover.auth")

# Granular consent can return fewer scopes than requested; we check them ourselves.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

PENDING_TTL = 15 * 60


class AuthError(RuntimeError):
    """kind: no_client | bad_client | keychain | signed_out | denied | network | state"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


# ---------------------------------------------------------------------------- client secret

CLIENT_HELP = ("Create a Google Cloud OAuth client of type 'Desktop app' and download its JSON "
               "(see How to set up Google, step 4).")


def parse_client_config(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError as e:
        raise AuthError("bad_client", f"That file is not valid JSON. {CLIENT_HELP}") from e
    if not isinstance(data, dict):
        raise AuthError("bad_client", f"Unexpected file contents. {CLIENT_HELP}")
    if "web" in data and "installed" not in data:
        raise AuthError("bad_client", "This is a 'Web application' client. Photo Mover needs a "
                        "'Desktop app' client: create one in Google Cloud > Google Auth Platform > Clients (How to set up Google, step 4).")
    inst = data.get("installed")
    if not isinstance(inst, dict):
        raise AuthError("bad_client", f"No 'installed' section found. {CLIENT_HELP}")
    if inst.get("client_id") and not inst.get("client_secret"):
        raise AuthError("bad_client", "The client file has no secret in it. Google shows a client's secret only "
                        "once, when it is created, so a file downloaded later can lack it. In Google Cloud > "
                        "Google Auth Platform > Clients, create a NEW 'Desktop app' client and click Download JSON straight away "
                        "(How to set up Google, step 4).")
    for k in ("client_id", "client_secret"):
        if not inst.get(k) or not isinstance(inst.get(k), str):
            raise AuthError("bad_client", f"The client file is missing '{k}'. {CLIENT_HELP}")
    if not inst["client_id"].endswith(".apps.googleusercontent.com") and not os.environ.get(
            "PHOTOMOVER_FAKE_GOOGLE"):
        raise AuthError("bad_client", f"The client id doesn't look like a Google OAuth client id. {CLIENT_HELP}")
    return data


def load_client_config(path: Path | None = None) -> dict[str, Any]:
    p = path or config.client_secret_path()
    if not p.exists():
        raise AuthError("no_client", f"No Google client file yet ({p}). {CLIENT_HELP}")
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        raise AuthError("bad_client", f"Could not read {p}: {e}") from e
    return parse_client_config(text)


def save_client_config(text: str, path: Path | None = None) -> dict[str, Any]:
    data = parse_client_config(text)
    p = path or config.client_secret_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, p)
    os.chmod(p, 0o600)
    return data


def client_id_hint(cid: str) -> str:
    """Short, non-secret form for logs and the UI."""
    head = cid.split("-")[0]
    return head[:6] + "…" if len(head) > 6 else head


# ---------------------------------------------------------------------------- keychain


class _MemoryKeyring:
    """Test-only stand-in for the Keychain on a Windows PC (WSL), which has none. Keeps the sign-in
    in memory only (never on disk), so it is forgotten when Photo Mover quits. Never used on a Mac."""

    def __init__(self) -> None:
        self._d: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, user: str) -> str | None:
        return self._d.get((service, user))

    def set_password(self, service: str, user: str, token: str) -> None:
        self._d[(service, user)] = token

    def delete_password(self, service: str, user: str) -> None:
        self._d.pop((service, user), None)


_MEMORY_KEYRING = _MemoryKeyring()


def memory_keyring_enabled() -> bool:
    return os.environ.get("PHOTOMOVER_MEMORY_KEYRING") == "1" and sys.platform != "darwin"


class SecretStore:
    """Refresh token in the macOS Keychain (via keyring). Never written to plain files."""

    def __init__(self, service: str = config.KEYCHAIN_SERVICE) -> None:
        self.service = service

    @staticmethod
    def _keyring() -> Any:
        if memory_keyring_enabled():
            return _MEMORY_KEYRING
        try:
            import keyring
            from keyring.backends import fail
        except Exception as e:  # pragma: no cover - dependency missing
            raise AuthError("keychain", f"The keyring module is not available: {e}") from e
        kr = keyring.get_keyring()
        if isinstance(kr, fail.Keyring) or "fail" in type(kr).__module__ or "null" in type(kr).__module__:
            raise AuthError("keychain", "No secure keychain is available on this computer, so Photo "
                            "Mover can't store your Google sign-in safely. (On a Mac this is the "
                            "Keychain; make sure you're logged in to the Mac normally.)")
        return keyring

    def username(self, client_id: str) -> str:
        return f"refresh-token:{client_id}"

    def get(self, client_id: str) -> str | None:
        kr = self._keyring()
        try:
            return kr.get_password(self.service, self.username(client_id))
        except Exception as e:
            raise AuthError("keychain", f"Could not read the Keychain: {type(e).__name__}. If macOS "
                            "asked for permission, click 'Always Allow'.") from e

    def set(self, client_id: str, token: str) -> None:
        kr = self._keyring()
        try:
            kr.set_password(self.service, self.username(client_id), token)
        except Exception as e:
            raise AuthError("keychain", f"Could not save to the Keychain: {type(e).__name__}. If macOS "
                            "asked for permission, click 'Always Allow', then sign in again.") from e

    def delete(self, client_id: str) -> None:
        kr = self._keyring()
        with contextlib.suppress(Exception):
            kr.delete_password(self.service, self.username(client_id))


def keychain_backend_name() -> str:
    if memory_keyring_enabled():
        return "memory only (test mode on a Windows PC; sign in again after each restart)"
    try:
        import keyring
        kr = keyring.get_keyring()
        return f"{type(kr).__module__}.{type(kr).__name__}"
    except Exception as e:
        return f"unavailable ({e})"


# ---------------------------------------------------------------------------- id token


def decode_id_token_unverified(id_token: str) -> dict[str, Any]:
    """Read the claims of an ID token we received directly from Google's token endpoint over
    TLS (OpenID Connect allows skipping signature checks in that case). Used only for display."""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        return data if isinstance(data, dict) else {}
    except (IndexError, ValueError):
        return {}


# ---------------------------------------------------------------------------- manager


@dataclass
class Pending:
    flow: Any
    created: float
    redirect_uri: str


class AuthManager:
    def __init__(self, db: Database, store: SecretStore | None = None,
                 endpoints: dict[str, str] | None = None) -> None:
        self.db = db
        self.store = store or SecretStore()
        self.ep = endpoints or config.api_endpoints()
        self._lock = threading.RLock()
        self._pending: dict[str, Pending] = {}
        self._access: tuple[str, float] | None = None  # (token, expires_at monotonic)
        self.last_error: str | None = None
        self._refresh_cache: tuple[str, str] | None = None

    # -- client
    def client(self) -> dict[str, Any]:
        data = load_client_config()
        inst = dict(data["installed"])
        inst["auth_uri"] = self.ep["auth"]
        inst["token_uri"] = self.ep["token"]
        return {"installed": inst}

    def client_id(self) -> str:
        return str(self.client()["installed"]["client_id"])

    # -- status
    @property
    def email(self) -> str | None:
        return self.db.get_kv("account_email")

    def scopes(self) -> list[str]:
        return list(self.db.get_kv("account_scopes") or [])

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"client": False, "client_error": None, "client_hint": None,
                               "signed_in": False, "email": None, "confirmed": False,
                               "missing_scopes": [], "drive_scope": False, "error": self.last_error,
                               "expected_domain": None, "domain_ok": True, "keychain": keychain_backend_name()}
        try:
            cid = self.client_id()
            out["client"] = True
            out["client_hint"] = client_id_hint(cid)
        except AuthError as e:
            out["client_error"] = str(e)
            return out
        try:
            has = bool(self.store.get(cid))
        except AuthError as e:
            out["error"] = str(e)
            has = False
        email = self.email
        out["signed_in"] = has and bool(email)
        out["email"] = email if has else None
        sc = set(self.scopes())
        out["missing_scopes"] = sorted(config.REQUIRED_SCOPES - sc) if has else []
        out["drive_scope"] = config.SCOPE_DRIVE_META in sc
        out["confirmed"] = bool(out["signed_in"] and email and self.db.get_kv("confirmed_account") == email)
        dom = str(self.db.get_settings().get("expected_domain") or "").strip().lower()
        out["expected_domain"] = dom or None
        if email and dom:
            out["domain_ok"] = email.lower().endswith("@" + dom)
        return out

    def ready_to_upload(self) -> tuple[bool, str]:
        s = self.status()
        if not s["client"]:
            return False, s["client_error"] or "Google client file missing"
        if not s["signed_in"]:
            return False, "Sign in to Google first."
        if s["missing_scopes"]:
            return False, "Google sign-in is missing permissions. Sign in again and allow everything."
        if not s["confirmed"]:
            return False, f"Confirm that {s['email']} is the right account before uploading."
        return True, ""

    # -- sign in
    def begin(self, redirect_uri: str) -> str:
        from google_auth_oauthlib.flow import Flow

        if redirect_uri.startswith("http://") and os.environ.get("PHOTOMOVER_FAKE_GOOGLE"):
            os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # fake server only (plain http)
        scopes = config.SCOPES + config.OPTIONAL_SCOPES + config.IDENTITY_SCOPES
        flow = Flow.from_client_config(self.client(), scopes=scopes, redirect_uri=redirect_uri,
                                       autogenerate_code_verifier=True)
        state = secrets.token_urlsafe(24)
        url, _ = flow.authorization_url(access_type="offline", prompt="consent", state=state,
                                        include_granted_scopes="true")
        with self._lock:
            now = time.time()
            self._pending = {k: v for k, v in self._pending.items() if now - v.created < PENDING_TTL}
            self._pending[state] = Pending(flow, now, redirect_uri)
        log.info("Sign-in started (client %s)", client_id_hint(self.client_id()))
        return str(url)

    def complete(self, state: str, code: str | None, error: str | None = None) -> str:
        with self._lock:
            pend = self._pending.pop(state, None)
        if pend is None or time.time() - pend.created > PENDING_TTL:
            raise AuthError("state", "This sign-in link expired or was already used. Start sign-in again.")
        if error:
            raise AuthError("denied", "Google sign-in was cancelled or denied "
                            f"({error}). Start again and click Allow.")
        if not code:
            raise AuthError("denied", "Google didn't send a sign-in code. Start sign-in again.")
        try:
            token = pend.flow.fetch_token(code=code)
        except Exception as e:
            log.warning("Token exchange failed: %s", type(e).__name__)
            raise AuthError("network", f"Could not finish sign-in with Google ({type(e).__name__}: "
                            f"{str(e)[:200]}). Check the internet connection and try again.") from e
        refresh = token.get("refresh_token")
        if not refresh:
            raise AuthError("denied", "Google did not return a long-lived sign-in. Remove Photo Mover's "
                            "access at myaccount.google.com > Security > Third-party access, then sign in again.")
        granted = token.get("scope") or []
        if isinstance(granted, str):
            granted = granted.split()
        email = decode_id_token_unverified(str(token.get("id_token") or "")).get("email")
        access = str(token.get("access_token") or "")
        expires_in = float(token.get("expires_in") or 3000)
        with self._lock:
            self._access = (access, time.monotonic() + expires_in - 120) if access else None
        if not email and access:
            with contextlib.suppress(Exception):
                r = httpx.get(self.ep["userinfo"], headers={"Authorization": "Bearer " + access}, timeout=30)
                email = r.json().get("email")
        if not email:
            raise AuthError("denied", "Google didn't tell us which account you signed in with. Sign in "
                            "again and allow 'See your primary Google Account email address'.")
        cid = self.client_id()
        self.store.set(cid, refresh)
        with self._lock:
            self._refresh_cache = (cid, refresh)
            self._access = None
        previous = self.email
        self.db.set_kv("account_email", email)
        self.db.set_kv("account_scopes", sorted(granted))
        self.db.set_kv("signed_in_at", now_iso())
        if previous != email:
            self.db.set_kv("confirmed_account", None)
        self.last_error = None
        missing = config.REQUIRED_SCOPES - set(granted)
        self.db.event("signed_in", f"Signed in to Google as {email}"
                      + (f" (missing permissions: {', '.join(sorted(missing))})" if missing else ""),
                      level="warning" if missing else "info")
        return str(email)

    def confirm(self, email: str) -> None:
        cur = self.email
        if not cur or email.strip().lower() != cur.lower():
            raise AuthError("state", "The confirmed email doesn't match the signed-in account.")
        self.db.set_kv("confirmed_account", cur)
        self.db.set_kv("confirmed_at", now_iso())
        self.db.event("account_confirmed", f"Upload target confirmed: {cur}")

    def sign_out(self) -> None:
        try:
            cid = self.client_id()
        except AuthError:
            cid = None
        if cid:
            tok = None
            with contextlib.suppress(AuthError):
                tok = self.store.get(cid)
            if tok:
                with contextlib.suppress(Exception):
                    httpx.post(self.ep["revoke"], data={"token": tok}, timeout=20)
            self.store.delete(cid)
        with self._lock:
            self._access = None
            self._refresh_cache = None
        for k in ("account_email", "account_scopes", "confirmed_account", "confirmed_at"):
            self.db.set_kv(k, None)
        self.db.event("signed_out", "Signed out of Google")

    # -- access tokens
    def access_token(self, force_refresh: bool = False) -> str:
        with self._lock:
            if not force_refresh and self._access and time.monotonic() < self._access[1]:
                return self._access[0]
            cid = self.client_id()
            inst = self.client()["installed"]
            # Read the Keychain once per sign-in and keep the token in memory: a Keychain prompt
            # (e.g. after a Python update) must not stall every upload thread each hour.
            if self._refresh_cache and self._refresh_cache[0] == cid:
                refresh = self._refresh_cache[1]
            else:
                refresh = self.store.get(cid)
                if refresh:
                    self._refresh_cache = (cid, refresh)
            if not refresh:
                raise AuthError("signed_out", "Not signed in to Google.")
            try:
                r = httpx.post(self.ep["token"], data={
                    "client_id": cid, "client_secret": inst["client_secret"],
                    "refresh_token": refresh, "grant_type": "refresh_token"}, timeout=30)
            except httpx.HTTPError as e:
                raise AuthError("network", f"Could not reach Google to refresh sign-in ({type(e).__name__}).") from e
            try:
                data = r.json()
            except ValueError:
                data = {}
            if r.status_code >= 400 or "access_token" not in data:
                err = str(data.get("error") or r.status_code)
                if err in ("invalid_grant", "unauthorized_client", "invalid_client"):
                    self._refresh_cache = None  # re-read the Keychain next time (maybe signed in again)
                    first = self.last_error is None
                    # Google's own reason (no token in it) tells a revoked/expired token from a
                    # Workspace "sign in again every N hours" rule (error_subtype invalid_rapt).
                    sub = str(data.get("error_subtype") or "")
                    log.warning("Google refused to refresh the sign-in: %s %s %s", err, sub,
                                str(data.get("error_description") or "")[:200])
                    if sub == "invalid_rapt":
                        self.last_error = ("Google asks for a new sign-in: your Workspace requires signing in "
                                           "again regularly. Sign in again. To stop it, the Workspace admin can "
                                           "exempt Photo Mover (How to set up Google, step 5).")
                    else:
                        self.last_error = ("Google sign-in expired or was revoked. Sign in again (if this keeps "
                                           "happening, personal account: publish the app; Workspace: Audience "
                                           "'Internal'. How to set up Google, step 3).")
                    if first:
                        self.db.event("signed_out", self.last_error, level="error")
                    raise AuthError("signed_out", self.last_error)
                raise AuthError("network", f"Google refused to refresh the sign-in ({err}); will retry.")
            tok = str(data["access_token"])
            self._access = (tok, time.monotonic() + float(data.get("expires_in") or 3000) - 120)
            return tok

    def token_provider(self) -> Any:
        return lambda force=False: self.access_token(force)


# ---------------------------------------------------------------------------- terminal sign-in


def cli_sign_in(auth: AuthManager, open_browser: bool = True, timeout: float = 600) -> str:
    """Sign in from the terminal: temporary loopback server for the redirect."""
    result: dict[str, Any] = {}
    done = threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            u = urllib.parse.urlsplit(self.path)
            if u.path != "/oauth/callback":
                self.send_response(404)
                self.end_headers()
                return
            q = urllib.parse.parse_qs(u.query)
            try:
                result["email"] = auth.complete(q.get("state", [""])[0], q.get("code", [None])[0],
                                                q.get("error", [None])[0])
                msg = f"Signed in as {result['email']}. You can close this tab and go back to Photo Mover."
            except AuthError as e:
                result["error"] = e
                msg = f"Sign-in failed: {e}"
            body = f"<html><body style='font-family:system-ui;padding:40px'><h2>Photo Mover</h2><p>{_esc(msg)}</p></body></html>"
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            done.set()

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = auth.begin(f"http://127.0.0.1:{srv.server_address[1]}/oauth/callback")
        print("\nOpen this link to sign in to Google (opening it in your browser now):\n\n  " + url + "\n",
              flush=True)
        if open_browser:
            with contextlib.suppress(Exception):
                from . import mac

                mac.open_url(url)
        if not done.wait(timeout):
            raise AuthError("denied", "Timed out waiting for Google sign-in.")
    finally:
        srv.shutdown()
        srv.server_close()
    if "error" in result:
        raise result["error"]
    return str(result["email"])


def _esc(s: str) -> str:
    import html
    return html.escape(s)
