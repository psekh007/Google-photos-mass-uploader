from __future__ import annotations

import pytest

from photomover import config, preflight
from photomover.preflight import classify_basic, classify_full, media_kind


def f(**kw):
    base = {"ext": ".jpg", "size": 1000, "media_kind": "photo", "width": 1000, "height": 800,
            "date_source": "exif"}
    base.update(kw)
    return base


@pytest.mark.parametrize("ext,kind", [
    (".jpg", "photo"), (".heic", "photo"), (".dng", "photo"), (".cr3", "photo"), (".tif", "photo"),
    (".avif", "photo"), (".mov", "video"), (".mts", "video"), (".mkv", "video"), (".txt", "other"),
    (".psd", "other"), (".aae", "other"), ("", "other"),
])
def test_media_kind(ext, kind):
    assert media_kind(ext) == kind


def test_ext_of_lowercases():
    assert preflight.ext_of("IMG_1.JPG") == ".jpg"
    assert preflight.ext_of("noext") == ""
    assert preflight.ext_of("archive.tar.GZ") == ".gz"


# ----- every rule ---------------------------------------------------------------

def test_rule_sidecar():
    for ext in (".aae", ".xmp"):
        d = classify_basic(ext, 100)
        assert (d.status, d.reason) == ("skipped", "sidecar")


def test_rule_unsupported():
    for ext in (".psd", ".webm", ".svg", ".flv"):
        assert classify_basic(ext, 100).reason == "unsupported_type"


def test_rule_not_media():
    for ext in (".txt", ".pdf", ".zip", ""):
        assert classify_basic(ext, 100).reason == "not_media"


def test_rule_zero_bytes():
    d = classify_basic(".jpg", 0)
    assert (d.status, d.reason) == ("skipped", "zero_bytes")


def test_rule_too_big_video_is_fixable():
    d = classify_basic(".mov", config.MAX_VIDEO_BYTES + 1)
    assert (d.status, d.reason) == ("needs_fix", "too_big_video")
    assert classify_basic(".mov", config.MAX_VIDEO_BYTES) is None


def test_rule_too_big_photo_bytes():
    d = classify_basic(".jpg", config.MAX_PHOTO_BYTES + 1)
    assert (d.status, d.reason) == ("skipped", "too_big_photo")
    assert classify_basic(".jpg", config.MAX_PHOTO_BYTES) is None


def test_rule_too_big_photo_pixels():
    d = classify_full(f(width=20000, height=10001))
    assert d.reason == "too_big_photo"
    assert classify_full(f(width=20000, height=10000)).status == "ready"


def test_rule_too_small():
    assert classify_full(f(width=100, height=1000)).reason == "too_small"
    assert classify_full(f(width=1000, height=255)).reason == "too_small"
    assert classify_full(f(width=256, height=256)).status == "ready"


def test_too_small_not_applied_to_video_or_unknown_dims():
    assert classify_full(f(ext=".mov", media_kind="video", width=100, height=100)).status == "ready"
    assert classify_full(f(width=None, height=None)).status == "ready"


def test_too_small_respects_setting():
    s = dict(config.DEFAULT_SETTINGS, min_dimension=0)
    assert classify_full(f(width=10, height=10), s).status == "ready"


def test_rule_may_fail_is_ready_with_flag():
    for ext in (".tif", ".tiff", ".bmp"):
        d = classify_full(f(ext=ext))
        assert d.status == "ready" and "may_fail_type" in d.flags


def test_rule_unreadable():
    assert classify_full(f(unreadable=True)).reason == "unreadable"


def test_large_photo_flag():
    d = classify_full(f(size=config.RECOMMENDED_PHOTO_BYTES + 1))
    assert d.status == "ready" and "large_photo" in d.flags


@pytest.mark.parametrize("src,flag", [
    ("filename", "date_from_filename"), ("folder", "date_from_folder"), ("mtime", "date_from_mtime"),
    ("none", "no_date"), (None, "no_date"),
])
def test_date_flags(src, flag):
    assert flag in classify_full(f(date_source=src)).flags


