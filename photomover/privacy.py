"""Hide file and folder names in the diagnostics bundle (on by default).

People send the diagnostics zip to whoever helps them. The log is fine for that except for
names: photo, video, folder and album names can be personal. Every name the ledger knows is
replaced by a short code such as <file:3fa9c2d1.jpg> or <folder:9b0e44aa>. A code is the same
everywhere in one bundle (so a support person can still follow one file through the log), but
it can't be turned back into the name without this Mac's ledger, because each install hashes
with its own random salt.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path
from typing import Any

from . import config

SALT_KEY = "diagnostics_salt"
# Characters that end a name in log text (names themselves may contain spaces).
_STOP = set("'\"()[]<>{}:;,=\t\n|")
_EXTS = sorted({e.lstrip(".") for e in (config.PHOTO_EXTS | config.RAW_EXTS | config.VIDEO_EXTS
                                        | config.MAY_FAIL_PHOTO_EXTS | config.SIDECAR_EXTS)},
               key=len, reverse=True)
_EXT_RE = re.compile(r"\.(?:" + "|".join(map(re.escape, _EXTS)) + r")(?![A-Za-z0-9])", re.IGNORECASE)
_MAX_NAME = 400
_MAX_FOLDER_PATTERNS = 20000


class NameRedactor:
    def __init__(self, db: Any) -> None:
        salt = db.get_kv(SALT_KEY)
        if not salt:
            salt = secrets.token_hex(16)
            db.set_kv(SALT_KEY, salt)
        self._salt = str(salt)
        self.files: set[str] = set()
        folders: set[str] = set()
        for (rel,) in db.query("SELECT relpath FROM files"):
            if not rel:
                continue
            self.files.add(rel)
            self.files.add(os.path.basename(rel))
            d = os.path.dirname(rel)
            while d and d not in folders:
                folders.add(d)
                folders.add(os.path.basename(d))
                d = os.path.dirname(d)
        try:
            from .fixers import part_name

            for r in db.query("SELECT f.relpath, p.part_index, p.part_count FROM parts p "
                              "JOIN files f ON f.id=p.file_id"):
                self.files.add(part_name(os.path.basename(r["relpath"]), dict(r)))
        except Exception:
            pass
        for r in db.query("SELECT title, source_folder FROM albums"):
            folders.update(x for x in (r["title"], r["source_folder"]) if x)
        for r in db.query("SELECT volume_name_at_add, root_relpath, last_mount_point FROM sources"):
            for x in (r["volume_name_at_add"], r["root_relpath"], r["last_mount_point"]):
                if x:
                    folders.add(x)
                    folders.add(os.path.basename(str(x).rstrip("/")))
        # Very short or generic names ("2019", "DCIM") would hide too much ordinary log text.
        folders = {f for f in folders if len(f) >= 4 and not f.isdigit()}
        ordered = sorted(folders, key=len, reverse=True)[:_MAX_FOLDER_PATTERNS]
        self._folder_re = (re.compile("|".join(map(re.escape, ordered))) if ordered else None)
        self._home = str(Path.home())

    def code(self, name: str) -> str:
        return hashlib.sha256((self._salt + name).encode("utf-8", "replace")).hexdigest()[:8]

    def _file_token(self, name: str) -> str:
        ext = os.path.splitext(name)[1].lower()
        return f"<file:{self.code(name)}{ext}>"

    def _line(self, line: str) -> str:
        if _EXT_RE.search(line):
            out: list[str] = []
            pos = 0
            for m in _EXT_RE.finditer(line):
                end = m.end()
                if end <= pos:
                    continue
                lo = max(pos, end - _MAX_NAME)
                # Start positions: after a stop character or a slash, or the start of the line.
                starts = [lo] + [i + 1 for i in range(lo, m.start()) if line[i] in _STOP or line[i] in " /"]
                best = None
                for s in sorted(set(starts)):
                    cand = line[s:end].lstrip()
                    if cand in self.files:
                        best = (end - len(cand), cand)
                        break
                if best is None:
                    # Not in the ledger: hide the word in front of the extension.
                    s = m.start()
                    while s > lo and line[s - 1] not in _STOP and line[s - 1] not in " /":
                        s -= 1
                    if s == m.start():
                        continue
                    best = (s, line[s:end])
                out.append(line[pos:best[0]])
                out.append(self._file_token(best[1]))
                pos = end
            out.append(line[pos:])
            line = "".join(out)
        if self._folder_re is not None:
            line = self._folder_re.sub(lambda mm: f"<folder:{self.code(mm.group(0))}>", line)
        return line

    def redact(self, text: str) -> str:
        if self._home and len(self._home) > 1:
            text = text.replace(self._home, "~")
        return "\n".join(self._line(ln) for ln in text.split("\n"))
