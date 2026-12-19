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


## Fixed after the second review (four reviewers: Google fidelity, fresh Mac, chaos, scale & messy data)

This time the fake Google was made to behave like the real one in awkward ways, and the app was run against
400,000-file ledgers, a 120,000-file drive and a drive of deliberately broken file names.

**Google behaviour the fake now copies (and the app handles):**
- **Outages:** if Google fails for many files at once (5 errors on 2+ files in 10 minutes), the app pauses
  ("Google having problems", 1 → 15 min) instead of using up every file's tries. Album-adds do the same.
- **Google storage full** (whole request or per item): pauses with "Google storage full", no file is marked failed.
- **Missing permission** (a box not ticked at sign-in): "Sign in again and tick every box".
- **Identical photos:** Google gives both the same item; Verify asked for that id twice, which Google refuses.
  Fixed. Items Google matched to a copy already in the library (that this app may not read back) count as verified,
  with the note "Google matched an existing copy".
- **Album deleted** in Google Photos (Google answers 400, 403 or 404): the app asks Google whether the album
  still exists before making a new one, so it is recreated exactly once.
- **One bad item in a batch of 50:** Google may reject the whole batch. The batch is split in halves with the same
  upload tokens (no re-upload) until the bad item is alone; only it fails.
- 429 without a Retry-After header: waits at least 30 s, doubling. Error details from Google are kept in messages.
- Unknown file types are no longer sent with a made-up MIME type.

**Mac / everyday use:**
- **Closing the Terminal window** (or `kill`, or shutting down) now does the same clean shutdown as Quit: uploads
  stop safely, the disk-sleep setting is put back, the exit backup is made.
- Launcher: ignores Python settings from the person's own shell, explains macOS folder-permission blocks (app in
  Downloads/Desktop), and the folder picker comes to the front.
- SETUP.md: download the client JSON *right away* (Google shows the secret only once since 2025); admin-console
  "API controls" row; screen names match the app. README: exiftool `.pkg` instead of Homebrew for most people.

**Scanning messy drives:**
- A folder deleted or moved during a scan no longer aborts the scan with "drive may be failing".
- Folders that can't be opened are remembered: the final check can't go green while any exist.
- **Apple Photos / iPhoto / Aperture libraries** on the drive: only their `originals`/`Masters` are uploaded (the
  previews and edited renders inside would have uploaded every photo 2–3 times). Lightroom preview caches are skipped.
- Names ending in a space (`IMG_1.jpg `) are recognized; names with a line break no longer switch exiftool off;
  hidden photo files (name starting with a dot) are listed in the Timeline instead of silently skipped.

**Big ledgers (400,000 files):**
- The live status did ~1.3 s of database work every 3 s. Now one calculation is shared, cached ~10 s, computed by one
  caller at a time, with a new index.
- Older backups are compressed (about 5× smaller); the newest stays a plain copy for quick recovery. Restore reads both.
- Saving 200 excluded folders: from ~19 s to one pass.
- "Nothing left to upload" no longer appears while big videos still wait to be split.
- UI: buttons in lists that refresh every second no longer swallow slow clicks; a tab left open across a restart
  says so; report categories can't show the previous category's results.

**Crash and fault testing (570 randomized runs, hundreds of forced crashes):** no ledger corruption, no file marked
uploaded that Google lacked, no change to the source drive. Fixed from what it found:
- **Power cut on a Mac:** a plain `fsync` there can leave "saved" data in the drive's cache. The ledger and journal now
  use full sync (`F_FULLFSYNC`).
- **Ledger missing its last few saves** (not damaged): every upload start now catches up from the upload journal,
  so files Google already has are not uploaded again.
- A backup is now made at the start of every upload and after every scan (before, the first hour had none).
- A drive that blinks while a date-fixed copy is made no longer gives up the date: it waits and tries again.
- "Done" and the date-fixed note are saved together; a crash can't separate them any more.
- exiftool/ffmpeg write to a temporary name and rename, so a tool left running by a crash can't collide with the
  next run. Copies in a previously used work folder are cleaned up too.
- A drive unplugged at one exact moment burned a try ("internal error"); now it waits for the drive.
- A file edited while it was half-uploaded now uploads after one rescan (it needed two).
- Stop/Quit no longer waits 30 s per upload thread in turn; one shared time limit.

**Lost reply when adding to Google Photos (owner approved an exception to "never re-list Google Photos").**
If the connection drops after Google created a batch (up to 50 items) but before its answer arrives, the upload
tokens are used up and the app can't tell whether the items exist. It now looks in **that one album** at Google
(app-created items only, up to 100 per request) for the missing file names, ignoring items the ledger already knows,
and adopts what it finds (flag *create_recovered*) instead of uploading again. Only items not found are uploaded
again (flag *create_unconfirmed*). This happens only after a lost reply, also after a crash; normal resume logic
still comes from the ledger alone. If Google is busy or the daily limit is reached, the check waits and is tried
again rather than risk duplicates. Limits: in *flat* album mode (no albums) there is no cheap place to look, so the
old behaviour stays (re-upload, possible duplicates); a check costs one request per 100 items in the album
(at most ~200 for a full album).

**Known, not changed:**
- Files that are corrupt but have a photo/video extension are still tried (Google may accept some); if Google
  rejects them they end as "failed – Google Photos rejected the file" and keep the final check red. That is the
  honest answer; the report lists them.
- Changing *minimum photo size* on a 400k ledger takes ~15 s (a spinner, no harm).

