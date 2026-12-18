"""File and folder names are hidden in the diagnostics bundle by default."""

import zipfile

from photomover import config, doctor
from photomover.privacy import NameRedactor


def _seed(db):
    with db.write() as c:
        c.execute("INSERT INTO sources(id, volume_uuid, volume_name_at_add, root_relpath, added_at) "
                  "VALUES (1, 'u', 'Grandma Drive', 'Family Archive', '2026-01-01')")
        for i, rel in enumerate(["Smith Wedding 2004/IMG 0001.JPG", "Smith Wedding 2004/clip.mov",
                                 "Trip/Paris night.heic"], start=1):
            c.execute("INSERT INTO files(id, source_id, relpath, dir_relpath, size, mtime, media_kind, ext, "
                      "status, first_seen_at) VALUES (?, 1, ?, ?, 10, 0, 'photo', '.jpg', 'ready', 'x')",
                      (i, rel, rel.rsplit("/", 1)[0]))
        c.execute("INSERT INTO albums(id, title) VALUES (1, 'Smith Wedding 2004')")


def test_names_become_stable_codes(db):
    _seed(db)
    r = NameRedactor(db)
    text = ("Attempt 2/8 failed for Smith Wedding 2004/IMG 0001.JPG: timeout\n"
            "video_fix: Smith Wedding 2004/clip.mov: splitting into 2 pieces\n"
            "uploading Paris night.heic (3 MB) and 'unknown_name.jpg'\n"
            "Created album 'Smith Wedding 2004' on Grandma Drive, 30 items, 4 errors")
    out = r.redact(text)
    for secret in ("Smith", "Wedding", "IMG 0001", "clip", "Paris", "unknown_name", "Grandma"):
        assert secret not in out, (secret, out)
    assert "Attempt 2/8 failed for <file:" in out and ".jpg>: timeout" in out
    assert "30 items, 4 errors" in out and ".mov>: splitting into 2 pieces" in out
    # The same name gets the same code everywhere; another install uses another salt.
    assert r.redact("x Smith Wedding 2004/clip.mov") == r.redact("x Smith Wedding 2004/clip.mov")


def test_bundle_hides_names_unless_asked(db):
    _seed(db)
    config.logs_dir().mkdir(parents=True, exist_ok=True)
    (config.logs_dir() / "photomover.log").write_text("Attempt 1/8 failed for Trip/Paris night.heic\n")
    db.event("video_fix", "Smith Wedding 2004/clip.mov: splitting into 2 pieces")
    z = zipfile.ZipFile(doctor.diagnostics_bundle(db))
    allt = "".join(z.read(n).decode() for n in z.namelist())
    assert "Paris" not in allt and "Smith" not in allt and "Grandma" not in allt
    z = zipfile.ZipFile(doctor.diagnostics_bundle(db, include_names=True))
    assert "Paris night.heic" in "".join(z.read(n).decode() for n in z.namelist())
