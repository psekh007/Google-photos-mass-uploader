"""Build "Photo Mover.app" (unsigned) into dist/Photo-Mover-mac.zip. Runs on Linux or macOS.

The app is a small start program (Contents/MacOS/PhotoMover, a shell script) plus this project
in Contents/Resources/app. Nothing is compiled: on first start it installs its private Python and
packages into ~/PhotoMover, exactly like "Photo Mover.command".
"""

from __future__ import annotations

import plistlib
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP_NAME = "Photo Mover.app"
PROJECT_FILES = ["pyproject.toml", "uv.lock", "VERSION", "Photo Mover.command", "README.md", "SETUP.md",
                 "INSTALL-MAC.md"]


def version() -> str:
    try:
        out = subprocess.run(["git", "describe", "--always", "--dirty"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.strip()
        return out or "dev"
    except (OSError, subprocess.CalledProcessError):
        return (ROOT / "VERSION").read_text().split()[0]


def make_icon(dest_png: Path) -> Image.Image:  # noqa: F821
    from PIL import Image, ImageDraw

    n = 1024
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    grad = Image.new("RGBA", (n, n))
    px = grad.load()
    for y in range(n):
        for x in range(n):
            t = (x + y) / (2 * n)
            px[x, y] = (int(61 + (139 - 61) * t), int(123 + (92 - 123) * t), int(255 + (246 - 255) * t), 255)
    mask = Image.new("L", (n, n), 0)
    ImageDraw.Draw(mask).rounded_rectangle([90, 90, n - 90, n - 90], radius=190, fill=255)
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)
    white = (255, 255, 255, 255)
    # cloud
    d.ellipse([250, 400, 530, 680], fill=white)
    d.ellipse([400, 300, 720, 620], fill=white)
    d.ellipse([560, 430, 790, 660], fill=white)
    d.rounded_rectangle([300, 520, 760, 690], radius=80, fill=white)
    # arrow up
    blue = (92, 108, 250, 255)
    d.polygon([(512, 395), (410, 515), (470, 515), (470, 640), (554, 640), (554, 515), (614, 515)], fill=blue)
    img.save(dest_png)
    return img


def _zip(stage: Path, out: Path, extra: dict[str, tuple[str, int]], folder: str = "") -> None:
    """Zip the staged app (keeping the executable bits) plus extra text files."""
    pre = folder + "/" if folder else ""
    out.unlink(missing_ok=True)
    now = time.localtime()[:6]  # not 1980: Finder sorts by date, and a 1980 app hides at the bottom
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        if folder:
            zi = zipfile.ZipInfo(pre, now)
            zi.external_attr = (0o40755 << 16) | 0x10
            z.writestr(zi, b"")
        for p in sorted(stage.rglob("*")):
            rel = pre + p.relative_to(stage).as_posix()
            if p.is_dir():
                zi = zipfile.ZipInfo(rel + "/", now)
                zi.external_attr = (0o40755 << 16) | 0x10
                z.writestr(zi, b"")
                continue
            zi = zipfile.ZipInfo(rel, now)
            mode = 0o755 if (p.stat().st_mode & 0o111) else 0o644
            zi.external_attr = (0o100000 | mode) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, p.read_bytes())
        for name, (text, mode) in extra.items():
            zi = zipfile.ZipInfo(pre + name, now)
            zi.external_attr = (0o100000 | mode) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, text)


def build() -> Path:
    DIST.mkdir(exist_ok=True)
    stage = DIST / "stage"
    shutil.rmtree(stage, ignore_errors=True)
    app = stage / APP_NAME
    res = app / "Contents" / "Resources"
    proj = res / "app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    proj.mkdir(parents=True)
    ver = version()
    for f in PROJECT_FILES:
        if (ROOT / f).exists():
            shutil.copy2(ROOT / f, proj / f)
    (proj / "VERSION").write_text(ver + "\n")
    shutil.copytree(ROOT / "photomover", proj / "photomover",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    exe = app / "Contents" / "MacOS" / "PhotoMover"
    native = ROOT / "macapp" / "bin" / "PhotoMover"
    if native.exists():
        # Native start program (universal Mach-O, from macapp/launcher.c) that runs the script:
        # no Rosetta needed on Apple Silicon, and a plain message if the script can't be read.
        shutil.copy2(native, exe)
        exe.chmod(0o755)
        shutil.copy2(ROOT / "macapp" / "PhotoMover", res / "start.sh")
    else:
        shutil.copy2(ROOT / "macapp" / "PhotoMover", exe)
    icon = make_icon(proj / "photomover" / "static" / "icon.png")
    icon.save(res / "AppIcon.icns", sizes=[(16, 16), (32, 32), (64, 64), (128, 128), (256, 256), (512, 512),
                                           (1024, 1024)])
    info = {
        "CFBundleName": "Photo Mover",
        "CFBundleDisplayName": "Photo Mover",
        "CFBundleIdentifier": "app.photomover.PhotoMover",
        "CFBundleExecutable": "PhotoMover",
        "CFBundleIconFile": "AppIcon",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": ver,
        "LSMinimumSystemVersion": "11.0",
        # The start program only starts things; the window (a separate process) has the Dock icon.
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "NSRemovableVolumesUsageDescription": "Photo Mover reads your photos from the external drive "
                                              "(it never changes anything on it).",
        "NSAppleEventsUsageDescription": "Photo Mover shows a folder chooser and notifications.",
    }
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
    out = DIST / "Photo-Mover-mac.zip"
    guide = (ROOT / "INSTALL-MAC.md").read_text() if (ROOT / "INSTALL-MAC.md").exists() else ""
    _zip(stage, out, {
        "READ ME FIRST.txt": (guide, 0o644),
        # Also inside the app (Connect Google Photos screen); here so it can be read before installing.
        "How to set up Google.html": ((ROOT / "photomover" / "static" / "google-setup.html").read_text(), 0o644),
    })
    # The one-click test kit for a helper with a Mac (no photos, drive or Google account needed).
    kit = DIST / "Photo-Mover-Mac-test-kit.zip"
    _zip(stage, kit, {
        "Run Mac Test.command": ((ROOT / "macapp" / "Run Mac Test.command").read_text(), 0o755),
        "READ ME - Mac test.txt": ((ROOT / "macapp" / "MAC-TEST-README.txt").read_text(), 0o644),
    }, folder="Photo Mover Mac test")
    print(f"Built {kit} ({kit.stat().st_size // 1024} KB)")
    print(f"Built {out} ({out.stat().st_size // 1024} KB), version {ver}")
    return out


if __name__ == "__main__":
    sys.exit(0 if build() else 1)
