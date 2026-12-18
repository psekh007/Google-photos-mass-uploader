# Photo Mover

Moves ~2 TB of photos and videos from an external drive into Google Photos, reliably:
pause/stop/resume, a crash-proof local progress ledger, pre-flight checks and a simple UI.

**Status: all 5 milestones are built.** Scanning and pre-flight checks, Google sign-in and a dry run,
the uploader (pause/stop/resume, retries, daily-limit handling), fixes (dates written into copies,
videos over 10 GB split or shrunk), verification, notifications and built-in troubleshooting.
It has been tested end to end against a built-in fake Google Photos server, but **not yet against the
real Google account** and **not on a real Mac**. Do the "first real run" steps below before the big upload.

Photo Mover **never changes anything on your drive** and **never deletes anything from Google Photos**. It only reads. Everything it writes goes into
`~/PhotoMover/` on the Mac's own disk: its database, logs and reports, plus the Python it installs for
itself. The app folder is never written to, and the launcher refuses to run from an external drive, so
your photo drive can't be written to by accident.

> One technical footnote: like any program that reads files, macOS may update a file's hidden
> "last accessed" time on the drive when Photo Mover reads it. Contents, names and "modified" dates
> are never touched. If you want the drive strictly read-only, run `diskutil info /Volumes/YourDrive`
> to find its "Device Node" (e.g. `/dev/disk4s1`), then
> `diskutil unmount /Volumes/YourDrive && diskutil mount readOnly /dev/disk4s1`.

---

## The Mac app (recommended)
**Photo Mover.app** (from `Photo-Mover-mac.zip`, built by `macapp/build_app.py` and by GitHub Actions
on every change) is the easiest way: drag it to Applications and open it. See
[INSTALL-MAC.md](INSTALL-MAC.md), including the one-time "Open Anyway" step. It has its own window,
no Terminal. Closing the window never stops an upload; only Quit inside Photo Mover does. After a
power cut or restart it continues by itself.

## Run it on a Mac (first time)

1. Copy the whole `photo-mover` folder into your home folder, so it is `~/photo-mover`
   (in Finder: **Go → Home**, or ⇧⌘H, then drag the folder there). Avoid `Downloads`, `Desktop` and
   `Documents`: macOS asks extra permission questions there. If the folder came from GitHub's
   "Download ZIP" it is called something like `Google-photos-mass-uploader-main`: rename it to
   `photo-mover`.
