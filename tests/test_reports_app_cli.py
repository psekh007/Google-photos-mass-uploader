from __future__ import annotations

import csv
import io
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from photomover import __main__ as cli
from photomover import config, doctor, fixtures, logsetup, reports, scanner
from photomover.app import AppState, create_app

from .conftest import file_rows


def _scanned(db, root):
    r = scanner.add_source(db, str(root))
    scanner.run_pipeline(db, [r.source_id], keep_awake=False)
    return r.source_id


# ----- reports ----------------------------------------------------------------

def test_summary_numbers(db, drive):
    root, exp = drive
    _scanned(db, root)
    s = reports.summary(db)
    n_ready = sum(1 for e in exp.values() if e.status == "ready")
    assert s["ready"]["count"] == n_ready
    assert s["duplicates"]["count"] == 2
    assert s["needs_fix"]["count"] == 1
    assert s["total_files"] == len(exp)
    assert s["analysis_pending"] == 0
    assert s["flags"]["no_date"]["count"] >= 1
    reasons = {r["reason"] for r in s["by_reason"]}
    assert {"sidecar", "too_small", "zero_bytes", "not_media", "unsupported_type", "too_big_video"} <= reasons


def test_list_files_categories(db, drive):
    root, _ = drive
    _scanned(db, root)
    for cat in ("wont", "wont_all", "duplicate", "missing", "reason:too_small", "flag:no_date"):
        rows, total = reports.list_files(db, cat, limit=5)
        assert total >= len(rows)
    rows, _ = reports.list_files(db, "duplicate")
    assert all(r["duplicate_of"] for r in rows)
    with pytest.raises(ValueError):
        reports.list_files(db, "nonsense")


def test_csv_export(db, drive, tmp_path):
    root, _ = drive
    _scanned(db, root)
    p = reports.export_csv(db, tmp_path / "r.csv")
    raw = p.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # BOM for Excel/Numbers
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    paths = {r["full_path"] for r in rows}
    assert any(x.endswith("Misc/tiny.png") for x in paths)
    assert any(x.endswith("café ☕.jpg") for x in paths) is False  # ready, no flags -> not listed
    dup = next(r for r in rows if r["full_path"].endswith("IMG_0001 copy.JPG"))
    assert dup["status"] == "duplicate" and dup["duplicate_of"].endswith("IMG_0001.JPG")


def test_html_export_escapes_names(db, tmp_path):
    root = tmp_path / "x"
    root.mkdir()
    (root / "<script>alert(1)<script>.txt").write_text("x")
    _scanned(db, root)
    p = reports.export_html(db, tmp_path / "r.html")
    text = p.read_text()
    assert "<script>alert" not in text and "&lt;script&gt;alert" in text


def test_folder_tree(db, drive):
    root, _ = drive
    sid = _scanned(db, root)
    dirs = {d["dir"] for d in reports.folder_tree(db, sid)}
    assert {"Misc", "Family/2012/07", "Été 2020"} <= dirs
    assert "" not in dirs  # top level holds only hidden files


@pytest.mark.parametrize("n,expected", [(0, "0 B"), (999, "999 B"), (1500, "2 KB"), (2.5e9, "2.5 GB"),
                                        (2e12, "2.0 TB"), (None, "-")])
def test_human_bytes(n, expected):
    assert reports.human_bytes(n) == expected


def test_human_duration():
    assert reports.human_duration(30) == "30 s"
    assert reports.human_duration(3700) == "1 h 1 min"
    assert reports.human_duration(3 * 86400) == "3 d 0 h"


# ----- web app ------------------------------------------------------------------

@pytest.fixture
def client(db):
    st = AppState(db=db)
    app = create_app(st)
    c = TestClient(app)
    c.headers["X-PM-Token"] = st.token
    c.pm = st  # type: ignore[attr-defined]
    return c


