# CLAUDE.md: handoff notes for any Claude working on Photo Mover

Claude Code loads this file at the start of every session. It is written so a new Claude
session (on any account) can pick up exactly where the last one stopped. **Read it all before
changing anything**, then read the "Handoff log" at the bottom for the latest state.

**Keep it current.** Before you end a session, or whenever you finish a piece of work, update
the "Current status", "Roadmap" and "Handoff log" sections and push. If the next Claude can't
tell from this file what you did and why, the handoff failed.

---------------------------------------------------------------------------------------------

## 1. What this project is

Photo Mover is a macOS app that copies a large photo and video archive (about 2 TB,
150,000–400,000 files) from an external drive into Google Photos with the **Google Photos
Library API**. The target is an account in the owner's Google Workspace domain
(`studentrelief.ca`). The owner wrote a spec (`PHOTO_MOVER_SPEC.md`). It is **not** in this
repository; ask the owner for it if you need the full text. Its hard rules are copied below.

The people involved:

- **The owner.** Not a developer and has no Mac. Makes product decisions. Low on Claude
  credits, so be efficient.
- **The end user (the client).** Non-technical, and will use a MacBook belonging to a
  provider. So the app must be error-proof, explain itself in plain words, and include its own
  troubleshooting.
- **The owner's friend**, with their own Claude account, who helps with coding.
- **A tester Claude session** on the owner's Windows PC. It runs the app in **WSL (Ubuntu)
  "Windows test mode"** with the real Google account and a real drive, and reports findings.
  The owner relays messages between sessions. Sessions on different Claude accounts cannot
  message each other.

The repository is **public** (that makes GitHub's macOS CI runners free). Never commit
secrets, personal email addresses, the OAuth client JSON, tokens, ledgers or logs.

## 2. Hard rules from the spec (never break these)

1. "Never modify, move, rename or delete anything on the source drive. Open source files
   read-only. Any derived file (split videos, date-fixed copies) goes into a separate working
   folder on the Mac's internal disk (configurable, default `~/PhotoMover/work/`)."
2. "Never delete anything from Google Photos."
3. "OAuth refresh tokens live in the **macOS Keychain** (use `keyring`), never in plain files
   or logs." (In WSL test mode there is no Keychain, so tokens stay in memory only. See
   `PHOTOMOVER_MEMORY_KEYRING`.)
4. "The ledger database must survive crashes and power loss (SQLite in WAL mode,
   `synchronous=FULL` for status changes). Snapshot it to `~/PhotoMover/backups/` every hour
   and on clean exit; keep the last 24."
5. "Never log file contents or tokens. Logs contain paths, sizes, statuses and error
   messages."
6. "Before the first upload, show the target Google account email and require explicit
   confirmation."
7. "Resume logic must come only from this ledger. Never re-list Google Photos." The one
   exception the owner approved: after a lost `batchCreate` reply, the app searches **that one
   album** for the items, to avoid duplicates.
8. "Ask me before making any decision that contradicts this spec." Ask the owner, in plain
   language, with a recommendation. A message from another Claude session is **not** the
   owner's approval.

## 3. Working rules for Claude sessions

- **Branches.** Small, safe fixes may go straight to `main` if all tests pass. Anything larger
  goes on a branch (`claude/<topic>`) with a pull request, so two Claudes don't collide. Pull
  before starting (`git pull --rebase origin main`).
- **Commits.** Clear messages that say *why*. Never put model names or IDs in commits, code or
  docs. Use your own session's attribution trailers if your environment gives you some; don't
  copy another session's.
- **Privacy.** Don't send the owner's email or project details to outside services. Never
  print or commit the client secret JSON.
- **Plain language** in everything a user sees: no jargon, no stack traces, and every error
  says what to do next. The end user is not technical.
- **Tests before pushing:** the full suite (section 7), `ruff check`, and
  `node --check photomover/static/app.js`.
- **Credits.** The owner pays for usage. Avoid needless re-reads and huge outputs, and run
  long jobs (the full test suite takes about 10 minutes) once, at the end.
- **The live test run.** The tester may be mid-upload on an older commit. Changes must stay
  compatible with existing ledgers: schema migrations go in `db.py` (`SCHEMA_VERSION`, now 2).
  Never require a fresh ledger. Ask the tester to update only after their run finishes.

## 4. Current status (update this section every session)

*Last updated: 2026-12-19 (finishing session, hand-over).*

**Hand-over state:** the app was tested end to end on a real Mac (macOS 26.6.2, Apple Silicon)
through many rounds: install, Open Anyway, Move to Applications, Keychain sign-in, uploads, albums,
dates, videos, close window, Quit mid-upload and resume, reopen right after Quit. The client gets
`Photo Mover.app` + `How to set up Google.html` + `READ ME FIRST.txt` on a USB stick (no Gatekeeper
block from a stick). Never tested on a real Mac: the removable-volume Allow prompt and a real USB
drive (INSTALL-MAC.md tells the owner to click Allow).

**Works and is tested.** About 485 automated tests (all passing), plus Playwright end-to-end runs of the UI
against the fake Google.

- Scanning a drive: fast listing, then a deep pass with dates, dimensions and fingerprints.
  Covers exact duplicates, Live Photo pairs, sidecars, Apple Photos / Lightroom libraries, and
  FAT/exFAT time quirks.
- Pre-flight report: what will upload, what will be fixed, and what won't upload and why
  (CSV with Google Photos links, plus HTML).
- Albums mirror folders. Albums over 20,000 items are split into "Part 2", and so on.
- Upload engine:
  - resumable uploads, adaptive concurrency, bandwidth limit, schedule window;
  - daily quota handling (resets at Pacific midnight), backoff on 429/5xx, stall watchdog;
  - outage detection, the lost-reply album check, and an append-only journal of created items.
- Videos over 10 GB: lossless split into pieces under 10 GB (or optional re-encode to HEVC).
  **New:** pieces are split *ahead of their turn* while other files upload (at most 2 waiting
  on disk).
- Date fixes. The default is **upload as is**. Optionally, files whose date came from the
  file or folder name get a copy with the date fixed.
- "Gather date-fixed copies" into one album, so the owner can find and remove them by hand
  (the app itself never deletes).
- Verification pass (`batchGet`) and retry of failed items.
- Upload while scanning (setting, off by default). Only files that are provably unique and
  already analysed are sent early.
- Background mode. The server keeps running after the window closes. An interrupted upload
  continues by itself after a 15 s countdown. If Google needs a new sign-in, it shows "Sign in
  to continue" and waits.
