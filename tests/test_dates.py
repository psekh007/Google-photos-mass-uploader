from __future__ import annotations

import pytest

from photomover.dates import parse_exif_datetime, parse_filename_date, parse_folder_date


@pytest.mark.parametrize("value,expected", [
    ("2019:07:04 12:34:56", ("2019-07-04T12:34:56", "second")),
    ("2019:07:04 12:34:56+02:00", ("2019-07-04T12:34:56", "second")),
    ("2019-07-04T12:34:56Z", ("2019-07-04T12:34:56", "second")),
    ("2019:07:04 12:34", ("2019-07-04T12:34:00", "second")),
    ("2019:07:04", ("2019-07-04T00:00:00", "day")),
    ("  2019:07:04 12:34:56\x00", ("2019-07-04T12:34:56", "second")),
    ("2016:12:31 23:59:60", ("2016-12-31T23:59:59", "second")),  # leap second
])
def test_exif_valid(value, expected):
    assert parse_exif_datetime(value) == expected


@pytest.mark.parametrize("value", [
    None, "", "0000:00:00 00:00:00", "    :  :     :  :  ", "garbage", "1904:01:01 00:00:00",
    "1970:01:01 00:00:00", "2019:13:01 00:00:00", "2019:02:30 10:00:00", "1850:01:01 00:00:00",
    "2999:01:01 00:00:00",
])
def test_exif_invalid(value):
    assert parse_exif_datetime(value) is None


@pytest.mark.parametrize("name,expected", [
    ("IMG_20190704_123456.jpg", ("2019-07-04T12:34:56", "second")),
    ("VID_20190704_123456.mp4", ("2019-07-04T12:34:56", "second")),
    ("PXL_20210101_101010123.jpg", ("2021-01-01T10:10:10", "second")),
    ("20190704_123456.jpg", ("2019-07-04T12:34:56", "second")),
    ("2019-07-04 12.34.56.jpg", ("2019-07-04T12:34:56", "second")),
    ("2019-07-04_12-34-56.jpg", ("2019-07-04T12:34:56", "second")),
    ("Screenshot 2019-07-04 at 12.34.56.png", ("2019-07-04T12:34:56", "second")),
    ("2019-07-04 party.jpg", ("2019-07-04T00:00:00", "day")),
    ("IMG-20190704-WA0001.jpg", ("2019-07-04T00:00:00", "day")),
    ("20190704.jpg", ("2019-07-04T00:00:00", "day")),
    ("2019.07.04.jpg", ("2019-07-04T00:00:00", "day")),
])
def test_filename_dates(name, expected):
    assert parse_filename_date(name) == expected


@pytest.mark.parametrize("name", [
    "IMG_1234.JPG", "DSC01234.JPG", "P1010001.JPG", "DSC_2012.JPG", "IMG_12345678.jpg",
    "photo.jpg", "20191399_999999.jpg", "scan001.jpg",
])
def test_filename_no_date(name):
    assert parse_filename_date(name) is None


def test_filename_epoch_ms():
    got = parse_filename_date("1562198400000.jpg")
    assert got is not None and got[0].startswith("2019-07-0")


@pytest.mark.parametrize("folder,expected", [
    ("2012 Christmas", ("2012-01-01T00:00:00", "year")),
    ("Family/2012 Christmas", ("2012-01-01T00:00:00", "year")),
    ("2012/07", ("2012-07-01T00:00:00", "month")),
    ("Family/2012/07", ("2012-07-01T00:00:00", "month")),
    ("2012/July", ("2012-07-01T00:00:00", "month")),
    ("2019-07-04 Party", ("2019-07-04T00:00:00", "day")),
    ("2019-07 Trip", ("2019-07-01T00:00:00", "month")),
    ("July 2012", ("2012-07-01T00:00:00", "month")),
    ("Décembre 2015", ("2015-12-01T00:00:00", "month")),
    ("2010/Summer/beach", ("2010-01-01T00:00:00", "year")),  # nearest dated ancestor
])
def test_folder_dates(folder, expected):
    assert parse_folder_date(folder) == expected


@pytest.mark.parametrize("folder", ["", "Undated", "Misc/stuff", "DSC10000", "Folder 12345"])
def test_folder_no_date(folder):
    assert parse_folder_date(folder) is None


def test_folder_uses_root_name():
    assert parse_folder_date("", root_name="2005 Wedding") == ("2005-01-01T00:00:00", "year")
    assert parse_folder_date("sub", root_name="2005 Wedding") == ("2005-01-01T00:00:00", "year")


def test_utc_dates_converted_to_local(monkeypatch):
    import os
    import time

    monkeypatch.setenv("TZ", "America/Toronto")
    time.tzset()
    try:
        assert parse_exif_datetime("2019-07-04T12:34:56.000000Z") == ("2019-07-04T08:34:56", "second")
        assert parse_exif_datetime("2019:07:04 12:34:56+00:00") == ("2019-07-04T08:34:56", "second")
        # explicit non-UTC offset = local time where taken: keep wall clock
        assert parse_exif_datetime("2019:07:04 12:34:56+02:00") == ("2019-07-04T12:34:56", "second")
        # no zone: camera wall clock
        assert parse_exif_datetime("2019:07:04 12:34:56") == ("2019-07-04T12:34:56", "second")
    finally:
        os.environ.pop("TZ", None)
        time.tzset()
