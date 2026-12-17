# Photo Mover

Moves ~2 TB of photos and videos from an external drive into Google Photos, reliably:
pause/stop/resume, a crash-proof local progress ledger, pre-flight checks and a simple UI.

**Status: Milestone 1 of 5 is complete.** That covers scanning, pre-flight checks, duplicate
detection, dates, reports, the UI, the CLI and the built-in troubleshooting. Nothing talks to
Google yet: sign-in and the dry run come in Milestone 2, and uploading in Milestone 3.

Photo Mover **never changes anything on your drive**. It only reads. Everything it writes goes into
`~/PhotoMover/` on the Mac's own disk: its database, logs and reports, plus the Python it installs for
itself. The app folder is never written to, and the launcher refuses to run from an external drive, so
your photo drive can't be written to by accident.

> One technical footnote: like any program that reads files, macOS may update a file's hidden
> "last accessed" time on the drive when Photo Mover reads it. Contents, names and "modified" dates
> are never touched. If you want the drive strictly read-only, run `diskutil info /Volumes/YourDrive`
> to find its "Device Node" (e.g. `/dev/disk4s1`), then
> `diskutil unmount /Volumes/YourDrive && diskutil mount readOnly /dev/disk4s1`.

---

## Run it on a Mac (first time)

1. Copy the whole `photo-mover` folder somewhere in your home folder, e.g. `~/photo-mover`.
   (Avoid `Downloads` or `Desktop`: macOS asks extra permission questions there.)
2. Plug in the external drive.
3. In Finder, **double-click `Photo Mover.command`**.
   - If macOS says it *"cannot be opened"* / *"Apple could not verify…"* (this happens with files
     downloaded from the internet, because the app isn't signed by an Apple developer account):
     - **macOS 15 Sequoia or newer:** click **Done**, open **System Settings → Privacy & Security**,
       scroll down to the message about "Photo Mover.command" and click **Open Anyway**. Then
       double-click again and confirm.
     - **macOS 14 or older:** right-click (or Control-click) the file → **Open** → **Open**.
     - You only do this once.
   - **The fallback that always works:** open **Terminal** (Applications → Utilities), type `bash `
     (with a space), drag the `Photo Mover.command` file into the Terminal window, and press Return.
     Use this too if double-clicking opens a text editor or says *"you do not have appropriate access
     privileges"* (some zip and cloud-sync tools drop the "executable" setting).
4. The first run downloads a helper and Python (~1–2 minutes, needs internet). After that it starts in seconds.
5. Your browser opens Photo Mover. **Keep the Terminal window open** while it works.
6. If macOS asks *"Terminal would like to access files on a removable volume"*, click **Allow**.

### Then
1. **Sources** → *Choose folders…* (or type a path like `/Volumes/MyDrive/Photos`).
2. **Overview** → *Scan drive*. Totals appear quickly; reading photo details and checking for
   duplicates continues in the background. You can stop at any time; the next scan picks up where it left off.
3. **Pre-flight report** shows every file that won't upload, and why. Use *Export* for CSV/HTML.
4. **Sources → Choose subfolders** to untick folders you don't want, then *Scan drive* again.

### Optional (recommended) tools
Photo Mover works without these, but they give full RAW/video support (and are needed later to split
videos over 10 GB):

1. Install Homebrew from <https://brew.sh> (copy the one-line command into Terminal).
2. Run: `brew install exiftool ffmpeg`

---

## If something goes wrong

| Problem | What to do |
|---|---|
| Anything at all | Double-click **`Check Setup.command`**. It checks everything, runs a self-test and makes a diagnostics file. |
| "macOS is blocking access to this drive" | System Settings → Privacy & Security → **Files and Folders** → Terminal → turn on **Removable Volumes**. If Terminal isn't listed, add it under **Full Disk Access**. Quit Terminal (⌘Q) and start again. |
| "Drive not connected" | Plug the drive in. It's recognized by its Volume UUID, so renaming it or using a different USB port is fine. |
| Browser didn't open | Copy the link printed in the Terminal window into your browser. |
| "This page needs the link printed in the Terminal window" | Use the exact link from Terminal: it contains a security code. |
| "Photo Mover is already running" | It is open in another Terminal window; the launcher opens that one in your browser. |
| Scan was interrupted (unplugged, Mac slept, crash) | Just start again. Progress is saved in a crash-proof database. |
| Many "unreadable" files | The drive may be failing. Copy it to another drive before going further. |

Inside the app, **Help & diagnostics** has the same checks, the self-test, the log viewer and a
*Create diagnostics file* button. The diagnostics file contains logs, settings and file paths only,
never passwords, tokens or photo contents.

Logs: `~/PhotoMover/logs/photomover.log` (and `launcher.log` for the first-run setup).

---

## Terminal commands

Run these from the `photo-mover` folder in Terminal (`cd ~/photo-mover` first):

```
./Photo\ Mover.command                          # start the app (same as double-click)
./Photo\ Mover.command doctor                   # check the setup
./Photo\ Mover.command selftest                 # run the scanner on generated test photos
./Photo\ Mover.command --cli /Volumes/Drive/Photos   # add a folder, scan, print the summary
./Photo\ Mover.command --cli --report           # rescan all folders and write CSV/HTML reports
./Photo\ Mover.command summary | report | sources | diagnostics
```

---

## What the pre-flight check decides

| Result | Meaning |
|---|---|
| **ready** | Will upload. It may carry notes: date taken from file/folder name (fixed in a copy before upload), no date found, TIFF/BMP may fail, Live Photo pair, has an .AAE/.XMP sidecar. |
| **duplicate** | Byte-identical to another file on the drive(s). Only one copy is uploaded. The kept copy is the one with the best date information, then the shortest path. |
| **needs_fix** | Video over 10 GB. Milestone 4 splits it losslessly or re-encodes it. |
| **skipped** | Photo over 200 MB or 200 MP, smaller than 256×256, unsupported type (PSD, WebM…), empty, unreadable, sidecar file, or not a photo/video. |

Google limits (checked 2026-12-17 against the Photos Library API discovery document and Google's
docs) are in [`photomover/config.py`](photomover/config.py) with source links.

**How duplicates are found quickly:** only files that share an exact size with another file are
fingerprinted. That's a cheap head/tail check first, then a full BLAKE3 hash only if that matches too.
It finds exactly the same duplicates as hashing everything, but reads a small fraction of the 2 TB.
(Settings → "Fingerprint every file" turns full hashing on.)

---

## For developers

```
uv sync                  # install (Python 3.12+, managed by uv)
uv run pytest            # 250+ tests; exiftool/ffprobe tests run if installed
uv run ruff check .
uv run python -m photomover --no-browser
```

Layout: `photomover/` with `app.py` (FastAPI and the local-only token guard), `scanner.py` (scan →
analyze → hash → finalize pipeline), `preflight.py` and `dates.py` (pure rules), `db.py` (ledger,
state machine, backups, crash recovery), `media.py` (exiftool batch, Pillow, built-in QuickTime
parser, ffprobe), `mac.py` (Volume UUID, permissions, caffeinate, folder picker), `reports.py`,
`doctor.py` (checks, self-test, diagnostics), `fixtures.py` (generated test drive) and `static/`
(UI, no build step).

Data lives in `~/PhotoMover/` (override with `PHOTOMOVER_HOME`): `ledger.sqlite3` (WAL,
`synchronous=FULL`), `backups/` (hourly + on exit, last 24 kept), `logs/`, `reports/`, `diagnostics/`.
