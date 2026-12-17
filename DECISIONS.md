# Decisions made during Milestone 1 (for your review)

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

## Not in Milestone 1 (on purpose)
- No Google sign-in or quota check yet (Milestone 2, together with the Google setup guide).
- No album planning yet (Milestone 2). Album names will come from folder paths.
- The "Fix big videos" button is visible but disabled (Milestone 4).
