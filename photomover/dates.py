"""Capture-date parsing: EXIF strings, file-name patterns, folder-name patterns.

All functions are pure and return (iso_datetime, precision) or None, where precision is
one of "second", "day", "month", "year". ISO strings are naive local time
("YYYY-MM-DDTHH:MM:SS"), which is how cameras record EXIF dates.
"""

from __future__ import annotations

import datetime as dt
import re

MIN_YEAR = 1900

Parsed = tuple[str, str]


def _max_year() -> int:
    return dt.date.today().year + 1


def _mk(y: int, mo: int = 1, d: int = 1, h: int = 0, mi: int = 0, s: int = 0) -> dt.datetime | None:
    if not (MIN_YEAR <= y <= _max_year()):
        return None
    try:
        return dt.datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None


def _iso(d: dt.datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%S")


# --------------------------------------------------------------------------- EXIF / QuickTime

_EXIF_RE = re.compile(
    r"^\s*(\d{4})[:\-/](\d{1,2})[:\-/](\d{1,2})(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?"
)


def parse_exif_datetime(value: object) -> Parsed | None:
    """Parse '2019:07:04 12:34:56', '2019:07:04 12:34:56+02:00', '2019-07-04T12:34:56Z', etc.

    Rejects placeholder dates such as '0000:00:00 00:00:00' and the 1904/1970 epochs that
    appear when a camera or QuickTime writer had no clock.
    """
    if value is None:
        return None
    s = str(value).strip().strip("\x00")
    if not s:
        return None
    m = _EXIF_RE.match(s)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    h = int(m.group(4) or 0)
    mi = int(m.group(5) or 0)
    sec = int(m.group(6) or 0)
    if sec == 60:
        sec = 59
    when = _mk(y, mo, d, h, mi, sec)
    if when is None:
        return None
    if (y, mo, d) in ((1904, 1, 1), (1970, 1, 1)) and h == mi == 0:
        return None
    rest = s[m.end():]
    if m.group(4) and re.match(r"^(\.\d+)?\s*(Z|UTC|\+00:?00)\s*$", rest, re.I):
        # Explicit UTC (ffprobe creation_time, some video tags): convert to this Mac's local time,
        # matching what cameras store. Other offsets already are the local time where taken.
        local = when.replace(tzinfo=dt.UTC).astimezone().replace(tzinfo=None)
        if MIN_YEAR <= local.year <= _max_year():
            when = local
    return _iso(when), "second" if m.group(4) else "day"


# --------------------------------------------------------------------------- file names

# Order matters: most specific first. Year must not be glued to other digits.
_FILENAME_PATTERNS: list[tuple[re.Pattern[str], bool]] = [
    # 20190704_123456, IMG_20190704_123456, PXL_20210101_101010123, VID-20190704-123456
    (re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})[_\-T ]?(\d{2})(\d{2})(\d{2})"), True),
    # 2019-07-04 12.34.56 / 2019-07-04_12-34-56 / Screenshot 2019-07-04 at 12.34.56
    (re.compile(
        r"(?<!\d)(\d{4})[\-_.](\d{2})[\-_.](\d{2})(?:[ _T\-]+(?:at[ _])?(\d{2})[.\-_:h](\d{2})(?:[.\-_:m](\d{2}))?)?(?!\d)"
    ), True),
    # IMG-20190704-WA0001, 20190704 (date only, 8 digits standing alone or with separators)
    (re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)"), False),
]