def test_exif_date_no_flag():
    assert classify_full(f()).flags == set()


def test_metadata_error_flag_only_without_dims():
    assert "metadata_error" in classify_full(f(width=None, height=None, metadata_error="x")).flags
    assert "metadata_error" not in classify_full(f(metadata_error="x")).flags


def test_basic_takes_precedence_in_full():
    assert classify_full(f(ext=".txt", media_kind="other")).reason == "not_media"


# ----- dates ----------------------------------------------------------------------

def test_resolve_date_priority():
    emb = ("2019-07-04T12:00:00", "second")
    assert preflight.resolve_date(emb, "IMG_20180101_000000.jpg", "2010", "", 0, False)[1] == "exif"
    assert preflight.resolve_date(None, "IMG_20180101_000000.jpg", "2010", "", 0, False)[1] == "filename"
    assert preflight.resolve_date(None, "a.jpg", "2010 Trip", "", 0, False)[1] == "folder"
    assert preflight.resolve_date(None, "a.jpg", "x", "", 1.6e9, False) == (None, "none", None)
    d, src, prec = preflight.resolve_date(None, "a.jpg", "x", "", 1.6e9, True)
    assert src == "mtime" and d.startswith("2020-09-1")


# ----- duplicates -----------------------------------------------------------------

def test_keeper_prefers_best_date_then_short_path():
    g = [
        {"id": 1, "relpath": "a/very/long/path/IMG.jpg", "date_source": "exif", "status": "ready"},
        {"id": 2, "relpath": "b/IMG.jpg", "date_source": "folder", "status": "ready"},
        {"id": 3, "relpath": "c/IMG.jpg", "date_source": "exif", "status": "ready"},
    ]
    assert preflight.plan_duplicates([g]) == {1: 3, 2: 3}


def test_keeper_prefers_already_uploaded():
    g = [
        {"id": 1, "relpath": "a.jpg", "date_source": "exif", "status": "ready"},
        {"id": 2, "relpath": "long/b.jpg", "date_source": "none", "status": "done"},
    ]
    assert preflight.plan_duplicates([g]) == {1: 2}


def test_uploaded_items_never_marked_duplicate():
    g = [
        {"id": 1, "relpath": "a.jpg", "date_source": "exif", "status": "done"},
        {"id": 2, "relpath": "b.jpg", "date_source": "exif", "status": "verified"},
    ]
    assert preflight.plan_duplicates([g]) == {}


def test_singletons_ignored():
    assert preflight.plan_duplicates([[{"id": 1, "relpath": "a", "status": "ready"}]]) == {}


# ----- live photos & sidecars ----------------------------------------------------

def test_live_pairs_and_sidecars():
    files = [
        {"id": 1, "relpath": "d/IMG_1.HEIC", "ext": ".heic"},
        {"id": 2, "relpath": "d/IMG_1.MOV", "ext": ".mov"},
        {"id": 3, "relpath": "d/IMG_2.JPG", "ext": ".jpg"},
        {"id": 4, "relpath": "d/IMG_2.AAE", "ext": ".aae"},
        {"id": 5, "relpath": "e/IMG_1.MOV", "ext": ".mov"},  # other folder: not a pair
        {"id": 6, "relpath": "d/DSC_3.NEF", "ext": ".nef"},
        {"id": 7, "relpath": "d/DSC_3.NEF.xmp", "ext": ".xmp"},
        {"id": 8, "relpath": "d/2019.07.04 a.jpg", "ext": ".jpg"},  # dots in name
        {"id": 9, "relpath": "d/2019.07.04 b.mov", "ext": ".mov"},
    ]
    live, side = preflight.find_live_pairs_and_sidecars(files)
    assert live == {1, 2}
    assert side == {3, 6}


def test_live_pair_case_insensitive():
    files = [{"id": 1, "relpath": "IMG_1.jpg", "ext": ".jpg"}, {"id": 2, "relpath": "img_1.MOV", "ext": ".mov"}]
    assert preflight.find_live_pairs_and_sidecars(files)[0] == {1, 2}
