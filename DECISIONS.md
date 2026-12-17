# Decisions made while building (for your review)

Milestone 1 decisions first; Milestones 2–5 are at the end.

You asked me to decide things myself overnight. Here's everything that goes beyond, or interprets, the spec.
Each one is easy to change.

## Limits (checked 2026-12-17)
- **Sources:** developers.google.com was blocked from the build machine. Limits were confirmed from the
  official Photos Library API discovery document (revision 2026-12-16) plus Google's docs via search.
  Sources are linked in `photomover/config.py`.
- **Photo maximum:** 200 MiB (209,715,200 bytes), the number Google's own error message cites.
- **Video maximum:** treated as 10,000,000,000 bytes (the stricter reading of "10 GB"). A borderline video gets
  split (fixable) rather than rejected mid-upload.
- **Minimum size:** 256 px is enforced only when dimensions are known, and only for photos. It's a setting (0 = off).
- **TIFF/BMP/ICO:** stay **ready**, with a "may fail" note. They are not skipped.

## Pre-flight behaviour
- **Duplicates:** only files that share an exact byte size with another file are fingerprinted. A cheap
  head+tail hash comes first, then a full BLAKE3 hash. This finds the same duplicates as hashing all 2 TB
  but reads far less. There's a setting to hash everything.
- **Duplicate keeper:** best date source (EXIF > filename > folder > mtime > none), then shortest path. A copy
  that is already uploaded always wins, so the same content is never uploaded twice.
- **Duplicates across drives:** matched across the whole ledger, including drives not plugged in right now.
  A pair whose two halves were scanned on different occasions is caught once each drive has been rescanned.
  Milestone 3 will re-check right before upload.
- **Dates:**
  - Order: EXIF/QuickTime → filename → folder.
  - "Date modified" is **off** by default; those files are listed as "No capture date" for you to decide.
  - Folder dates never come from a whole drive's name (e.g. a drive called "Backup 2019").
  - Year-only folder dates ("2012 Christmas" → 2012-01-01) are recorded with precision "year". **Before
    Milestone 4 writes dates into copies, you should decide** whether year-only guesses get written, or only
    reported.
- **Video dates:** QuickTime/ffprobe dates marked UTC are converted to the Mac's local time. That matches how
  phones and cameras store photo dates.
- **Changed after upload:** an uploaded file that later changes on the drive is **not** re-uploaded
  automatically. It's flagged "changed after upload" in the report.
- **Missing files:** files that disappear are only marked missing locally. Nothing is ever deleted anywhere.
  If a folder can't be read during a scan, its files are not marked missing.
- **Run of read errors:** 10 read errors in a row stops the scan with "check the cable" instead of marking
  hundreds of good files unreadable. Unreadable files are retried on every scan.

## Safety / robustness
- **Launcher location:** the launcher refuses to run from `/Volumes/...` (i.e. from an external drive), so
  nothing can ever be written to the photo drive.
- **Install location:** Python, packages, caches and the helper tool all go into `~/PhotoMover/`. Nothing is
  written into the app folder, and nothing touches system Python or Homebrew.
- **Single instance:** only one copy of the app runs. A terminal scan is refused while the app is open.
- **Ledger recovery:** a damaged ledger is set aside and the newest good backup is restored automatically.
  "Locked" or disk errors are *not* treated as damage.
- **Hourly backups:** skipped when nothing changed. 24 are kept, as the spec says. At 400k files a ledger is
  about 250 MB, so in the worst case backups use about 6 GB. Milestone 3 may compress them.

## Milestones 2–5

You said to continue without stopping between milestones, so these were decided without asking. None of them
contradicts the spec's hard rules; each can be changed in Settings or with a small code change.

**Google and quota**
- **Scopes:** `photoslibrary.appendonly` (upload), `photoslibrary.readonly.appcreateddata` (verify only what this
  app uploaded), `photoslibrary.edit.appcreateddata` (create albums and add items), plus `openid`/`email` to
  show which account is signed in, and the optional `drive.metadata.readonly` scope, used only to read free Google
  storage (Drive `about.storageQuota`). If it isn't granted, the storage check says "couldn't check" and nothing
  else changes.
- **Own request counter.** Every request (each upload, each 256 MB chunk, each batchCreate/batchGet, album
  creation) is counted in the ledger *before* it is sent, against 10,000/day (adjustable). 100 requests are kept in
  reserve so already-uploaded bytes can always be added to albums before the upload tokens expire. The day resets at
  midnight Pacific time, like Google's.
- **Resume never re-lists Google Photos** (spec). It comes from the ledger, plus an append-only journal
  (`~/PhotoMover/journal/uploads.jsonl`) that records every item Google created. If the ledger is ever restored from
  an hourly backup, the journal is replayed so files uploaded after that backup aren't sent again.