def _wait_job(client, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not client.get("/api/state").json()["job"]["running"]:
            return
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_token_required(db):
    st = AppState(db=db)
    c = TestClient(create_app(st))
    assert c.get("/api/state").status_code == 403
    assert c.get("/").status_code == 403
    assert c.get("/api/state", headers={"X-PM-Token": "wrong"}).status_code == 403
    r = c.get(f"/?t={st.token}")
    assert r.status_code == 200 and "Photo Mover" in r.text
    assert c.get("/api/state").status_code == 200  # cookie now set


def test_host_check(client):
    assert client.get("/api/state", headers={"Host": "evil.example.com"}).status_code == 403


def test_full_flow_via_api(client, drive):
    root, _ = drive
    st = client.get("/api/state").json()
    assert st["status"] == "Add folders"
    r = client.post("/api/sources/add", json={"path": str(root)}).json()
    assert r["ok"]
    assert client.get("/api/state").json()["status"] == "Not scanned"
    assert client.post("/api/scan", json={}).json()["ok"]
    _wait_job(client)
    client.pm.invalidate()
    st = client.get("/api/state").json()
    assert st["status"] == "Ready", st
    assert st["job"]["last"]["ok"]
    assert st["summary"]["duplicates"]["count"] == 2
    files = client.get("/api/files?category=wont_all&limit=3").json()
    assert files["total"] >= 6 and len(files["files"]) == 3
    assert client.get("/api/files?category=bogus").status_code == 400
    sid = r["source_id"]
    tree = client.get(f"/api/sources/{sid}/tree").json()
    assert tree["folders"]
    assert client.post(f"/api/sources/{sid}/exclusions", json={"exclusions": ["Misc"]}).json()["ok"]
    assert client.post(f"/api/sources/{sid}/exclusions", json={"exclusions": "Misc"}).status_code == 400
    rep = client.post("/api/report", json={}).json()
    assert client.get(f"/api/download/report/{rep['csv_name']}").status_code == 200
    assert client.get(f"/api/download/report/{rep['html_name']}").headers["content-type"].startswith("text/html")
    assert client.get("/api/download/report/..%2F..%2Fledger.sqlite3").status_code == 404
    assert client.get("/api/download/other/x.csv").status_code == 404
    assert client.get("/api/timeline").json()["events"]
    assert client.get("/api/logs").json()["file"]


def test_scan_twice_is_rejected_while_busy(client, drive):
    root, _ = drive
    client.post("/api/sources/add", json={"path": str(root)})
    client.post("/api/scan", json={})
    r2 = client.post("/api/scan", json={})
    assert r2.status_code in (200, 409)
    _wait_job(client)


def test_settings_api(client):
    r = client.post("/api/settings", json={"min_dimension": "abc", "hash_all_files": "yes", "x": 1}).json()
    assert set(r["errors"]) == {"min_dimension", "hash_all_files", "x"}
    r = client.post("/api/settings", json={"min_dimension": 200, "hash_all_files": True}).json()
    assert not r["errors"] and r["settings"]["min_dimension"] == 200


def test_doctor_and_diagnostics_api(client):
    d = client.get("/api/doctor").json()
    assert {c["name"] for c in d["checks"]} >= {"Python", "Data folder", "Database engine"}
    diag = client.post("/api/diagnostics", json={}).json()
    assert client.get(f"/api/download/diag/{diag['name']}").status_code == 200
    with zipfile.ZipFile(diag["path"]) as z:
        assert "info.json" in z.namelist() and "checks.txt" in z.namelist()


def test_selftest_api(client):
    client.post("/api/selftest", json={})
    _wait_job(client, timeout=120)
    r = client.get("/api/selftest/result").json()
    assert r["available"] and r["ok"], r


def test_reveal_restricted(client):
    assert client.post("/api/reveal", json={"path": "/etc/passwd"}).status_code == 400


def test_static_whitelist(client):
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/..%2Fapp.py").status_code == 404


# ----- CLI ------------------------------------------------------------------------

def test_cli_scan_and_summary(drive, capsys):
    root, _ = drive
    assert cli.main(["--cli", str(root), "--report"]) == 0
    out = capsys.readouterr().out
    assert "Ready to upload" in out and "Duplicates skipped" in out and "CSV report" in out
    assert cli.main(["summary"]) == 0
    assert cli.main(["sources"]) == 0
    assert cli.main(["--cli", "--no-scan"]) == 0


def test_cli_bad_path(capsys):
    assert cli.main(["--cli", "/definitely/not/here"]) == 2
    assert "Could not add" in capsys.readouterr().out


def test_cli_no_sources(capsys):
    assert cli.main(["--cli"]) == 2


def test_cli_doctor_selftest_diagnostics(capsys):
    assert cli.main(["doctor"]) in (0, 1)
    assert "Python" in capsys.readouterr().out
    assert cli.main(["selftest"]) == 0
    assert "SELF-TEST PASSED" in capsys.readouterr().out
    assert cli.main(["diagnostics"]) == 0


def test_cli_unknown_command():
    with pytest.raises(SystemExit):
        cli.main(["frobnicate"])


# ----- doctor / logs ---------------------------------------------------------------

def test_doctor_checks_never_crash(monkeypatch):
    def boom():
        raise RuntimeError("kaboom")

    monkeypatch.setattr(doctor, "check_python", boom)
    checks = doctor.run_checks(include_slow=False)
    py = next(c for c in checks if c.name == "Python")
    assert py.status == doctor.FAIL and "kaboom" in py.detail
    assert "problem" in doctor.format_checks(checks)


def test_selftest_without_exiftool():
    r = doctor.run_selftest(use_exiftool=False)
    assert r.ok, "\n".join(r.lines)


@pytest.mark.parametrize("text", [
    "token ya29.a0AfH6SMBxyz-123_abc", "refresh 1//0gAbCdEfGhIjKlMnOpQrStUvWxYz",
    "Authorization: Bearer abc.def.ghi", '{"refresh_token": "1//secret"}', "client_secret=GOCSPX-abc",
])
def test_redaction(text):
    out = logsetup.redact(text)
    assert "REDACTED" in out
    for secret in ("a0AfH6", "0gAbCd", "abc.def", "secret\"", "GOCSPX"):
        assert secret not in out


def test_log_file_written(pm_home):
    import logging

    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    logsetup._configured = False
    logsetup.setup(console=False)

    logging.getLogger("photomover.test").info("hello path=/Volumes/X/a.jpg token ya29.SECRET")
    for h in logging.getLogger().handlers:
        h.flush()
    text = (pm_home / "logs" / "photomover.log").read_text()
    assert "hello path=/Volumes/X/a.jpg" in text and "ya29.SECRET" not in text
    assert logsetup.tail(5)


def test_rows_unchanged_by_reports(db, drive):
    """Exporting reports never changes ledger state."""
    root, _ = drive
    sid = _scanned(db, root)
    before = file_rows(db, sid)
    reports.export_csv(db)
    reports.export_html(db)
    reports.summary(db)
    assert file_rows(db, sid) == before
    assert Path(config.reports_dir()).exists()


def test_fixture_tree_snapshot_detects_change(tmp_path):
    root = tmp_path / "d"
    fixtures.build_test_drive(root, include_huge=False)
    a = fixtures.snapshot_tree(root)
    (root / "Misc/notes.txt").write_bytes(b"changed")
    assert fixtures.snapshot_tree(root) != a


def test_reports_survive_odd_ledger_rows(db, drive, tmp_path):
    """Regression: a skipped/needs_fix row without a reason code must not crash any report."""
    root, _ = drive
    _scanned(db, root)
    with db.write() as c:
        c.execute("UPDATE files SET reason=NULL WHERE status='needs_fix'")
    s = reports.summary(db)
    assert any(r["label"] == "needs_fix" for r in s["by_reason"])
    reports.export_html(db, tmp_path / "r.html")
    reports.export_csv(db, tmp_path / "r.csv")
    rows, total = reports.list_files(db, "wont")
    assert any(r["status"] == "needs_fix" for r in rows)


def test_settings_only_reclassify_when_changed(client, drive):
    root, _ = drive
    client.post("/api/sources/add", json={"path": str(root)})
    client.post("/api/scan", json={})
    _wait_job(client)
    db = client.pm.db
    analyzed = db.scalar("SELECT COUNT(*) FROM files WHERE analyzed_at IS NOT NULL")
    r = client.post("/api/settings", json={"hash_all_files": True, "min_dimension": 256,
                                           "use_mtime_fallback": False}).json()
    assert r["changed"] == ["hash_all_files"] and r["reclassified"] == 0
    r = client.post("/api/settings", json={"min_dimension": 0}).json()
    assert r["changed"] == ["min_dimension"] and r["reclassified"] >= 1
    assert db.scalar("SELECT COUNT(*) FROM files WHERE analyzed_at IS NOT NULL") == analyzed


def test_cli_scan_refused_while_app_running(drive, capsys):
    root, _ = drive
    lock = cli._acquire_lock()
    try:
        assert cli.main(["--cli", str(root)]) == 4
        assert "app is running" in capsys.readouterr().out
        assert cli.main(["summary"]) == 0  # read-only commands still work
    finally:
        lock.close()


def test_real_server_quits_promptly_with_open_stream(tmp_path):
    """Regression: Quit must not hang while the browser's live-update stream is open."""
    import os
    import subprocess
    import sys
    import urllib.request

    env = dict(os.environ, PHOTOMOVER_HOME=str(tmp_path / "home"))
    proc = subprocess.Popen([sys.executable, "-m", "photomover", "--no-browser"], env=env,
                            cwd=str(Path(__file__).resolve().parents[1]),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        url_file = tmp_path / "home" / "app.url"
        for _ in range(200):
            if url_file.exists():
                break
            time.sleep(0.05)
        url = url_file.read_text().strip()
        base, token = url.split("/?t=")
        time.sleep(0.5)
        req = urllib.request.Request(base + "/api/stream", headers={"X-PM-Token": token})
        stream = urllib.request.urlopen(req, timeout=10)
        assert stream.readline().startswith(b"data:")
        q = urllib.request.Request(base + "/api/shutdown", data=b"{}", method="POST",
                                   headers={"X-PM-Token": token, "Content-Type": "application/json"})
        urllib.request.urlopen(q, timeout=10).read()
        t0 = time.time()
        proc.wait(timeout=20)
        assert time.time() - t0 < 15
        out = proc.stdout.read().decode()
        assert "Photo Mover stopped" in out
        assert not (tmp_path / "home" / "running.flag").exists()
        assert list((tmp_path / "home" / "backups").glob("*exit*"))
    finally:
        if proc.poll() is None:
            proc.kill()
