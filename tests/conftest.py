from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from photomover import fixtures  # noqa: E402
from photomover.db import Database  # noqa: E402


@pytest.fixture(autouse=True)
def pm_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test gets its own isolated PHOTOMOVER_HOME."""
    home = tmp_path / "pmhome"
    monkeypatch.setenv("PHOTOMOVER_HOME", str(home))
    monkeypatch.setenv("PHOTOMOVER_VOLUMES_ROOT", str(tmp_path / "Volumes"))
    home.mkdir()
    return home


@pytest.fixture
def db(pm_home: Path) -> Database:
    d = Database(pm_home / "ledger.sqlite3")
    yield d
    d.close()


@pytest.fixture
def drive(tmp_path: Path) -> tuple[Path, dict[str, fixtures.Expect]]:
    root = tmp_path / "drive"
    exp = fixtures.build_test_drive(root, include_huge=True)
    return root, exp


def file_rows(db: Database, source_id: int | None = None) -> dict[str, dict]:
    q = "SELECT * FROM files" + (" WHERE source_id=?" if source_id else "")
    return {r["relpath"]: dict(r) for r in db.query(q, (source_id,) if source_id else ())}


def flags_of(row: dict) -> set[str]:
    return {f for f in (row["flags"] or "").split(",") if f}