def parse_filename_date(name: str) -> Parsed | None:
    """Infer a date from a file name. Requires a full year-month-day."""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    for pat, _ in _FILENAME_PATTERNS:
        for m in pat.finditer(stem):
            g = m.groups()
            y, mo, d = int(g[0]), int(g[1]), int(g[2])
            has_time = len(g) > 3 and g[3] is not None and g[4] is not None
            h = int(g[3]) if has_time else 0
            mi = int(g[4]) if has_time else 0
            s = int(g[5]) if has_time and len(g) > 5 and g[5] is not None else 0
            when = _mk(y, mo, d, h, mi, s)
            if when is None and has_time:  # time part invalid: try date only
                when = _mk(y, mo, d)
                has_time = False
            if when is not None:
                return _iso(when), "second" if has_time else "day"
    # Unix epoch milliseconds/seconds (WhatsApp, Telegram, Android exports): 13 or 10 digits
    m = re.search(r"(?<!\d)(1[0-9]{9})(\d{3})?(?!\d)", stem)
    if m:
        try:
            when = dt.datetime.fromtimestamp(int(m.group(1)))
        except (OverflowError, OSError, ValueError):
            when = None
        if when and 2001 <= when.year <= _max_year():
            return _iso(when), "second"
    return None


# --------------------------------------------------------------------------- folder names

_MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("jan", "january", "janvier"), ("feb", "february", "fevrier", "février"),
            ("mar", "march", "mars"), ("apr", "april", "avril"), ("may", "mai"),
            ("jun", "june", "juin"), ("jul", "july", "juillet"), ("aug", "august", "aout", "août"),
            ("sep", "sept", "september", "septembre"), ("oct", "october", "octobre"),
            ("nov", "november", "novembre"), ("dec", "december", "decembre", "décembre"),
        ],
        start=1,
    )
    for m in names
}
_YMD = re.compile(r"(?<!\d)(\d{4})[\-_. ](\d{1,2})[\-_. ](\d{1,2})(?!\d)")
_YM = re.compile(r"(?<!\d)(\d{4})[\-_. ](\d{1,2})(?!\d)")
_Y = re.compile(r"(?<![\d])(\d{4})(?![\d])")
_MONTH_WORD = re.compile(r"(?i)\b([a-zéû]{3,9})\b")


def parse_folder_component(name: str) -> Parsed | None:
    m = _YMD.search(name)
    if m:
        when = _mk(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if when:
            return _iso(when), "day"
    m = _YM.search(name)
    if m:
        when = _mk(int(m.group(1)), int(m.group(2)))
        if when:
            return _iso(when), "month"
    m = _Y.search(name)
    if m:
        y = int(m.group(1))
        if _mk(y) is None:
            return None
        month = None
        for w in _MONTH_WORD.findall(name):
            month = _MONTHS.get(w.lower())
            if month:
                break
        when = _mk(y, month or 1)
        if when:
            return _iso(when), "month" if month else "year"
    return None


def parse_folder_date(dir_relpath: str, root_name: str = "") -> Parsed | None:
    """Infer a date from folder names, nearest folder first.

    Handles '2012 Christmas', 'Family/2012/07', '2019-07-04 Party', 'July 2012'.
    When the nearest dated folder only has a month (e.g. '07') and its parent has the
    year (e.g. '2012'), they are combined.
    """
    parts = [p for p in dir_relpath.replace("\\", "/").split("/") if p and p != "."]
    if root_name:
        parts = [root_name, *parts]
    best: Parsed | None = None
    for i in range(len(parts) - 1, -1, -1):
        comp = parts[i]
        got = parse_folder_component(comp)
        if got:
            best = got
            break
        # Bare month folder ("07" or "July") under a year folder.
        bare = comp.strip()
        month = None
        if re.fullmatch(r"\d{1,2}", bare) and 1 <= int(bare) <= 12:
            month = int(bare)
        else:
            mm = re.fullmatch(r"(?i)(\d{1,2}[\s_\-]+)?([a-zéû]{3,9})", bare)
            if mm:
                month = _MONTHS.get(mm.group(2).lower())
        if month and i > 0:
            parent = parse_folder_component(parts[i - 1])
            if parent and parent[1] == "year":
                y = int(parent[0][:4])
                when = _mk(y, month)
                if when:
                    return _iso(when), "month"
    return best