## Helper tools installed automatically
* The launcher runs `photomover/scripts/install_tools.sh` before starting the app. It installs
  exiftool 13.69 (Perl tarball from SourceForge, exiftool.org as a fallback; runs on the Mac's built-in perl)
  and ffmpeg/ffprobe 9.1 (signed static macOS builds from ffmpeg.martin-riedl.de, arm64 or x86_64, macOS 12+)
  into `~/PhotoMover/tools`. Every file is pinned by SHA-256; a mismatch means it is thrown away.
* It only runs when a tool is missing (Homebrew copies are used if present), never asks for a password,
  and never stops the app if it fails: it says so and tries again at the next start.
* The app looks for tools on PATH, then Homebrew, then `~/PhotoMover/tools` (`media.find_tool`).

## Simple view (default) and detailed view
* The UI opens in a simple view for a non-technical person: one card with the single next step
  (set up Google → choose folder → look through photos → move → check), a progress ring, three step
  cards and three totals. The original screens are the "Detailed view"; the choice is kept in the
  browser (localStorage). Opening any detailed screen (a report link, "Sign in again") switches views.
* No new backend logic: the simple view uses the same state stream and endpoints. Choosing a folder in
  the simple view starts the scan straight away (one click less); everything else is an explicit click.
* Buttons carry an action name and read the current state when clicked, so a button kept across the
  once-a-second refresh never acts on old data. Problem banners (drive missing, sign-in, Google
  storage) show in both views; the exiftool tip and the technical "job finished" toasts only in detailed.

## Upload while scanning (setting, off by default)
* Requested by the user for a demo with a 2 TB drive of mostly photos: the scan's cost is per file
  (about 20 files a second for exiftool), so 400,000 photos take hours before the first upload.
* An upload may start while a scan runs (never the other way round: a rescan could rewrite a file
  that is being sent). While the scan runs, the uploader only takes files that are already analyzed,
  in folders whose listing is complete, and whose exact size no other file in the ledger has. Only
  same-size files can be duplicates, so those wait for the fingerprint step. Result: the same files
  go up as with scan-then-upload, nothing twice.
* Albums are planned incrementally during the scan (only additions: no renames, no removals, so it
  can't race with album creation); at most 1/6 of the time, at least every 10 s.
* Known limit: with several drives, a file on a drive not listed yet can be an exact duplicate of
  one already sent. Google then recognizes the second copy (no extra storage) and the second file
  is marked a duplicate when the scan finishes.
* The scan's Live Photo flag update is now compare-and-set, so it can't overwrite a flag the upload
  wrote meanwhile.

## Dates: "Upload as is" is now the default
* Requested by the user after a test run on a library partly in Google Photos already: a date-fixed
  copy is a new file, so Google can't match it to the photo it already has and keeps both.
  The spec asks for date fixes in copies; they stay available (opt-in), and still never touch the
  original.
* Cleanup aid: "Gather them in one album" adds the uploaded date-fixed copies to an app-created
  album (allowed: they are items this app created). Photo Mover never deletes from Google Photos
  (spec rule 2); the user bins them there. The CSV report has the media item id and link per file.

## Pre-flight wording
* Videos over 10 GB are counted as "will be split" (or shrunk), not "won't upload", unless the big
  video setting is Skip.

## Client uses their own Google account (owner, 2026-12-18)
The owner said the client will use their **own** Google account, so the key file can't be built in
and the owner sets up Google on the client's laptop. Consequences:
- The default `expected_domain` is now empty (no "not a @studentrelief.ca account" warning). It can
  still be set in Settings.
- The Google setup guide is built into the app (`/google-setup`, `photomover/static/google-setup.html`,
  also "How to set up Google.html" next to the app in the zip) and covers personal accounts too:
  External + **Publish app** (in "Testing" Google ends sign-ins after 7 days), with the
  "Google hasn't verified this app → Advanced → Go to Photo Mover" step explained.
- Delivery on a USB stick (avoids the "Open Anyway" block).

## Live Photos go up as one motion photo (owner, 2026-12-19)

iPhone Live Photos (a photo + a ~3 s .MOV with the same name) used to arrive in Google Photos as two
separate items: Google can't pair them after upload and the Library API has no way to. The owner
asked for each pair to be merged into one **Google motion photo** automatically, on by default, with
a switch to turn it off (Settings → Fixes → "Live Photos as motion photos"). The tester proved that a
motion photo uploaded through the same API calls Photo Mover uses plays as one in Google Photos.

- Built in the work folder (`<work>/motion/<id>_<name>.MP.jpg`) and deleted once Google confirms it;
  the originals on the drive are only read (spec rule 1).
- HEIC photos become a full-resolution JPEG at quality 95 with 4:4:4 colour, keeping the ICC profile
  and all EXIF (date, GPS, camera); orientation is set to 1 because the decoder already turned the
  pixels upright. Quality 100 would roughly double the size with no visible gain. JPEG photos keep
  their exact picture bytes; only their header gets the motion-photo XMP.
- The video is copied into an MP4 container without re-encoding the picture (QuickTime inside a
  motion photo isn't readable); audio is copied when it is AAC (iPhones), else converted to AAC.
- Pairs: same folder, same name, one photo (HEIC/HEIF/JPG) + one video (MOV/MP4), video at most
  100 MB and 10 s, and if both carry Apple's ContentIdentifier it must match. A photo that already is
  a motion photo is never re-merged. Anything that can't be merged goes up as two files, as before.
- Pairing happens when an upload starts (`motion.apply`), only for files not started yet; files
  Google already has are never changed. Ledger: photo flag `motion_pair` → `motion_photo` when done;
  video `skipped` / `in_motion_photo` (`duplicate_of` = the photo). Reports don't count those videos
  as "won't upload".