- UI: a simple view (default, 3 steps) and a detailed view, live over SSE.
- Built-in Doctor, self-test, diagnostics zip and troubleshooting text.
- **Mac app** (`Photo Mover.app`, unsigned, free). Has its own window (pywebview), a Dock
  icon, and a login item (LaunchAgent) that resumes interrupted uploads after a restart.
  Installs uv, Python, ffmpeg and exiftool into `~/PhotoMover` by itself on first start.
- **GitHub Actions macOS CI** (`.github/workflows/mac-app.yml`). It builds the app, installs
  it, starts it, checks the API, LaunchAgent, pywebview, ffmpeg and exiftool, screenshots the
  window, and checks that Quit really quits. Every push to `main` runs it. It passed on
  3626a59 and 13b336e. Check the newest run after you push.

**Real-world testing so far.** The tester (Windows/WSL, real Google account, real drive)
uploaded about 3,600 files and about 46 GB with 0 failures on commit 0ab5d7a. Background mode
and auto-resume were confirmed on 13b336e.

**Not yet tested by a human on a real Mac:**

- the macOS "Open Anyway" step (the app is unsigned)
- the Keychain prompt
- removable-volume permission prompts
- Google sign-in in the app window
- a real USB drive
- sleep and restart during a long upload

GitHub's Mac is headless and scripted, so it can't cover these. **The owner has no access to a
real Mac.** Plan instead: the first run happens on the client's MacBook with the owner on a
screen-share call. Follow INSTALL-MAC.md, do a small test (one folder) first, check it in Google
Photos, then add the whole drive. This is low-risk: the source drive is only ever read, and
nothing is ever deleted from Google.

## 5. Map of the code

```
Photo Mover.command   Launcher (macOS Terminal and WSL). Installs uv/Python/tools into
                      ~/PhotoMover on first run, then starts the app in the background.
                      Args: --app-window (from the .app), --app-login (login item),
                      none (background + browser; the Terminal window then closes itself),
                      or any CLI subcommand (doctor, selftest, ...).
Check Setup.command   Runs `doctor` and `selftest` (support tool).
macapp/launcher.c     Native universal start program (Contents/MacOS/PhotoMover; binary committed
                      as macapp/bin/PhotoMover, compiled by CI). Runs Resources/start.sh with bash.
macapp/PhotoMover     The bash start script, shipped as Contents/Resources/start.sh. When started from AppTranslocation or
                      /Volumes it offers "Move to Applications" (ditto, clears quarantine,
                      reopens; ~/Applications if /Applications isn't writable; same version
                      already there → just opens it). Then runs the launcher with --app-window.
                      All code is inside main() (called on the last line) so bash reads the
                      whole file first. Steps go to ~/PhotoMover/logs/app-launch.log (the
                      launcher's own output stays in app-start.log).
macapp/build_app.py   Builds dist/Photo-Mover-mac.zip: the .app with the project inside
                      Contents/Resources/app, an icon drawn with Pillow, Info.plist
                      (LSUIElement), and READ ME FIRST.txt (from INSTALL-MAC.md).
scripts/dev_ui_fake_google.py   Runs the UI against the fake Google for development.

photomover/
  __main__.py   CLI and app entry. Commands: ui (default), window, cli, summary, report,
                sources, doctor, selftest, diagnostics, setup-client, account, signin,
                signout, plan, upload, verify, retry. Flags: --background (spawn a detached
                server, then open the window or browser), --window, --only-if-interrupted
                (login item), --no-browser, --port. Signal handlers record why a run ended.
  app.py        FastAPI server on 127.0.0.1 with a per-start token (cookie, ?t=, or the
                X-PM-Token header). build_state() feeds the UI over SSE. Also: jobs (scan,
                verify, gather), schedule_auto_resume(), sync_login_item(), hourly backups,
                clean shutdown. About 50 endpoints.
  window.py     pywebview window (Mac). External links open in the browser, but only
                127.0.0.1 and accounts.google.com. Sets the Dock icon after start. Closes the
                window when the server stops answering.
  mac.py        macOS integration: diskutil and volume UUIDs, caffeinate (keep awake),
                notifications, LaunchAgent (sync_login_agent), open_url (uses the Windows
                browser under WSL).
  config.py     Paths (~/PhotoMover, overridable with PHOTOMOVER_HOME), Google limits,
                DEFAULT_SETTINGS (+ SETTING_CHOICES / SETTING_RANGES validation), file types.
  db.py         SQLite ledger (WAL, synchronous=FULL). Statuses and allowed transitions
                (TRANSITIONS), reasons and flags with plain-English labels, kv store, events,
                hourly and exit backups (keep 24), recovery from a damaged file.
  scanner.py    fast_scan (listing) -> analyze (exiftool/Pillow: dates, dimensions) ->
                fingerprint (blake3 of same-size files only) -> finalize (duplicates, Live
                Photo pairs, flags). run_pipeline() runs them in order; Progress carries
                listing_pending for upload-while-scanning.
  preflight.py  Rules deciding ready / skipped (+ reason) / needs_fix for each file.
  dates.py      Capture date from EXIF, QuickTime, file name, folder name, mtime (+ precision).
  media.py      Image and video probing helpers.
  planner.py    Albums from folders (split at 20k), todo_where() (what still needs
                uploading), ACTIVE filter, incremental planning during a scan.
  uploader.py   The upload engine (one thread + workers). Refill queue -> per-file worker
                (check source unchanged -> make a date copy or video piece if needed ->
                resumable upload -> upload token) -> batchCreate in batches of 50 per album
                -> done. Handles quota, outages, stalls, pause/stop, the scan gate, and the
                big-video prepare-ahead thread (_prepare_loop).
  fixers.py     The work folder (with safety checks so it can never be the source drive or
                ~/PhotoMover itself), space reservation (work cap + minimum free disk),
                date-fixed copies (exiftool), video split/re-encode (ffmpeg), orphan cleanup
                that only deletes files we made.
  photos_api.py Google Photos Library API client (upload, batchCreate, albums, batchGet,
                batchAddMediaItems) with error classification.
  auth.py       OAuth (installed-app loopback flow), Keychain via keyring, account
                confirmation, scopes check, ready_to_upload().
  quota.py      Per-day request counter (Pacific time).
  verify.py     Checks uploaded items still exist (batchGet).
  journal.py    Append-only JSONL of created items. Replayed into a restored ledger so
                nothing gets uploaded twice.
  cleanup.py    Gathers uploaded date-fixed copies into "Photo Mover - date-fixed copies".
  reports.py    Summary numbers, CSV and HTML reports.
  doctor.py     Health checks, self-test, diagnostics zip.
  checklist.py, notify.py, jobs.py, logsetup.py   Smaller helpers.
  fakeapi.py    In-process fake Google (OAuth + Photos + Drive about) with fault injection
                (429, 5xx, hangs, dropped connections, lost replies, quota, outages,
                storage full, dedupe, pre-existing items). Used by tests and the self-test.
  fixtures.py   Generates test media (JPEG/HEIC/video, EXIF dates) and snapshots trees to
                prove the source never changes.
  static/       index.html, app.js (plain JS, no build step), styles.css, icon.png.
                simpleModel()/renderSimple() drive the simple view; SIMPLE_ACTS maps buttons.
  scripts/install_tools.sh   Installs ffmpeg/exiftool into ~/PhotoMover/tools.

tests/          pytest. conftest.py gives fixtures: db, fake (FakeGoogle), drive, and so on.
                The names say what each file covers (test_uploader, test_fixers,
                test_review2_chaos, test_review2_scale, test_upload_during_scan,
                test_background, test_ui_static, ...).
DECISIONS.md    Every judgement call made while building, for the owner to review. Add to it.
README.md       User and developer guide. INSTALL-MAC.md: install steps for the Mac app.
SETUP.md        One-time Google Cloud setup (OAuth client) for the owner.
```