2. Plug in the external drive.
3. In Finder, **double-click `Photo Mover.command`**.
   - If macOS says it *"cannot be opened"* / *"Apple could not verify…"* (this happens with files
     downloaded from the internet, because the app isn't signed by an Apple developer account):
     - **macOS 15 Sequoia or newer:** click **Done**, open **System Settings → Privacy & Security**,
       scroll down to the message about "Photo Mover.command" and click **Open Anyway**. Then
       double-click again and confirm.
     - **macOS 14 or older:** right-click (or Control-click) the file → **Open** → **Open**.
     - You do this once for each `.command` file (so once more for `Check Setup.command`).
   - **The fallback that always works:** open **Terminal** (Applications → Utilities), type `bash `
     (with a space), drag the `Photo Mover.command` file into the Terminal window, and press Return.
     Use this too if double-clicking opens a text editor or says *"you do not have appropriate access
     privileges"* (some zip and cloud-sync tools drop the "executable" setting).
4. The first run downloads a helper and Python (~1–2 minutes, needs internet). After that it starts in seconds.
5. Your browser opens Photo Mover. **Keep the Terminal window open** while it works.
6. If macOS asks *"Terminal would like to access files on a removable volume"*, click **Allow**.

### Simple view (what most people use)
Photo Mover opens in a **simple view**: one card that always shows the one next step, with a big
button for it: *Choose key file → Sign in with Google → Yes, use this account → Choose folder… →
Start moving photos → Check everything → All done!* A ring shows how far along it is. Nothing else
needs to be understood or changed.

**Start moving while still looking** (switch on the "Look through your photos" card, off by default):
photos start going to Google Photos a few minutes in, instead of after the whole drive has been looked
through. Useful for a big drive of mostly photos, where looking through everything takes hours (about
20 files a second). The end result is the same: photos that share their exact size with another file
(the only ones that can be duplicates) wait for the duplicate check at the end, so nothing is sent twice.
Tip for a demonstration: start with one subfolder.

**Detailed view** (button at the top right) shows everything below: reports of every file, albums,
settings, the timeline and diagnostics. The app remembers which view was used last.

### Then (detailed view)
1. **Google account** (once): follow **How to set up Google** (button on the first screen; also [SETUP.md](SETUP.md)) to make the Google key file (about 15 minutes),
   add it, click *Sign in with Google*, then tick the box and *Confirm* the account. macOS may ask whether
   Python can use the Keychain: click **Always Allow**. *Test connection* checks everything.
2. **Sources** → *Choose folders…* (or type a path like `/Volumes/MyDrive/Photos`).
3. **Overview** → *Scan drive*. Totals appear quickly; reading photo details and checking for
   duplicates continues in the background. You can stop at any time; the next scan picks up where it left off.
4. **Pre-flight report** shows every file that won't upload, and why. Use *Export* for CSV/HTML.
   **Sources → Choose subfolders** to untick folders you don't want, then *Scan drive* again.
5. **Plan & checklist** → *Run dry run*: albums, number of Google requests, how many days it takes,
   Google storage, plus a checklist (charger, Wi-Fi, disk space, tools).
6. *Start upload*. You can close the browser tab; keep the Terminal window open. *Pause*, *Stop* and
   *Continue* are safe at any time, as are unplugging the drive, losing Wi-Fi, the Mac sleeping or a crash:
   it picks up where it left off without uploading anything twice.
7. When it finishes, click **Verify in Google Photos**. A green banner means every file is confirmed in
   Google Photos. If anything failed, the red banner lists why and has a *Retry these* button.

### How long it takes
Google allows **10,000 requests per day** per Google Cloud project. Each photo costs about one request
(big videos one per 256 MB), plus one per 50 items to add them to albums. So roughly **9,000–9,500 files a
day**: 150,000 files take about 16–17 days, 400,000 about 6 weeks, whatever the internet speed. When the daily
limit is reached Photo Mover waits and continues by itself after midnight Pacific time (3 am in Toronto /
Eastern time). You can ask Google for a higher limit (How to set up Google, step 6); if it's granted, enter it under
Settings → Speed → *Google requests per day*.

### First real run (strongly recommended)
Before the 2 TB upload, try it with one small folder:
1. Sources → add a folder with ~20 photos and a video. Scan, dry run, upload, verify.
2. Open <https://photos.google.com> with the same account: check the album, the dates of photos whose date came
   from a file/folder name, and that the video plays.
3. Then add the real folders (remove the test folder or keep it: already uploaded files are never sent again).

### Helper tools (installed automatically)
Nothing has to be installed by hand. The first time `Photo Mover.command` starts (with internet), it
downloads and checks everything it needs into `~/PhotoMover` (no password asked):

* Python and its packages,
* **exiftool** 13.69 (full RAW/video support, writes dates into copies),
* **ffmpeg** 9.1 (only used to split videos over 10 GB).

Each download is checked against a fixed fingerprint (SHA-256) before use. If a download fails (no
internet), Photo Mover still opens and simply tries again the next time it starts. If you already have
exiftool or ffmpeg from Homebrew, those are used instead.

---

### Libraries that are partly in Google Photos already
Files are uploaded **unchanged** by default (Settings → Fixes → Missing dates → *Upload as is*). Google
recognizes a file it already has and keeps its copy: it is sent again, but no storage is used twice, and
*Check everything* reports how many were already there (run it any time, also after stopping partway,
for an early look).

*Write the date into a copy* (opt-in) gives photos whose date came only from the file or folder name a
proper date, but the copy is a new file: if the photo was already in Google Photos, you then have both.
If that happened, Settings → Fixes → *Undo date fixes* → **Gather them in one album** puts every
date-fixed copy Photo Mover uploaded into the album "Photo Mover - date-fixed copies". Open it in
Google Photos, select all, and move them to the bin (these copies are new files, so this doesn't touch
your earlier photos). Photo Mover itself never deletes anything. The CSV report also lists every
uploaded file with its Google Photos link.

### Undoing a test upload
To remove a test from Google Photos, open the album in Google Photos and delete the **album** (the photos
stay in the library), or remove photos one by one *only* if you're sure they were new. Don't select all
photos in the album and move them to the bin: if a photo was already in your Google Photos before
(for example from a phone backup), Google reuses that same photo, and binning it from the album bins
your original too. On the "All done" screen Photo Mover says how many were already there.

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
| "Daily limit" | Normal: Google's 10,000 requests/day. It continues by itself after midnight Pacific. Leave it running. |
| "Sign in again" | Google account screen → *Sign in again*. The upload continues where it was. |
| "Google refused the upload" / "Needs attention" | Google account → *Test connection* says which step of How to set up Google to redo (API not enabled, Photos turned off for the account…). |
| Keychain keeps asking for a password | Click **Always Allow** (not *Allow*). |
| "Waiting for disk space" | Free space on the Mac (it needs room for temporary copies), or lower Settings → Fixes → work folder size. |
| Red "Not finished" banner after the upload | *Retry these*, then *Continue upload*, then *Verify* again. The report's "Upload failed" category lists each file and the reason. |

Inside the app, **Help & diagnostics** has the same checks, the self-test, the log viewer and a
*Create diagnostics file* button. The diagnostics file contains logs and settings only, never
passwords, tokens or photo contents. File, folder and album names are replaced by codes such as
`<file:3fa9c2d1.jpg>`, so it is safe to send. Each code stays the same throughout one file, so a
support person can still follow a single photo through the log. If the helper really needs the
names, run `./Photo\ Mover.command diagnostics --with-names`.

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

# Google (normally done in the app)
./Photo\ Mover.command setup-client ~/Downloads/client_secret_XXXX.json
./Photo\ Mover.command signin | signout | account
./Photo\ Mover.command plan                     # dry run
./Photo\ Mover.command upload                   # upload in this window; Ctrl+C stops safely
./Photo\ Mover.command verify | retry
```
The Terminal commands and the app can't run at the same time (they share the progress database); quit the app first.

---

## What the pre-flight check decides

| Result | Meaning |
|---|---|
| **ready** | Will upload. It may carry notes: date taken from file/folder name (written into a copy before upload only if you turn that on), no date found, TIFF/BMP may fail, Live Photo pair, has an .AAE/.XMP sidecar. |
| **duplicate** | Byte-identical to another file on the drive(s). Only one copy is uploaded. The kept copy is the one with the best date information, then the shortest path. |
| **needs_fix** | Video over 10 GB (listed as "will be split", not as "won't upload"). During the upload it is split losslessly into pieces under 10 GB ("Part 1 of 3"…) or, if you choose, re-encoded smaller. *Fix big videos…* on the Overview chooses. The original is never changed. While other files upload, the next pieces are already being split (at most 2 waiting on disk, within the work-folder and free-space limits), so a big video starts uploading as soon as its turn comes. |
| **skipped** | Photo over 200 MB or 200 MP, smaller than 256×256, unsupported type (PSD, WebM…), empty, unreadable, sidecar file, or not a photo/video. |

Google limits (checked 2026-12-17 against the Photos Library API discovery document and Google's
docs) are in [`photomover/config.py`](photomover/config.py) with source links.

**How duplicates are found quickly:** only files that share an exact size with another file are
fingerprinted. That's a cheap head/tail check first, then a full BLAKE3 hash only if that matches too.
It finds exactly the same duplicates as hashing everything, but reads a small fraction of the 2 TB.
(Settings → "Fingerprint every file" turns full hashing on.)

---

## Testing on a Windows PC (developers/testers only)
The app is for macOS, but it runs in a test mode inside WSL (Linux on Windows). Notes from real tests:

* In an administrator PowerShell: `wsl --install`, then restart. After the restart Ubuntu may **not**
  open by itself: open **Ubuntu** from the Start menu once (that finishes the install) and create a user.
* Ubuntu may not have `unzip`: `python3 -m zipfile -e photo-mover.zip .` works without it.
* Start: `cd photo-mover && bash "Photo Mover.command"`. The window says "Windows test mode", the
  Windows browser opens, and *Choose folder…* opens the Windows folder window (`C:\...` paths can also be
  typed or pasted). The Google sign-in is kept in memory only, so sign in again after each restart.
* Folders synced by Phone Link or OneDrive can hold online-only placeholders that can't be read
  ("The cloud file provider is not running"). Use folders with real local copies.
* ffmpeg is not installed automatically on Linux. To test videos over 10 GB: `sudo apt install -y ffmpeg`.
* Never attach the Google client file (`client_secret….json`) to a chat. It holds a secret. Pick it
  in the app instead.

## For developers

```
uv sync                  # install (Python 3.12+, managed by uv)
uv run pytest            # ~390 tests, incl. end-to-end uploads against the fake Google server
uv run ruff check .
uv run python -m photomover --no-browser
```

Layout: `photomover/` with `app.py` (FastAPI and the local-only token guard), `scanner.py` (scan →
analyze → hash → finalize pipeline), `preflight.py` and `dates.py` (pure rules), `db.py` (ledger,
state machine, backups, crash recovery), `media.py` (exiftool batch, Pillow, built-in QuickTime
parser, ffprobe), `mac.py` (Volume UUID, permissions, caffeinate, folder picker), `reports.py`,
`doctor.py` (checks, self-test, diagnostics), `fixtures.py` (generated test drive) and `static/`
(UI, no build step). Milestones 2–5: `auth.py` (OAuth loopback flow, Keychain), `photos_api.py`
(Library API client), `quota.py` (own request counter, resets at midnight Pacific), `planner.py`
(albums, estimates, dry run), `uploader.py` (the engine), `fixers.py` (exiftool date copies, ffmpeg
split/re-encode), `verify.py`, `journal.py` (append-only record of created items), `notify.py`,
`checklist.py`, and `fakeapi.py` (a fake Google server with fault injection, used by the tests and the
self-test; `PHOTOMOVER_FAKE_GOOGLE=<url>` points the app at it).

Data lives in `~/PhotoMover/` (override with `PHOTOMOVER_HOME`): `ledger.sqlite3` (WAL,
`synchronous=FULL`), `backups/` (hourly + on exit, last 24 kept), `logs/`, `reports/`, `diagnostics/`,
`journal/uploads.jsonl`, `work/` (temporary copies, deleted after each upload), `client_secret.json`.
The Google refresh token is only in the macOS Keychain (service "Photo Mover (Google)").
