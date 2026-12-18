"""Gathering uploaded date-fixed copies into one album, so the user can remove duplicates."""

from __future__ import annotations

import csv

import pytest

from photomover import cleanup, reports

from .test_uploader import HAS_EXIFTOOL, env, run  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(not HAS_EXIFTOOL, reason="exiftool missing")


def test_gather_fixed_copies(env):  # noqa: F811
    env.db.set_setting("date_fix", "fix")
    run(env.uploader())
    c = cleanup.counts(env.db)
    assert c["date_fixed_uploaded"] >= 1 and c["to_gather"] == c["date_fixed_uploaded"]
    client = env.client()
    # One item Google won't accept (e.g. not created by this app): the others still go in.
    rows = env.db.query("SELECT id, media_item_id FROM files WHERE flags LIKE '%date_fixed%' AND media_item_id IS NOT NULL")
    bad = None
    if len(rows) > 1:
        bad = rows[0]
        env.fake.items.pop(bad["media_item_id"])
    res = cleanup.gather_fixed_copies(env.db, client)
    aid = env.db.get_kv(cleanup.ALBUM_KEY)
    assert env.fake.albums[aid]["title"] == cleanup.ALBUM_TITLE
    want = len(rows) - (1 if bad else 0)
    assert res["added"] == want and res["refused"] == (1 if bad else 0)
    assert env.fake.albums[aid]["count"] == want
    in_album = {i.id for i in env.fake.items.values() if aid in i.other_albums}
    assert in_album == {r["media_item_id"] for r in rows if r is not bad}
    # Nothing was deleted from Google, and a second run only retries what's left.
    n_items = len(env.fake.items)
    res2 = cleanup.gather_fixed_copies(env.db, client)
    assert res2["added"] == 0 and len(env.fake.items) == n_items
    assert len([a for a in env.fake.albums.values() if a["title"] == cleanup.ALBUM_TITLE]) == 1
    # The CSV report links every uploaded file to Google Photos.
    path = reports.export_csv(env.db)
    with path.open(encoding="utf-8-sig") as fh:
        data = list(csv.DictReader(fh))
    fixed = [r for r in data if "date_fixed" in r["flags"]]
    assert fixed and all(r["google_photos_link"].startswith("https://photos.google.com/lr/photo/") for r in fixed)


def test_nothing_to_gather_by_default(env):  # noqa: F811
    run(env.uploader())  # default: upload as is
    assert cleanup.counts(env.db)["date_fixed_uploaded"] == 0
    res = cleanup.gather_fixed_copies(env.db, env.client())
    assert res["added"] == 0 and cleanup.ALBUM_KEY not in str(env.db.get_kv(cleanup.ALBUM_KEY))
    assert not any(a["title"] == cleanup.ALBUM_TITLE for a in env.fake.albums.values())


def test_big_videos_are_not_counted_as_wont_upload(db, drive):
    from photomover import reports as rep
    from photomover.scanner import add_source, run_pipeline

    root, _ = drive
    r = add_source(db, str(root))
    run_pipeline(db, [r.source_id], keep_awake=False)
    s = rep.summary(db)
    assert s["will_fix"]["count"] >= 1
    before = s["wont_upload"]["count"]
    db.set_setting("big_video_action", "skip")
    s2 = rep.summary(db)
    assert s2["will_fix"]["count"] == 0
    assert s2["wont_upload"]["count"] == before + s["will_fix"]["count"]