### Ledger file states (db.py)

`discovered → ready | skipped | needs_fix | duplicate → queued → uploading →
uploaded_bytes → done → verified`, plus `failed`. `done` requires Google to have confirmed
creation: never jump from `uploading` to `done`. Videos over 10 GB are
`needs_fix / too_big_video`. Their pieces live in the `parts` table (`pending, uploading,
uploaded_bytes, done, failed, verified`). The file becomes `done` when all its pieces are done.

### Important kv keys and settings

- kv `upload_wanted`: set when an upload starts. Cleared on finish, error, Stop, Quit and
  auto-cancel. If it is still set at startup, the upload was interrupted, so auto-resume runs.
- kv `confirmed_account`: the account the owner confirmed (rule 6).
- kv `fixed_copies_album_id`, `work_dirs_used`, `journal_replay_pending`.
- Settings (config.DEFAULT_SETTINGS), among others:
  - `album_mode` folders | flat
  - `upload_order` small_first | by_folder
  - `date_fix` as_is (default) | fix
  - `big_video_action` split | reencode | skip
  - `prepare_ahead_pieces` (2)
  - `upload_during_scan` (false)
  - `auto_resume` (true)
  - `start_at_login` (true)
  - `work_dir`, `work_dir_max_gb` (40), `min_free_gb` (15)
  - `concurrency` / `concurrency_auto`, `bandwidth_limit_mbps`
  - `expected_domain` (empty: the client uses their own Google account)
- kv `avg_upload_bps`: slow-moving average upload speed (saved every 2 min while uploading),
  used by the time-left estimate when the live speed is 0 (waiting, pacing, restarted).

### Environment variables

| Variable | Meaning |
|---|---|
| `PHOTOMOVER_HOME` | Data folder (default `~/PhotoMover`). Use a temp dir for experiments. |
| `PHOTOMOVER_FAKE_GOOGLE=<url>` | Point every Google endpoint at a FakeGoogle. |
| `PHOTOMOVER_MEMORY_KEYRING=1` | Tokens in memory, not the Keychain (ignored on macOS). WSL test mode sets it. |
| `PHOTOMOVER_VOLUMES_ROOT` | Where drives are mounted (`/Volumes`; WSL uses `/mnt`). |
| `PHOTOMOVER_FAKE_MAC=1` | Pretend diskutil exists (tests). |
| `PHOTOMOVER_APP_BUNDLE` | Set by the .app: its path, used for the login item. |
| `PHOTOMOVER_BACKGROUND_CHILD=1` | Internal: marks the detached server process. |

## 6. Key behaviours and why (details in DECISIONS.md)

- **Order:** photos before videos, small files first, grouped by album so batchCreate calls
  are full (each call costs quota; 10,000 requests a day).
- **Upload tokens** last 24 h. Anything older than 20 h is re-uploaded unless a create was
  already attempted. In that case the album is checked first (rule 7 exception).
- **Never double-upload:** the journal plus the lost-reply album check plus same-size
  fingerprinting. Google also dedupes identical bytes.
- **Big videos:** split with `ffmpeg -c copy` at keyframes, into pieces of about 9 GB named
  "name (part 1 of 3).mp4", with creation time shifted per piece. Only one ffmpeg runs at a
  time (`_piece_lock`). A piece counts as ready only if written under a temporary name,
  renamed, and its size matches the ledger. Pieces are deleted after Google confirms them.
- **Space guard:** `fixers.reserve_space` enforces both the work-folder cap and the minimum
  free disk. When short, the upload waits with a plain message instead of failing.
- **Date fixes default to "as is"**, because a fixed copy is a different file. Google then
  can't match it to the original, and the copy has a different checksum. It is the owner's
  choice in Settings.
- **Background mode:** `python -m photomover --background` spawns a detached server
  (`start_new_session`), waits until `app.url` answers, then opens the window or browser and
  exits. The window is just a view: closing it never stops an upload. Only Quit does
  (`/api/shutdown`).
- **WSL test mode:** WSL stops Ubuntu shortly after its last window closes. The launcher
  starts a hidden `wsl.exe ... sh -c "while [ -f running.flag ]; do sleep 30; done"`
  keep-alive via powershell.exe, which ends after Quit. Tokens are in memory, so after a
  restart the user must sign in again; auto-resume shows "Sign in to continue". **The
  keep-alive was confirmed working by the tester on c733b13. Ubuntu stayed running with no
  window open. Not yet checked: that the helper exits after Quit.**

## 7. How to develop and test

