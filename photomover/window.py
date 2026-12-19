"""Photo Mover's own window on a Mac (no Terminal, no browser tab).

The window only shows the app: the upload runs in the background server, so closing this window
(or quitting it with Cmd-Q) never stops anything. Only Quit inside Photo Mover stops the server,
and then this window closes by itself. Without pywebview (or if it fails), the browser is used.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from . import config, mac

log = logging.getLogger("photomover.window")


class Api:
    """Called from the page (window.pywebview.api.*)."""

    _win: Any = None
    _url: str = ""

    def quit(self) -> bool:
        """Quit from the window: ask the server to stop, then close the window at once, so the app
        is gone from macOS right away (opening it again a second later must start it afresh, not
        land on this closing window).

        Runs in its own thread and returns at once: pywebview may call this on the main thread,
        and closing the window from there waits on the main thread itself, so the window froze and
        the app never exited (real Mac, 885c165)."""
        threading.Thread(target=self._quit_now, name="window-quit", daemon=True).start()
        return True

    def _quit_now(self) -> None:
        import urllib.parse
        import urllib.request

        try:
            parts = urllib.parse.urlsplit(self._url)
            token = urllib.parse.parse_qs(parts.query).get("t", [""])[0]
            req = urllib.request.Request(f"{parts.scheme}://{parts.netloc}/api/shutdown", data=b"{}",
                                         headers={"X-PM-Token": token, "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            log.warning("Could not ask Photo Mover to stop from the window", exc_info=True)
        self._destroy()

    def close_window(self) -> bool:
        # After Quit: close the window right away instead of waiting for the watcher.
        if self._win is None:
            return False
        threading.Timer(0.3, self._destroy).start()
        return True

    def _destroy(self) -> None:
        try:
            self._win.destroy()
        except Exception:
            pass

    def open_external(self, url: str) -> bool:
        # Google sign-in, reports and downloads open in the real browser. Only our own pages and
        # Google's sign-in page are allowed.
        if not (url.startswith("http://127.0.0.1:") or url.startswith("https://accounts.google.com/")):
            log.warning("Refused to open an unexpected address")
            return False
        return mac.open_url(url)


def _set_app_identity() -> None:
    """Show "Photo Mover" (not "Python") in the menu bar and Dock, with our icon."""
    try:
        from AppKit import NSApplication, NSImage  # type: ignore[import-not-found]
        from Foundation import NSBundle  # type: ignore[import-not-found]

        info = NSBundle.mainBundle().infoDictionary()
        if info is not None:
            info["CFBundleName"] = config.APP_NAME
        icon = Path(__file__).resolve().parent / "static" / "icon.png"
        if icon.exists():
            img = NSImage.alloc().initWithContentsOfFile_(str(icon))
            if img is not None:
                NSApplication.sharedApplication().setApplicationIconImage_(img)
    except Exception:
        log.debug("Could not set the app name/icon", exc_info=True)


def _alive(url: str) -> bool:
    from .__main__ import _alive as alive

    return alive(url)


def run(url: str) -> int:
    try:
        import webview  # type: ignore[import-not-found]
    except Exception as e:
        log.info("No app window available (%s); opening the browser instead", e)
        mac.open_url(url)
        return 0
    _set_app_identity()
    with_settings: Any = getattr(webview, "settings", None)
    if isinstance(with_settings, dict):
        with_settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        with_settings["ALLOW_DOWNLOADS"] = True
    api = Api()
    win = webview.create_window(config.APP_NAME, url, js_api=api, width=1180, height=880,
                                min_size=(700, 560), text_select=True)
    api._win = win
    api._url = url

    def watch() -> None:
        # Quit inside Photo Mover stops the server: then close this window too.
        misses = 0
        while True:
            time.sleep(2)
            misses = 0 if _alive(url) else misses + 1
            if misses >= 3:
                log.info("Photo Mover was quit; closing its window")
                try:
                    win.destroy()
                except Exception:
                    pass
                return

    threading.Thread(target=watch, name="window-watch", daemon=True).start()
    def after_start() -> None:
        # pywebview sets up the Mac app object in start(): set the name/icon after that, on the main thread.
        try:
            from PyObjCTools import AppHelper  # type: ignore[import-not-found]

            AppHelper.callAfter(_set_app_identity)
        except Exception:
            log.debug("Could not schedule the icon", exc_info=True)

    try:
        webview.start(after_start)
    except Exception:
        log.exception("The app window failed; opening the browser instead")
        mac.open_url(url)
    return 0
