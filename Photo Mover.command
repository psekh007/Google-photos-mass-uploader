#!/bin/bash
# ---------------------------------------------------------------------------
#  Photo Mover launcher. Double-click this file in Finder to start.
#
#  First run: downloads a private copy of "uv" (a tool that installs the right
#  Python and packages) and the helper tools exiftool and ffmpeg. Everything it
#  installs goes into ~/PhotoMover (tools, python, venv, uv-cache); this app
#  folder itself is never written to. Nothing needs to be installed by hand.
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
echo "  Photo Mover   (version: $(head -n1 "$(dirname -- "$0")/VERSION" 2>/dev/null | cut -c1-40))"
echo "=============================================================="
log "launcher start: version=$(head -n1 "$APP_DIR/VERSION" 2>/dev/null) dir=$APP_DIR args=$* macOS=$(sw_vers -productVersion 2>/dev/null) arch=$(uname -m)"

cd "$APP_DIR" || {
    echo "Cannot open the Photo Mover folder: $APP_DIR"
    echo "If it is in Downloads, Desktop or Documents, move it into your home folder"
    echo "(Finder: Go menu > Home) and double-click 'Photo Mover.command' there."
    pause_and_exit 1
}

if [ "$(uname)" != "Darwin" ] && ! grep -qi microsoft /proc/version 2>/dev/null; then
    echo "Note: this launcher is meant for macOS (continuing anyway)."
fi
# Test mode on a Windows PC (WSL): drives are under /mnt (D: is /mnt/d), there is no Keychain (the
# Google sign-in is then kept in memory only). Links open in the Windows browser (see mac.open_url).
if [ "$(uname)" = "Linux" ] && grep -qi microsoft /proc/version 2>/dev/null; then
    echo "Windows test mode: drives are under /mnt (for example D: is /mnt/d)."
    export PHOTOMOVER_VOLUMES_ROOT="${PHOTOMOVER_VOLUMES_ROOT:-/mnt}"
    export PHOTOMOVER_MEMORY_KEYRING=1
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

# ---------------------------------------------------------------- helper tools
# exiftool and ffmpeg are installed automatically (checked downloads, into
# ~/PhotoMover/tools). Photo Mover still starts if this fails.
if [ -z "$PM_SKIP_TOOLS" ]; then
    bash "$APP_DIR/photomover/scripts/install_tools.sh" "$TOOLS_DIR" "$LAUNCH_LOG"
fi
export PATH="$PATH:$TOOLS_DIR/bin:$TOOLS_DIR/Image-ExifTool-13.69"

# ---------------------------------------------------------------- run
echo
if [ "$1" = "--app-window" ]; then
    # Photo Mover.app: background server + the app's own window (this process stays the window).
    exec "$UV" run --frozen --no-dev python -m photomover --background --window
fi
if [ "$1" = "--app-login" ]; then
    exec "$UV" run --frozen --no-dev python -m photomover --background --only-if-interrupted --no-browser
fi
if [ $# -eq 0 ]; then
    # The normal start: Photo Mover runs in the background, so closing this window (or the
    # browser) never stops an upload. Only Quit inside Photo Mover does.
    "$UV" run --frozen --no-dev python -m photomover --background
    status=$?
    log "background start exited with status $status"
    if [ $status -eq 0 ]; then
        echo
        echo "This window can be closed now."
        # Windows test mode: WSL stops Ubuntu (and Photo Mover with it) seconds after its last
        # window closes. Keep it running with a hidden helper that ends by itself once Photo Mover
        # has quit (its running.flag is removed on a clean exit).
        if [ -n "${WSL_DISTRO_NAME:-}" ] && command -v powershell.exe >/dev/null 2>&1 \
                && ! pgrep -f "pm-keepalive" >/dev/null 2>&1; then
            flag="${PHOTOMOVER_HOME:-$HOME/PhotoMover}/running.flag"
            loop="while [ -f $flag ]; do sleep 30; done # pm-keepalive"
            powershell.exe -NoProfile -WindowStyle Hidden -Command \
                "Start-Process wsl.exe -WindowStyle Hidden -ArgumentList '-d','$WSL_DISTRO_NAME','-e','sh','-c','\"$loop\"'" \
                >/dev/null 2>&1 || true
        fi
        # In macOS Terminal, close this window by itself a moment after the script ends
        # (only this window, found by its tty; never other Terminal windows).
        if [ "$(uname)" = "Darwin" ] && [ "${TERM_PROGRAM:-}" = "Apple_Terminal" ]; then
            my_tty=$(tty 2>/dev/null)
            case "$my_tty" in
                /dev/tty*)
                    nohup sh -c "sleep 2; osascript -e 'tell application \"Terminal\" to close (every window whose tty of selected tab is \"$my_tty\")'" >/dev/null 2>&1 &
                    ;;
            esac
        fi
        exit 0
    fi
    pause_and_exit $status
fi
"$UV" run --frozen --no-dev python -m photomover "$@"
status=$?
log "photomover exited with status $status"
echo
if [ $status -ne 0 ] && [ $status -ne 130 ] && [ -z "$PM_KIT" ]; then
    echo "Photo Mover stopped with an error (code $status)."
    echo "Logs are in: $HOME/PhotoMover/logs"
    echo "To check the setup, run:  \"$0\" doctor"
fi
pause_and_exit $status
