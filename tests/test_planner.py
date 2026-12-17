from __future__ import annotations

import pytest

from photomover import planner
from photomover.db import now_iso


def mk_source(db, name="Archive", root="Photos"):
    with db.write() as c:
        cur = c.execute("INSERT INTO sources(volume_uuid, volume_name_at_add, root_relpath, added_at) "
                        "VALUES (?,?,?,?)", (f"UUID-{name}-{root}", name, root, now_iso()))
        return cur.lastrowid


def mk_files(db, sid, folder, n, status="ready", size=1000, kind="photo", reason=None, start=0):
    rows = []
    for i in range(start, start + n):
        rel = f"{folder}/IMG_{i:06d}.jpg" if folder else f"IMG_{i:06d}.jpg"
        rows.append((sid, rel, folder, size, 0.0, kind, ".jpg", status, reason, now_iso(), now_iso()))
    with db.write() as c:
        c.executemany("INSERT INTO files(source_id, relpath, dir_relpath, size, mtime, media_kind, ext, status, "
                      "reason, first_seen_at, analyzed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)


def albums(db):
    return {r["title"]: r["planned_count"] for r in db.query("SELECT * FROM albums")}


def test_titles_follow_relative_paths(db):
    sid = mk_source(db)
    mk_files(db, sid, "2019 Iceland", 3)
    mk_files(db, sid, "Family/2012 Christmas", 2)
    mk_files(db, sid, "", 1)
    mk_files(db, sid, "Junk", 2, status="skipped", reason="not_media")
    mk_files(db, sid, "Dupes", 2, status="duplicate")
    planner.plan_albums(db)
    assert albums(db) == {"2019 Iceland": 3, "Family/2012 Christmas": 2, "Photos": 1}
    unassigned = db.scalar("SELECT COUNT(*) FROM files WHERE album_id IS NULL AND status='ready'")
    assert unassigned == 0


def test_whole_drive_root_uses_volume_name(db):
    sid = mk_source(db, name="Archive", root="")
    mk_files(db, sid, "", 2)
    planner.plan_albums(db)
    assert albums(db) == {"Archive": 2}


def test_split_over_capacity(db):
    sid = mk_source(db)
    mk_files(db, sid, "Big", 25)
    planner.plan_albums(db, capacity=10)
    assert albums(db) == {"Big (Part 1)": 10, "Big (Part 2)": 10, "Big (Part 3)": 5}
    # files keep the order of their paths across parts
    first = db.query("SELECT f.relpath, a.title FROM files f JOIN albums a ON a.id=f.album_id ORDER BY f.relpath")
    assert first[0]["title"] == "Big (Part 1)" and first[-1]["title"] == "Big (Part 3)"


def test_replanning_is_stable_and_appends(db):
    sid = mk_source(db)
    mk_files(db, sid, "Trip", 8)
    planner.plan_albums(db, capacity=10)
    before = {r["id"]: r["album_id"] for r in db.query("SELECT id, album_id FROM files")}
    # Google already has the album; then the folder grows past capacity
    db.conn.execute("UPDATE albums SET google_album_id='g1'")
    mk_files(db, sid, "Trip", 7, start=100)
    planner.plan_albums(db, capacity=10)
    after = {r["id"]: r["album_id"] for r in db.query("SELECT id, album_id FROM files")}
    assert all(after[i] == a for i, a in before.items())  # nobody moved
    # created album keeps its title; the overflow becomes Part 2
    assert albums(db) == {"Trip": 10, "Trip (Part 2)": 5}


def test_uncreated_part1_is_renamed_when_split(db):
    sid = mk_source(db)
    mk_files(db, sid, "Trip", 8)
    planner.plan_albums(db, capacity=10)
    mk_files(db, sid, "Trip", 7, start=100)
    planner.plan_albums(db, capacity=10)
    assert albums(db) == {"Trip (Part 1)": 10, "Trip (Part 2)": 5}


def test_flat_mode_and_back(db):
    sid = mk_source(db)
    mk_files(db, sid, "A", 3)
    planner.plan_albums(db)
    db.set_setting("album_mode", "flat")
    planner.plan_albums(db)
    assert db.scalar("SELECT COUNT(*) FROM files WHERE album_id IS NOT NULL") == 0
    assert db.scalar("SELECT COUNT(*) FROM albums") == 0  # never created at Google -> removed
    db.set_setting("album_mode", "folders")
    planner.plan_albums(db)
    assert albums(db) == {"A": 3}


def test_uploaded_files_never_reassigned(db):
    sid = mk_source(db)
    mk_files(db, sid, "A", 3)
    planner.plan_albums(db)
    db.conn.execute("UPDATE albums SET google_album_id='g'")
    db.conn.execute("UPDATE files SET status='done', media_item_id='m' WHERE relpath LIKE 'A/IMG_000000%'")
    db.set_setting("album_mode", "flat")
    planner.plan_albums(db)
    r = db.one("SELECT album_id FROM files WHERE status='done'")
    assert r["album_id"] is not None
    assert db.scalar("SELECT COUNT(*) FROM albums") == 1  # created album kept


def test_big_videos_count_as_pieces(db):
    sid = mk_source(db)
    mk_files(db, sid, "V", 1, status="needs_fix", reason="too_big_video", size=25_000_000_000, kind="video")
    planner.plan_albums(db)
    assert albums(db) == {"V": 3}
    db.set_setting("big_video_action", "skip")
    planner.plan_albums(db)
    assert albums(db) == {}


def test_same_folder_name_in_two_sources_shares_album(db):
    a = mk_source(db, "A", "Photos")
    b = mk_source(db, "B", "Photos")
    mk_files(db, a, "2019", 2)
    mk_files(db, b, "2019", 2)
    planner.plan_albums(db)
    assert albums(db) == {"2019": 4}


def test_title_cleanup():
    assert planner.base_title("a\n b", "R") == "a b"
    assert planner.base_title("", "Root") == "Root"
    assert len(planner.base_title("x" * 900, "R")) == 450


def test_estimate_requests_and_days(db):
    sid = mk_source(db)
    mk_files(db, sid, "A", 120, size=2_000_000)
    mk_files(db, sid, "B", 2, size=600 * 1024 * 1024, kind="video", start=500)
    planner.plan_albums(db)
    est = planner.estimate(db, bytes_per_s=10 * 1024 * 1024)
    # 120 simple uploads + 2 * (1 start + 3 chunks of 256 MB)
    assert est["requests"]["uploads"] == 120 + 2 * 4
    assert est["requests"]["batch_create"] == 3 + 1
    assert est["requests"]["albums"] == 2
    assert est["files"] == 122 and est["upload_seconds"] > 0
    assert est["quota_days"] < 1


def test_quota_days_dominate(db):
    sid = mk_source(db)
    mk_files(db, sid, "A", 30000, size=100)
    est = planner.estimate(db, bytes_per_s=10**9)
    assert est["quota_days"] > 3
    assert est["estimated_seconds"] >= 3 * 86400


@pytest.mark.parametrize("storage,needed,state", [
    (None, 10, "unknown"),
    ({"usage": "0"}, 10, "ok"),
    ({"usage": "0", "limit": str(100 * 10**12)}, 2 * 10**12, "ok"),
    ({"usage": str(99 * 10**12), "limit": str(100 * 10**12)}, int(0.95 * 10**12), "tight"),
    ({"usage": str(99 * 10**12), "limit": str(100 * 10**12)}, 2 * 10**12, "short"),
    ({"usage": "x", "limit": "y"}, 1, "unknown"),
])
def test_storage_check(storage, needed, state):
    assert planner.storage_check(storage, needed)["state"] == state


def test_dry_run_offline_and_online(db, fake):
    from photomover import auth as authm
    from photomover.fakeapi import sign_in_with_fake
    from photomover.photos_api import PhotosClient
    from photomover.quota import QuotaCounter

    sid = mk_source(db)
    mk_files(db, sid, "A", 5)
    plan = planner.dry_run(db, None)
    assert plan["storage"]["state"] == "unknown" and plan["albums"]["count"] == 1
    a = authm.AuthManager(db)
    sign_in_with_fake(a, fake)
    c = PhotosClient(a.token_provider(), QuotaCounter(db))
    plan = planner.dry_run(db, c)
    assert plan["storage"]["state"] == "ok"
    assert plan["speed"]["bytes_per_s"] > 0
    assert plan["estimate"]["upload_seconds"] is not None
    # the speed test never creates media items
    assert fake.items == {}
    assert db.scalar("SELECT COUNT(*) FROM runs WHERE mode='dry_run'") == 2
    assert db.get_kv("last_plan")["estimate"]["files"] == 5