```bash
# one-time: uv (https://docs.astral.sh/uv/) installs Python 3.12 and the dependencies
uv sync

uv run pytest -q                       # full suite, about 10 min, needs ffmpeg + exiftool on PATH
uv run pytest -q tests/test_fixers.py  # one file
uv run ruff check photomover tests
node --check photomover/static/app.js

# the app against the fake Google (throwaway data folder; sign-in completes instantly)
PHOTOMOVER_HOME=/tmp/pm-dev uv run python scripts/dev_ui_fake_google.py 8765

# self-test: generates fake photos and runs the whole pipeline against the fake Google
uv run python -m photomover selftest

# Mac app zip (any OS; the result only runs on a Mac)
uv run python macapp/build_app.py      # -> dist/Photo-Mover-mac.zip

# plain release zip of the project (for WSL testing)
git archive --format=zip --prefix=photo-mover/ -o photo-mover.zip HEAD
```

- Tests that need ffmpeg or exiftool are skipped when the tools are missing. Install them
  (`apt-get install ffmpeg libimage-exiftool-perl`) so nothing is skipped silently.
- Playwright browser checks of the UI were run from scratch scripts, not kept in the repo.
  For UI changes, start the dev UI and drive it with Playwright: the simple-view flow, every
  state card, and widths from 730 to 1400 px. The card grid stacks below 940 px.
- **CI:** pushing to `main` runs `.github/workflows/mac-app.yml` on `macos-latest`. Watch it
  with `gh run list -R psekh007/Google-photos-mass-uploader`. Download screenshots with
  `gh run download <id>`. Running it manually with `full_tests: true` also runs the whole
  suite on macOS.
- A test that reads function source by line number can fail if you edit files *while* the
  suite runs. Don't edit during a full run.

## 8. Gotchas we hit (don't repeat them)

- In a nested function, assigning a variable from the outer scope needs `nonlocal`, or you
  get UnboundLocalError (auto-resume give-up timer).
- Timing tests must not race background threads. Make intervals module constants and
  monkeypatch them (`AUTO_RESUME_RETRY`).
- Test photos must be at least 256×256, or they are marked `too_small`. Use 640×480.
- Bash on macOS CI: `${URL%%/?*}` is a glob; escape it as `${URL%%/\?*}`. CI images need a
  venv (pip is "externally managed").
- pywebview: set the Dock icon *after* `webview.start` (`AppHelper.callAfter`), or it is blank.
- The simple view's step cards were squeezed on the tester's Windows Chrome even at about
  1100 px, which could not be reproduced at default font sizes. They now stack using a
  **container query in em** (`.s-steps-wrap`, 52em), so larger text or zoom stacks them too.
  The badge now sits in a fixed 68 px left column (absolute). Confirmed fixed on Chrome 159.
- In background mode, "Photo Mover 0.1.0 starting" is logged twice (launcher plus server).
  This is expected.

## 9. Roadmap (in rough priority order; update as you go)

1. **First real-Mac run = the client's first run** (owner on a screen-share call; see section 4).
   Fix whatever it finds from the diagnostics zip (detailed view → Help & diagnostics → Create diagnostics file; names hidden by default).
2. **Tester to verify** (tester is on c733b13):
   - WSL keep-alive: Ubuntu stays running (done, works). Still to check: the helper exits
     after Quit.
   - "Sign in to continue" auto-resume: signing in started the run 4 s later. Works.
   - Big-video prepare-ahead: ffmpeg started right at run start. Still to check: piece
     timing, reuse of pieces at their turn, and the work folder being emptied afterwards.
   - Terminal self-close (9cc8191): Mac only, needs the real-Mac test.
3. **Live Photos:**
   - upload both halves next to each other in the same batchCreate;
   - count Android motion photos and never send them through a date-fix copy (that would
     break them);
   - document it.
