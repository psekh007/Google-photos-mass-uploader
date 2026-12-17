#!/bin/bash
# ---------------------------------------------------------------------------
#  Photo Mover launcher. Double-click this file in Finder to start.
#
#  First run: downloads a private copy of "uv" (a tool that installs the right
#  Python and packages). Everything it installs goes into ~/PhotoMover (tools,
#  python, venv, uv-cache); this app folder itself is never written to.
#
#  Extra commands (run from Terminal):
#     "./Photo Mover.command" doctor      check the setup
#     "./Photo Mover.command" selftest    test the whole scanner on fake photos
#     "./Photo Mover.command" --cli /Volumes/Drive/Photos   terminal-only scan
# ---------------------------------------------------------------------------

UV_VERSION="0.11.32"
# Settings from the person's own shell setup (conda, pyenv, ...) must not leak into Photo Mover.
unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONSAFEPATH VIRTUAL_ENV CONDA_PREFIX CDPATH \
      UV_PYTHON UV_INDEX_URL UV_EXTRA_INDEX_URL UV_DEFAULT_INDEX UV_INDEX UV_CONFIG_FILE UV_OFFLINE
APP_DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
TOOLS_DIR="$HOME/PhotoMover/tools"
UV="$TOOLS_DIR/uv"
LAUNCH_LOG="$HOME/PhotoMover/logs/launcher.log"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
export UV_PYTHON_PREFERENCE="only-managed"   # never use (or break) any system Python
export UV_NO_PROGRESS=1
# Keep every installed file on the Mac's own disk, outside the app folder (which might be on a USB drive).
export UV_PROJECT_ENVIRONMENT="$HOME/PhotoMover/venv"
export UV_CACHE_DIR="$HOME/PhotoMover/uv-cache"
export UV_PYTHON_INSTALL_DIR="$HOME/PhotoMover/python"
export PYTHONDONTWRITEBYTECODE=1

mkdir -p "$HOME/PhotoMover/logs" "$TOOLS_DIR"

pause_and_exit() {
    if [ -z "$PM_NO_PAUSE" ]; then
        echo
        read -r -p "Press Return to close this window. " _
    fi
    exit "${1:-1}"
}

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LAUNCH_LOG"; }

[ -z "$PM_NO_PAUSE" ] && clear 2>/dev/null
echo "=============================================================="
echo "  Photo Mover"
echo "=============================================================="
log "launcher start: dir=$APP_DIR args=$* macOS=$(sw_vers -productVersion 2>/dev/null) arch=$(uname -m)"

cd "$APP_DIR" || {
    echo "Cannot open the Photo Mover folder: $APP_DIR"
    echo "If it is in Downloads, Desktop or Documents, move it into your home folder"
    echo "(Finder: Go menu > Home) and double-click 'Photo Mover.command' there."
    pause_and_exit 1
}

if [ "$(uname)" != "Darwin" ]; then
    echo "Note: this launcher is meant for macOS (continuing anyway)."
fi

case "$APP_DIR" in
    /Volumes/*)
        echo "Photo Mover is being run from an external drive:"
        echo "    $APP_DIR"
        echo
        echo "To make sure nothing is ever written to your photo drive, please copy the"
        echo "whole Photo Mover folder into your home folder first (for example drag it"
        echo "onto your user folder in Finder), then double-click it there."
        log "refused: app dir on external volume $APP_DIR"
        pause_and_exit 1
        ;;
esac

if ! ls "$APP_DIR" >/dev/null 2>&1; then
    echo "macOS blocked Terminal from opening this folder:"
    echo "    $APP_DIR"
    echo
    echo "Move the whole photo-mover folder into your home folder (in Finder: Go menu >"
    echo "Home, or Shift-Command-H) and double-click 'Photo Mover.command' there."
    log "refused: cannot list app dir (privacy permission) $APP_DIR"
    pause_and_exit 1
fi

if [ ! -f "$APP_DIR/pyproject.toml" ] || [ ! -d "$APP_DIR/photomover" ]; then
    echo "This file must stay inside the Photo Mover folder (next to the 'photomover' folder)."
    pause_and_exit 1
fi

# ---------------------------------------------------------------- uv
if [ ! -x "$UV" ] || ! "$UV" --version 2>/dev/null | grep -q "$UV_VERSION"; then
    echo
    echo "First-time setup: downloading the installer helper (about 30 MB)..."
    log "installing uv $UV_VERSION"
    if ! curl -LsSf "https://astral.sh/uv/$UV_VERSION/install.sh" -o "$TOOLS_DIR/uv-install.sh"; then
        echo
        echo "Could not download the installer. Check that the Mac is online"
        echo "(open https://astral.sh in Safari to test), then double-click again."
        log "uv download failed"
        pause_and_exit 1
    fi
    if ! UV_UNMANAGED_INSTALL="$TOOLS_DIR" sh "$TOOLS_DIR/uv-install.sh" >> "$LAUNCH_LOG" 2>&1; then
        echo "Installing the helper failed. Details: $LAUNCH_LOG"
        pause_and_exit 1
    fi
fi
if ! "$UV" --version >/dev/null 2>&1; then
    echo "The helper tool could not start. Details: $LAUNCH_LOG"
    log "uv not runnable"
    pause_and_exit 1
fi

# ---------------------------------------------------------------- Python + packages
echo "Checking Python and packages (the first run takes a minute)..."
if ! "$UV" sync --frozen --no-dev >> "$LAUNCH_LOG" 2>&1; then
    echo "Retrying package setup..."
    rm -rf "$UV_PROJECT_ENVIRONMENT"
    if ! "$UV" sync --frozen --no-dev 2>&1 | tee -a "$LAUNCH_LOG"; then
        echo
        echo "Could not set up Python packages. Check the internet connection and try again."
        echo "Details: $LAUNCH_LOG"
        pause_and_exit 1
    fi
fi

# ---------------------------------------------------------------- optional tools hint
if ! command -v exiftool >/dev/null 2>&1; then
    echo
    echo "Tip: for full RAW/video support, install exiftool and ffmpeg:"
    if command -v brew >/dev/null 2>&1; then
        echo "     brew install exiftool ffmpeg"
    else
        echo "     1) install Homebrew from https://brew.sh   2) brew install exiftool ffmpeg"
    fi
    echo "     (Photo Mover works without them; the Help screen explains more.)"
fi

# ---------------------------------------------------------------- run
echo
"$UV" run --frozen --no-dev python -m photomover "$@"
status=$?
log "photomover exited with status $status"
echo
if [ $status -ne 0 ] && [ $status -ne 130 ]; then
    echo "Photo Mover stopped with an error (code $status)."
    echo "Logs are in: $HOME/PhotoMover/logs"
    echo "To check the setup, run:  \"$0\" doctor"
fi
pause_and_exit $status
