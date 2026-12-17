"""Cheap guards for the plain-JS UI: every element the script looks up must exist in the page."""
from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "photomover" / "static"


def test_every_looked_up_id_exists():
    js = (STATIC / "app.js").read_text()
    html = (STATIC / "index.html").read_text()
    ids = set(re.findall(r'\bid="([^"]+)"', html))
    used = set(re.findall(r'\$\("([^"]+)"\)', js)) | set(re.findall(r'getElementById\("([^"]+)"\)', js))
    used -= {"toasts"}  # created by the script itself
    missing = sorted(used - ids)
    assert not missing, f"app.js uses ids missing from index.html: {missing}"
    assert len(ids) == len(re.findall(r'\bid="', html)), "duplicate id in index.html"


def test_simple_view_is_default_and_complete():
    html = (STATIC / "index.html").read_text()
    js = (STATIC / "app.js").read_text()
    assert '<body class="simple">' in html
    assert 'class="screen active" id="screen-simple"' in html
    # every data-act the simple model can emit has a handler
    acts = set(re.findall(r'm\.acts\.push\(((?:\["[a-z]+"[^\]]*\](?:, )?)+)\)', js))
    names = set()
    for group in acts:
        names |= set(re.findall(r'\["([a-z]+)"', group))
    names.add("wontlist")
    handlers = set(re.findall(r'^\s+([a-z]+): ', js[js.index("const SIMPLE_ACTS"):js.index('$("screen-simple")')], re.M))
    assert names and names <= handlers, names - handlers