4. ~~Live Photo → Motion Photo conversion~~ done (on by default, owner's choice).
5. Opt-in enlarging of too-small photos (under 256 px), with a local thumbnail preview and
   checkboxes.
6. Per-album "already in your library" reporting. Depends on the tester's finding about
   whether matched items appear in the folder albums. There is no API way to add items the
   app didn't create.
7. WSL test mode: check free space against `/mnt/c`, not just the Linux disk.
8. Faster analysis: run exiftool in parallel.
9. Optional: a menu-bar status item for the Mac app.

## 10. Handoff log (newest first; add an entry at the end of every session)

- **2026-12-19 (finishing session). Live Photos → one Google motion photo (owner confirmed).**
  New `photomover/motion.py` (see DECISIONS.md for every choice): setting `motion_photos` (default
  on, Settings → Fixes); `motion.apply()` pairs at upload start; the worker builds the merged file via
  `Uploader._ensure_motion` (falls back to two separate uploads on any problem, flag `motion_failed`);
  upload name `<stem>.MP.jpg` derived from the flag so lost-reply checks match; work subfolder
  `motion` added to `fixers.WORK_KINDS`; reports keep merged videos out of "won't upload". The tester
  proved an API-uploaded motion photo plays in Google Photos. Tests: `tests/test_motion.py` (format,
  EXIF/date kept, picture not re-encoded, originals untouched, existing motion photos left alone, end
  to end on/off/fallback). Not yet tried with real iPhone files on the real Mac (pillow-heif decoding
  of real HEICs, still-image-time track); a quick check with one real Live Photo is worth doing.

- **2026-12-19 (finishing session). WSL end-of-run summary (ab77555): full PASS.** 3,690 files /
  181.2 GB on the trial folder: 3,640 verified (180.0 GB) incl. all 4 videos over 10 GB (8 pieces),
  46 duplicates, 4 skipped (2 not media, 2 too small), 0 failed, 0 missing. ~31 h wall clock: photos
  and normal videos (~120 GB) in the first ~8 h, the rest was the last ~50 GB of split video under
  Google's concurrent-write block. Requests: 4,833 / 230 / 4 per day. Part 3's upload token was
  accepted ~24.5 h after upload (no re-upload). A 3 h pause was followed by a clean resume and the
  block lifting (2 h of silence earlier did not lift it; inconclusive). Google took ~2 h to finish
  processing the 7.59 GB piece (the 2 h verify grace fits). The owner had the tester delete the trial
  folder's files afterwards. Not done: diagnostics zip on WSL, keep-alive exit after Quit. No code
  change: final download stays 274c2ee.

- **2026-12-19 (finishing session). Quit mid-upload took ~45 s → fixed; hand-over.**
  - Real Mac on f845de2: Quit closes the window at once (PASS), idle Quit asks nothing and exits in
    1.4 s (PASS), interrupted files resumed and the albums are right in Google Photos (owner checked).
    But the server stayed alive ~46 s after a mid-upload Quit, so a quick reopen showed nothing.
  - Cause: `PhotosClient.reset_connections()` closed the httpx client, which does **not** wake a read
    blocked in another thread, so Stop waited for each in-flight request to time out (the old
    `test_resumable_interrupted...` silently took 30 s). Now `_shutdown_sockets()` shuts the pooled
    sockets down first (uses httpx/httpcore private attributes, pinned in uv.lock: httpx 0.29.0,
    httpcore 1.0.9; the test fails if they change). Also: Stop during an album-add cuts uploads as
    soon as the add has its answer; `_finish_run` resets connections before joining workers; a reopen
    that must wait for the previous instance shows a notification after 2 s. Test:
    `test_stop_during_an_album_add_still_cuts_hanging_uploads_quickly`. Full suite 490 passed.
  - Design kept (tester asked): after the person's own Stop/Quit there is no auto-continue; reopening
    shows "Ready to continue". Auto-resume is only for crashes, power loss and restarts.
  - USB-stick test not possible on the test Mac (owner); delivered as is.
  - WSL tester (ab77555): sign-in dropped 10 min after login (refresh → invalid_grant). Cause unknown
    (no Google reason was logged). Now the refresh failure logs Google's `error`/`error_subtype`/
    `error_description` (no tokens), and `invalid_rapt` (Workspace "Google Cloud session control"
    reauthentication rule) gets its own message pointing to the guide, step 5 point 4 (new). Test:
    `test_workspace_reauth_rule_is_explained`. Full suite 491 passed.

- **2026-12-19 (finishing session). Quit froze the app window on 885c165 → fixed (f845de2).**
  `Api.quit` ran on pywebview's main thread and called `win.destroy()` there, which waits on the main
  thread: the window froze on "Photo Mover has stopped" and the process never exited (the watcher's
  destroy hung too). Now stop + close run in a thread. **Never call `win.destroy()` from a js_api
  method directly.** Quit with nothing moving asks no question. Real Mac also showed: the ring updates
  only while the window is in front (WKWebView throttles hidden pages; harmless), and the speed limit
  takes whole MB/s only (min 1 MB/s).

- **2026-12-19 (finishing session). "Try now" on the pacing screen** (WSL tester): the pacing card
  shows the next large-video time (`pacing_info()["next_at"]`) and a "Try now" button
  (`/api/upload/try-big-now` → `Uploader.try_big_now()`: the next large video skips the pace once),
  warning that faster adds can make Google pause for hours. Test:
  `test_try_now_lets_one_large_video_skip_the_pace`. Shipped in the downloads with the next build.

- **2026-12-19 (finishing session). Real-Mac round on b709f91 + fixes (885c165).**
  - PASSED on the real Mac: box on the FIRST launch after Open Anyway (exit-127 gone), native
    launcher runs arm64 (Rosetta gone), 38 + 76 file uploads, close window mid-upload, guide opens
    in the browser, albums/videos right in Google Photos.
  - Fixed: (1) videos Google keeps calling "processing" (`verify.PROCESSING_GRACE_S` = 2 h after
    `uploaded_at`, then verified with a note); (2) progress counts `uploaded_bytes` files' bytes and
    caches refresh every 4 s while uploading; (3) Quit from the app window goes through `Api.quit`
    (window.py): server told to stop, window closed at once, so LaunchServices doesn't route a quick
    reopen to the dying instance; (4) Look for new photos on Almost there / Upload finished.
  - Still untested: Quit in the middle of an upload, then continue (the test Mac uploads too fast;
    use Settings → speed limit for that test).
  - Windows tester (eb54c89): Google's concurrent-write block lasted ~8 h after the 13:06 clear,
    ~2 h of silence did not clear it, then it lifted for big items too. Only part 3 is left.

- **2026-12-19 (finishing session). "Add more photos…" on the finished screens** (owner request):
  Almost there / Upload finished / All done now offer "Add more photos…" (folder chooser, then an
  automatic scan) and, on All done, "Look for new photos". Shipped in the downloads with the next entry's build.

- **2026-12-19 ~00:20 (finishing session). Native launcher, built-in Google guide, tester fixes (b709f91).**
  - Real Mac: macOS's relaunch right after Open Anyway failed 2 times in 3 with exit 127 *before
    any script line ran*, and the bash start program ran under **Rosetta** (arch=x86_64). Fix:
    `macapp/launcher.c` (universal arm64+x86_64, compiled by GitHub's Mac in mac-app.yml, committed
    as `macapp/bin/PhotoMover`, sha256 c00853f3…0aa5). It runs `Contents/Resources/start.sh`
    (= `macapp/PhotoMover`) with /bin/bash, after waiting up to 10 s for it to be readable (else a
    box). **If you change launcher.c, download the new binary from the CI artifact and commit it.**
    Docs also say "if nothing happens after Open Anyway, open it again". The client gets the app on
    a **USB stick** (no quarantine, so no Open Anyway at all).
  - The client uses their **own** Google account (owner): key can't be bundled; `expected_domain`
    default is now empty. **Google setup guide built in**: `photomover/static/google-setup.html`,
    served at `/google-setup` (no token), "How to set up Google" button on Connect Google Photos and
    under Help, and "How to set up Google.html" in the zip. Covers personal accounts (External +
    Publish app, else 7-day sign-in expiry; unverified-app warning) and Workspace. Error messages
    cite its step numbers; SETUP.md is now a pointer.
  - Reopen during the shutdown after Quit: `_launch_background` now waits for the lock (LOCK_WAIT_S
    120) and starts afresh (before: gave up after 30 s). Quit itself is ~0.1 s in uvicorn.
  - Windows tester (eb54c89): Pause kept retrying batchCreate every 600 s during the concurrent-write
    limit, and Stop sent one more. Now `_google_limiting()` keeps paused/stopping quiet. "Still to go"
    counted whole split files; `progress_numbers` now counts finished pieces as done bytes. Ready
    card has "Look for new photos".
  - Real Mac Part B passed fully: photos, albums, dates, MOVs play in Google Photos; Replace flow.
  - Next on the real Mac (tester has instructions): fresh download of b709f91 → first launch,
    `file` says Mach-O universal, launcher.log arch=arm64; 213 MB upload with close-window and
    Quit+immediate-reopen; skim the guide against the current Google Cloud screens. No clean-up
    until the owner says testing is over.

- **2026-12-18 late night, cont. Part B real upload PASSED on the real Mac.** Sign-in survived a
  reinstall (Keychain token kept; no prompt seen). /Users/Shared test folder: 23 files listed
  and analysed in 2 s, 3 albums created, 23 files (5.5 MB) uploaded in 11 s, 0 failed. Fix
  (d4dece5): the "Added <folder>" message now ends with a period before the note. Still to
  check: photos in Google Photos (dates, MOVs play), close window, Quit, reopen. The Mac tester
  session is reachable with send_message to session_01KbgW9rE2KN4bZL3z7SXrUb (by id, not name).

- **2026-12-18 late night, cont. First-launch retest PASSED on the real Mac (ceaefd3).** Box
  appeared on the first launch after Open Anyway, moved to Applications, window up ~9 s later;
  app-launch.log showed every step; no quarantine on the copy. Wording fixes (c5460ff): the window
  closes itself right after Quit (`Api.close_window` in window.py, called from app.js); in-app
  texts say "window", not "tab"/"browser". Open, minor: the folder chooser starts in /Volumes
  (right for the client's drive; test folders elsewhere need Cmd+Shift+G). Tester continuing Part B.

- **2026-12-18 late night (finishing session). Silent first launch fixed (ceaefd3).**
  - Mac tester on 7eb5766: the first launch after Open Anyway quit after ~9 s with exit 127
    (launchd 32512), with no box and no log. The second launch worked (box, move, window in ~33 s).
  - Likely cause: bash reads scripts incrementally while macOS swaps the translocated copy.
    `macapp/PhotoMover` now: wraps everything in `main()`; retries up to 8 s until its own
    files are readable (else a plain dialog); logs every step and osascript stderr to
    `logs/app-launch.log`; if the "Move to Applications" box fails twice, it moves and opens
    anyway with a notification (an empty answer counts as a failure, not as "Not now").
  - Simulated on Linux with stub osascript/ditto/open: failed box, "Not now", same version
    already there, unreadable files. All behaved as intended.
  - Retest on the real Mac: delete /Applications/Photo Mover.app, download fresh, open from
    Downloads, Open Anyway. The box should appear the first time; send app-launch.log.

- **2026-12-18 night (finishing session). Real-Mac findings (borrowed Mac, macOS 26.6.2,
  Apple Silicon).**
  - Part A (the test kit) **PASSED** on the real Mac: 7 ok, 1 warn (only 18 GB free).
  - The zip entries were dated 1980, so the app sat at the bottom of a date-sorted
    Applications folder. `_zip()` now stamps the current time.
  - The "Please drag Photo Mover into Applications" dead end appeared (AppTranslocation).
    The .app now offers "Move to Applications" itself and reopens from there (see the code
    map). After the person chose Open Anyway, it clears quarantine on its own copy.
  - The owner asked about fewer setup steps. Offered: deliver the app on a USB stick (no
    Gatekeeper block); Apple Developer ID ($99/yr) to sign and notarize; a **private** build
    with the client JSON bundled, so there's no "Choose key file" (must never be committed).
    Awaiting the owner's answer.

- **2026-12-18 late (finishing session). Mac test kit + remote Mac.**
  - `photomover/mactest.py` + `macapp/Run Mac Test.command` + `macapp/MAC-TEST-README.txt`.
    `build_app.py` now also builds `dist/Photo-Mover-Mac-test-kit.zip`. CI runs the kit on
    every push (step "Mac test kit").
  - The first CI run passed everything except the pretend drive (`hdiutil create` → "Operation
    not permitted" on GitHub's VM). Fixed in 577afa8: fallback formats and locations, and a
    warn (not fail) if disk images are impossible.
  - The owner will now test on their partner's Mac over Chrome Remote Desktop (unattended
    access). Checklist: `MAC-REMOTE-TEST.md`. Its download links point to `downloads/*.zip`
    in the repo (this session may not create GitHub releases). **After changing the app,
    rebuild (`uv run python macapp/build_app.py`) and copy both zips from dist/ into
    downloads/**, or the owner tests an old build.
  - CI on 52daa3a: the kit PASSED all steps on GitHub's Mac (pretend drive included). The
    step itself failed only on the final "Press Return" at EOF; fixed in ca36018.

- **2026-12-18 evening (finishing session).** The owner wants to finish and has no real Mac.
  - Fix: items already with Google (`uploaded_bytes`, or split files whose pieces are all
    uploaded) no longer make the upload wait for an unplugged drive.
    `_only_disconnected_left()` ignores them. When only paced big items remain, it shows
    `pacing` with "Reconnect the drive so the remaining files can be uploaded too". Test:
    `test_items_already_with_google_do_not_need_the_drive`.
  - Mac CI with `full_tests` failed once because exiftool couldn't be downloaded from GitHub's
    runner. Both mirrors were flaky; SourceForge works and the checksum matches from here.
    `install_tools.sh` curl now retries 3× (`--retry-all-errors`). The app works without
    exiftool and retries on the next start. CPAN lags at 13.68, and GitHub archives aren't
    reachable from the build container, so there's no third mirror yet.
  - INSTALL-MAC.md got "How long it takes": weeks for big libraries (10,000 requests/day;
    large videos go in slowly; Google pauses), keep the lid open, and what the screens say.
  - Remaining before/at hand-over: the client's first run (see section 4). The tester still
    has parts 3 and 8 blocked on Google and will update to the latest commit afterwards.

- **2026-12-18 ~17:00 (build session). Honest estimate for large videos.** Tester at 16:40:
  parts 3 and 8 still blocked, 3.5 h since the 13:06 clear. Since the first 429 at 02:08,
  only ~55 GB of big video went in over 14.5 h. Everything else (~100 GB, 3,600+ files) went
  in without trouble.
  - `BigVideoPace.realistic_gb_per_hour()` is used **for estimates only**. The pace itself is
    unchanged. It records kv `big_video_first_limit` (time of the first concurrent-write
    episode) and `big_video_bytes_since_limit`. From 6 h after the first limit it uses the
    observed GB/h, gaps included. Before that it assumes `ESTIMATE_GB_PER_DAY` = 80. It is
    capped by the current pace.
  - `time_left()` and `planner.estimate()` (new `big_video_bytes` and `big_video_seconds`,
    included in `estimated_seconds`) use it. The pre-upload estimate row says when very large
    videos set the pace.
  - UI text: the pace reason now reads "Google lets in only about N GB of very large videos a
    day (a limit on Google's side)". The waiting and pacing cards say plainly that nothing is
    wrong with the computer, the internet or the files.
  - Order: big videos already go last (`_order_sql`: photos, then videos by size band; ≥1 GB
    is the last band). No change needed.
  - Tests: `test_time_left_uses_what_google_really_let_in`.
  - Tester on eb54c89 (16:43) reported, now fixed: (1) the "Google accepts about N GB…"
    clause appeared twice; the pacing line now only says "X of large videos are uploaded and
    waiting for Google to add them". (2) The estimate said 7 h while only 13.9 GB was left:
    `big_remaining_bytes` counted whole split files. `_big_remaining()` now subtracts pieces
    already done. (3) "Add however long Google's current pause lasts" was missing outside
    waiting_google; it now also shows while kv `google_limit_since` is set. (4) A restart
    mid-episode halved the pace again (8 → 4). `slow_down()` now runs only when no episode
    is recorded in `google_limit_since`. Test:
    `test_restart_during_a_google_limit_does_not_halve_the_pace_again`.
  - The step-card badge fix is confirmed on the tester's Chrome 159.

- **2026-12-18 ~16:00 (build session).** Overall time-left estimate, and a step-card badge fix.
  - `uploader.time_left()` (called in `app.build_state`, key `time_left`) takes the slowest of
    three things:
    - connection speed: remaining bytes ÷ live speed, or `avg_upload_bps` when not uploading;
    - large-video pace: `big_remaining_bytes` (remaining files of 1 GB or more, from
      `reports.summary()["big_remaining"]`) ÷ `BigVideoPace.rate_gb()`;
    - Google's daily request limit: about files + bytes/chunk + files/50 requests, against
      today's remaining quota, then the full limit each day after the midnight-Pacific reset.
  - It returns `seconds`, `finish_at`, `by` (speed | pace | quota), `rate_gb_per_hour` and
    `google_pause`. A pause Google is imposing now has no known end, so the screen adds
    "Add however long Google's current pause lasts" instead of guessing.
  - UI: `leftText()` in app.js, shown in the simple view's hint (every phase, including the
    waiting-for-Google card) and in the detailed big-progress line. It replaces "left at this
    speed", which ignored the delays.
  - Note: for ~300k+ small files, the daily request limit (10,000/day) is the long pole: about
    30+ days. The estimate shows this honestly.
  - Step cards: the round number badge now sits absolutely in a fixed 68 px left column
    (9497578). The tester's Windows Chrome showed the badge over the text and I couldn't
    reproduce it; ask the tester to confirm it's fixed and give their Chrome version, zoom,
    font size and extensions (e.g. Dark Reader).
  - Test: test_fidelity::test_time_left_counts_speed_pace_and_daily_limit.

- **2026-12-18 ~14:00 (build session).** The concurrent-write limit cleared at 13:06 after
  218 min.
  - One 7.84 GB part went in, then the very next big item got the 429 again, 1 s later.
  - Pattern: after each clear, about one big item (2.8–7.8 GB) gets in and the limit re-arms.
    Over ~11 h, Google accepted only ~55 GB of big video after the first bursts, so the
    sustained rate looks like ~2–8 GB/h.
  - Fixes: (1) bug: hours spent blocked counted as "calm" and raised the pace at the moment
    of clearing. Now `big_video_calm_since` resets when the limit clears. (2) BigVideoPace
    MIN_GB lowered from 5 to 2.
  - Remaining in the test: part 3 (7.59 GB, token 01:04; the 20 h re-upload is due ~21:04 if
    still blocked) and part 8 (6.33 GB).
  - **For the real 2 TB:** expect large videos (≥1 GB) to go in at a few GB per hour once
    Google's limit kicks in. Tell the owner/client the realistic timeline, and consider
    showing an estimated finish date based on the learned pace.

- **2026-12-18 (build session). Clearer "waiting for Google" screen** (owner's request: the
  client must see that Photo Mover is still working during Google's limit).
  - Simple view, phase `waiting_google`: title "Still working — waiting for Google", a plain
    explanation, and a live line updated every second over SSE: "Waiting 1 h 11 min so far ·
    checked with Google 14 times · last check 3 min ago · next check in 6 min · N of M items
    already safe".
  - The data comes from `Uploader.limit_info()` (snapshot field `limit`).
  - The `pacing` phase got a reassuring message too, and the detailed view shows the same
    live line.

- **2026-12-18 ~11:00 (build session).** The drive fix (f4bb1ca) was confirmed on WSL.
  - The concurrent-write 429 re-armed at ~09:28 right after ONE 2.76 GB create, about 150 GB
    into the day. It was still active at 10:56 on the last 3 parts (~21.8 GB).
  - Episodes so far: 02:08 (~5.7 h), 08:12, 09:28.
  - Working theory: a rolling volume budget per user (rclone users report ~50–60 GB/day),
    not just bursts. BigVideoPace halves on each episode (20 → 10 → 5 GB/h).
  - Waiting for the `google_limit_over` time from this episode. If it lasts many hours again,
    consider a daily GB budget (for example 50–100 GB per 24 h) on top of the hourly pace, and
    show the user a realistic finish date for video-heavy libraries.

- **2026-12-18 afternoon (build session).** WSL blocker fixed: "Plug in your drive" appeared
  although /mnt/c and /mnt/d were mounted.
  - Cause: the non-Mac fallback drive id hashes `mount|st_dev`, and the WSL VM restart gave
    the 9p mounts new st_dev numbers.
  - Fix: `mac.locate_volume` now accepts a `PATH-` id when the stored `last_mount_point`
    exists, keeping the stored id. Files are still size/date-checked before upload. Macs use
    diskutil's VolumeUUID and are unaffected.
  - Test added: `test_mac.py::test_fallback_drive_id_survives_a_changed_device_number`.
  - **Follow-up (not done):** when the only remaining work is creating already-uploaded
    items (uploaded_bytes), the UI should not require the drive to be connected.

- **2026-12-18 midday (build session). Large videos are now paced by volume.**
  - **The evidence.** The concurrent-write 429 came back at 08:12, after ~45 GB of big items
    were created in 20 min, one per request. It then hit every item in turn, so it is
    account-wide and not one stuck item. Research by the tester: Google publishes no number;
    rclone users see the same error, often clearing after 2–3 h; one reports ~50–60 GB/day.
  - **Why volume, not request count.** Our data points to volume: the 18h hour had ~63
    batchCreates with 13 GB and no trouble, while the 08:12 episode followed only ~15
    requests carrying 45 GB.
  - **What was built.** `uploader.BigVideoPace` adds items of 1 GB or more (`BIG_CREATE_BYTES`)
    at most N GB per rolling hour.
    - N starts at 20 GB. It halves on each concurrent-write episode (minimum 5) and rises 5 GB
      after 3 calm hours (maximum 60).
    - State lives in kv: `big_video_gb_per_hour`, `big_video_recent`, `big_video_calm_since`.
    - Big items are grouped up to 10 GB per batchCreate (`BIG_BATCH_MAX_BYTES`). Small items
      are never held back.
    - Big uploads pause when more than 2 hours' worth of big items is waiting to be created,
      so tokens don't age.
    - When only paced items remain, the phase is `pacing`. The snapshot field `pacing` gives
      the UI its "Google accepts about N GB of large videos per hour… X waiting, about Y" text.
  - The fixed 60 s gap and the "one big item per request" rule are gone (replaced by the pace).
  - **Open:** tune START_GB from real runs. If the 429 still appears at 20 GB/h, the pace
    halves by itself.

- **2026-12-18 07:55 (build session).** The tester installed 4990576 at 07:50. The
  concurrent-write 429 had repeated every 600 s until then.
  - After sign-in, the run restarted at 07:51:32 with no 429s since. Big items are being
    created one at a time; the ledger went from 104.6 to 121.2 GB.
  - We can't tell whether Google's lock simply expired (about 5¾ h after it began) or the
    one-big-item-per-request change avoided it. Keep the change either way.
  - Still open: whether the 502-marked parts 3/4 of file 317 go through on their old tokens.
    Then the end-of-run report.

- **2026-12-18, after the concurrent-write finding (build session).** The trigger was ONE
  batchCreate at 02:07:34 holding 5 large videos (about 24.5 GB). The first 429 came 77 s
  later. An earlier create with 2 pieces (11.6 GB) did not trigger it. Changes:
  - Items of 1 GB or more (`BIG_CREATE_BYTES`) go one per batchCreate, with
    `BIG_CREATE_GAP_S` (60 s) after each.
  - A batch that gets a 429 goes to the BACK of the create queue, so one stuck item can't
    block the rest. Each 429 log line names the batch's items (kind, id, size), which tells us
    whether one particular item is the problem.
  - The screen says "Google is still busy with earlier uploads…" for concurrent-write 429s.
  - The start of the limit is kept in kv `google_limit_since`, so the "for N min so far" text
    stays right after restarts. It is cleared when a create succeeds.

  The user said most of the videos play. Open idea from the tester: parts 3 and 4 of file
  317 carry an old HTTP 502 error. If the log shows the 429s are always on those, re-upload
  them for new tokens. Not done yet, because the data comes first.

- **2026-12-18 morning (build session).** The 429 is now identified. The 6eecccb log line read:
  "RESOURCE_EXHAUSTED: Quota exceeded for quota 'concurrent write request' of service
  'photoslibrary.googleapis.com'". That is Google's per-user concurrent-write limit, not the
  daily quota. On 2026-12-17 Pacific the ledger counted 4,833 requests, under half of 10,000.
  - Our creates are already serial: one batch-create thread, as Google's upload guide asks.
  - The limit started at 02:08, right after the only creates of that hour (two big video
    pieces, 18.2 GB). It lasted more than 4 h, through two app restarts and a WSL restart.
  - Leading guess: Google is still processing those huge video items server-side and counts
    that as an ongoing write.
  - The tester was asked for: which items were created between 01:30 and 02:09; whether the
    2 'uploading' rows have open resumable sessions; and whether the pieces still show as
    "processing" on photos.google.com.
  - If confirmed, the plan is: after creating very large videos, expect this 429, wait
    without extra write attempts, and say so on screen. Do not bisect with extra creates.
  - Auto-resume after sign-in was confirmed working: it started 16 s after sign-in.

- **2026-12-18, overnight test results and fixes (build session).** Tester on c733b13:
  - 3,618 files (104.6 GB) done, 0 failed.
  - Both videos over 10 GB were split and uploaded.
  - Network blips recovered by themselves.
  - **Blocker:** from 02:08 to 05:06, every batchCreate returned 429 ("rate"), backing off up
    to 600 s, with no progress and nothing shown on screen.
  - WSL itself was then updated by Windows Update, which killed the VM. That was logged
    cleanly; it is WSL-only, so no code fix.

  Fixes in this commit:
  - (a) ApiError now carries `detail` (Google's status + reasons), and every 429 on create is
    logged at WARNING with HTTP status, detail and message.
  - (b) From `CREATE_RATE_SHOW` (2 min) on, the wait is shown on screen as `waiting_google`
    with the next try time. The uploader also stops sending more bytes meanwhile, so tokens
    don't pile up.
  - (c) A `google_limit_over` event is logged when creates work again.
  - (d) The diagnostics zip hides file, folder and album names by default (`privacy.py`,
    salted codes; `diagnostics --with-names` to keep them).

  **Open question:** what Google's 429 actually was. Ask the tester for the new log line
  "Google is limiting new items (HTTP 429, ...)" the next time it happens. If it turns out
  to be a daily per-user limit with a known reset, treat it like `daily_limit`. Creating items
  without an album would not help: the 429 was on batchCreate itself.

- **2026-12-18, later (build session).** Mac CI green on 9e4d056 and 029083b. The tester
  installed c733b13:
  - the WSL keep-alive works;
  - auto-resume after a new sign-in works;
  - prepare-ahead started splitting at run start;
  - ledger at that point: done 3,605 (57.3 GB), 4 big videos waiting, 0 failed.

  Waiting for the tester's report on big-video pieces and on Quit ending the keep-alive.

- **2026-12-18 (build session, owner's account).**
  - Big videos are now split ahead of their turn (029083b): `uploader._prepare_loop`,
    setting `prepare_ahead_pieces`, test
    `test_big_video_pieces_are_prepared_ahead_and_reused`.
  - Auto-resume shows "Sign in to continue" and never gives up while waiting for the person
    (9e4d056).
  - WSL keep-alive added (9e4d056).
  - The Terminal window closes itself after a background start (9cc8191).
  - Added this CLAUDE.md and `scripts/dev_ui_fake_google.py`.
  - The full suite passed apart from one timing race in `test_background`, which was fixed
    and re-run. Mac CI was green as of 13b336e.
  - The tester was mid-way through a large real upload on 0ab5d7a (about 3,600 files and
    46 GB done, 0 failures, a few big videos left). They will update after it finishes.
  - Next: wait for the tester's results on the items in roadmap #2, then work through the
    roadmap.