- **Ambiguous album-add.** If the app crashes or the network drops *while* Google is creating items, we can't know
  whether they were created. Without re-listing Google Photos (not allowed), the safe choice is to try again. Worst
  case: a duplicate photo, never a missing one. Such files are flagged "Possible duplicate in Google Photos" in the
  report so you can check them.
- **Albums:** one album per folder, named after the folder path below the source folder (e.g. "Family/2012
  Christmas"). The same folder name on two drives goes into the same album. Folders with more than 19,500 items
  (Google's limit is 20,000) become "Name (Part 1)", "Name (Part 2)". Settings → *No albums* turns this off.
- **Order:** photos first, small to large, then videos (spec). Sizes are grouped in bands (under 1 MB, 1–3 MB,
  3–8 MB, …) and within a band files of the same folder go together, so items are added to albums in full batches
  of 50 (each album-add costs one of the 10,000 daily requests whatever its size). Settings → *Folder by folder*
  changes this.
- **Account confirmation** is tied to the exact email. Signing in with a different account requires confirming
  again. A warning shows if the account isn't `@studentrelief.ca` (Settings → Account).

**Fixes**
- **Dates from file/folder names are written into a copy** (exiftool, in `~/PhotoMover/work`), the copy is
  uploaded, then deleted. Year-only or month-only dates (e.g. folder "2009") are written as 1 Jan 2009 12:00 (noon
  avoids time-zone shifts to the previous day). Turn off in Settings → Fixes.
- **Videos over 10 GB are split by default** (lossless, `ffmpeg -c copy`) into pieces of about 9.5 GB, named
  "… (Part 1 of 3)". Re-encode (HEVC, using the Mac's hardware encoder) or skip are the alternatives. One piece is
  made at a time; the work folder is capped at 40 GB and the Mac always keeps 15 GB free.
- **Pause** stops at the next safe point; a big video's upload pauses at the next chunk boundary (≤256 MB).

**Notifications and Mac**
- Mac notifications on finish, stalls, drive unplugged, daily limit, sign-in expired. Optional phone push via the
  free ntfy app; those messages never contain file names, paths or the account (ntfy topics aren't private).
- `caffeinate` keeps the Mac and disks awake while uploading. Changing the `disksleep` power setting is optional
  (asks for the Mac password) and is always put back afterwards.

**Testing**
- A fake Google Photos server (`photomover/fakeapi.py`) implements upload, resumable upload, batchCreate,
  batchGet, albums and OAuth, and can inject failures: 429/500/503, hangs, dropped connections, lost replies,
  daily-limit errors, expired sign-in, Photos turned off. The uploader is tested against all of them, plus crash
  recovery, unplugging the drive, losing the network and changed files. The in-app self-test runs a small upload
  against the same fake server, so it also works on the Mac without touching the real account.
- **Not tested:** the real Google API, a real Mac (Keychain prompts, caffeinate, diskutil, notifications). That's why
  README has a "first real run" with a small folder.


## Fixed after the independent review (Milestones 2–5)

A separate review of the code found these; all are fixed and have tests:
- **Work folder could delete files** if set to a folder that holds other files (e.g. `~/PhotoMover`, `/Volumes`, or
  `/volumes/...` typed in lower case). Now a custom work folder always gets its own `PhotoMover-work` subfolder,
  external drives are refused whatever the letter case, and cleanup only deletes files Photo Mover named itself,
  in its own two subfolders, never following links.
- **An album deleted in Google Photos during the run** made adding items fail forever (and use up the daily quota).
  Now the album is created again; a batch Google keeps rejecting is counted per file and ends as "failed" with the
  reason; repeated failures pause with "Needs attention" instead of retrying endlessly.
- **Album-adds were sent in small batches** (about 2 items per call instead of up to 50), wasting a third or more of
  the daily quota. Now they are collected per album (see "Order" above). Uploads also keep back enough of the daily
  quota to add everything already uploaded.
- **Logs:** some libraries logged OAuth codes and upload session URLs at debug level. They are now silenced and the
  redaction filter covers more patterns.
- Terminal `upload`/`verify` now make hourly backups; Stop no longer cuts an album-add mid-way; Google's per-minute
  rate limit slows down instead of counting as a failed try; the Keychain is read once per sign-in (a Keychain prompt
  can't stall uploads); the self-test can't run during an upload.

**Open questions (need a real upload to settle):**
- Google's upload guide now lists **20 GB** as the maximum video size; the app still splits videos over **10 GB** (the
  limit given in the spec). Splitting is lossless, so this is safe, just more pieces than needed. After one real test
  with an 11–19 GB video, `MAX_VIDEO_BYTES` in `photomover/config.py` can be raised.
- Big videos are uploaded in 256 MB pieces, and the app counts each piece as one request. If Google doesn't count
  them, the app stops each day slightly early. Settings → *chunk size* is not exposed in the UI; `chunk_mb` can be
  raised if needed.
