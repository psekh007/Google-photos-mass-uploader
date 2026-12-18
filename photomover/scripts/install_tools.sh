#!/bin/bash
# ---------------------------------------------------------------------------
#  Installs Photo Mover's two helper tools into ~/PhotoMover/tools when they
#  are missing:
#     exiftool 13.69  (reads/fixes dates in RAW photos and videos; runs on the
#                      Mac's built-in perl)
#     ffmpeg/ffprobe 9.1 (splits videos over 10 GB, reads video lengths)
#  Every download is checked against a fixed SHA-256 before it is used, so a
#  bad or tampered file is thrown away. Nothing outside ~/PhotoMover/tools is
#  touched, no password is needed, and a failure never stops Photo Mover:
#  the app works without these tools (it says what it cannot do).
#
#  Usage: bash install_tools.sh TOOLS_DIR [LOG_FILE]
#  Bash 3.2 compatible (the version macOS ships).
# ---------------------------------------------------------------------------

TOOLS_DIR="${1:?tools dir}"
LOG_FILE="${2:-/dev/null}"
EXIF_VER="13.69"
EXIF_SHA="6426f72d4c1e4f5893f0d00da7b4131512c31722bed07fc15f189f50b2c9af36"
EXIF_URLS="https://sourceforge.net/projects/exiftool/files/Image-ExifTool-${EXIF_VER}.tar.gz/download https://exiftool.org/Image-ExifTool-${EXIF_VER}.tar.gz"
FF_BASE="https://ffmpeg.martin-riedl.de/download/macos"
FF_ARM_DIR="arm64/1795207104_9.1"
FF_ARM_FFMPEG_SHA="1f66e9a690a7f1c9e60b012379f8869c11818d1797f45b21dbb2f2564ba61ae1"
FF_ARM_FFPROBE_SHA="6ef2df5f575042923a28537ab37adf936f28bf3e7b85de23a1447ed447ec1dbd"
FF_X86_DIR="amd64/1795212433_9.1"
FF_X86_FFMPEG_SHA="35b3d82cccc2c1d644d49d15f5e57eb913a08ef68f798042c90eecec62c51f1e"
FF_X86_FFPROBE_SHA="41ca7b7cba7992e33f1da3f1bf54db8ec103a4d387b1bfac3162062e8b1074ad"

EXIF_HOME="$TOOLS_DIR/Image-ExifTool-$EXIF_VER"
BIN="$TOOLS_DIR/bin"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') tools: $*" >> "$LOG_FILE"; }
say() { echo "$*"; log "$*"; }

sha256_of() {
    if command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    elif command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        echo "no-sha-tool"
    fi
}

# fetch DEST SHA URL [URL...]: download to DEST and keep it only if the hash matches.
fetch() {
    dest="$1"; want="$2"; shift 2
    for url in "$@"; do
        rm -f "$dest"
        # Give up on a stalled transfer (under 20 KB/s for 30 s) instead of holding up the app.
        if curl -fsSL --retry 3 --retry-delay 5 --retry-all-errors --retry-max-time 120 --connect-timeout 15 --speed-limit 20000 --speed-time 30 \
                --max-time 900 -o "$dest" "$url" >> "$LOG_FILE" 2>&1; then
            got="$(sha256_of "$dest")"
            if [ "$got" = "$want" ]; then
                log "downloaded $url (sha256 ok)"
                return 0
            fi
            log "checksum mismatch for $url: got $got"
        else
            log "download failed: $url"
        fi
    done
    rm -f "$dest"
    return 1
}

have_exiftool() {
    [ -n "$PM_TOOLS_FORCE" ] && return 1   # tests only
    command -v exiftool >/dev/null 2>&1 && return 0
    [ -x /opt/homebrew/bin/exiftool ] || [ -x /usr/local/bin/exiftool ] || [ -x "$EXIF_HOME/exiftool" ]
}
have_ff() {  # $1 = ffmpeg or ffprobe
    [ -n "$PM_TOOLS_FORCE" ] && [ ! -x "$BIN/$1" ] && return 1   # tests only
    command -v "$1" >/dev/null 2>&1 && return 0
    [ -x "/opt/homebrew/bin/$1" ] || [ -x "/usr/local/bin/$1" ] || [ -x "$BIN/$1" ]
}

mkdir -p "$TOOLS_DIR" "$BIN" || exit 0

# Nothing missing: done (the usual case after the first start).
if have_exiftool && have_ff ffmpeg && have_ff ffprobe; then exit 0; fi

# One installer at a time (two Photo Mover windows started together). A lock older than an hour is
# left over from a closed window and is taken over.
LOCK="$TOOLS_DIR/.install.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
    if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +60 2>/dev/null)" ]; then
        rm -rf "$LOCK"; mkdir "$LOCK" 2>/dev/null || exit 0
    else
        log "another install is running; skipped"
        exit 0
    fi
fi
rm -rf "$TOOLS_DIR"/.install.?????? 2>/dev/null   # leftovers of an interrupted earlier try
WORK="$(mktemp -d "$TOOLS_DIR/.install.XXXXXX" 2>/dev/null)" || { rmdir "$LOCK"; exit 0; }
trap 'rm -rf "$WORK" "$LOCK"' EXIT

# Offline (or a hotel Wi-Fi login page): say so once instead of waiting on every download.
if ! curl -fsS -o /dev/null --connect-timeout 8 --max-time 15 "https://sourceforge.net/" >> "$LOG_FILE" 2>&1 \
   && ! curl -fsS -o /dev/null --connect-timeout 8 --max-time 15 "https://ffmpeg.martin-riedl.de/" >> "$LOG_FILE" 2>&1; then
    say "  Helper tools not installed yet (no internet). Photo Mover works without them; it tries again next start."
    exit 0
fi

# ------------------------------------------------------------------ exiftool
if ! have_exiftool; then
    if [ ! -x /usr/bin/perl ] && ! command -v perl >/dev/null 2>&1; then
        say "  exiftool: skipped (this Mac has no perl)."
    else
        echo "Installing exiftool (one time, about 7 MB)..."
        if fetch "$WORK/exiftool.tar.gz" "$EXIF_SHA" $EXIF_URLS \
           && mkdir -p "$WORK/x" && tar -xzf "$WORK/exiftool.tar.gz" -C "$WORK/x" >> "$LOG_FILE" 2>&1 \
           && [ -f "$WORK/x/Image-ExifTool-$EXIF_VER/exiftool" ]; then
            rm -rf "$EXIF_HOME"
            mv "$WORK/x/Image-ExifTool-$EXIF_VER" "$EXIF_HOME" && chmod +x "$EXIF_HOME/exiftool"
            # (the lock above makes sure no other installer is moving a copy into place now)
            if [ "$(perl "$EXIF_HOME/exiftool" -ver 2>>"$LOG_FILE")" = "$EXIF_VER" ]; then
                say "  exiftool $EXIF_VER installed."
            else
                say "  exiftool was downloaded but would not run; Photo Mover will work without it."
                rm -rf "$EXIF_HOME"
            fi
        else
            say "  Could not download exiftool (no internet?). Photo Mover works without it; it will try again next start."
        fi
    fi
fi

# ------------------------------------------------------------------ ffmpeg + ffprobe
if ! have_ff ffmpeg || ! have_ff ffprobe; then
    if [ "$(uname)" != "Darwin" ] && [ -z "$PM_TOOLS_ANY_OS" ]; then
        log "ffmpeg: not macOS, skipped"
    else
        case "$(uname -m)" in
            arm64) dir="$FF_ARM_DIR"; sha_mpeg="$FF_ARM_FFMPEG_SHA"; sha_probe="$FF_ARM_FFPROBE_SHA" ;;
            *)     dir="$FF_X86_DIR"; sha_mpeg="$FF_X86_FFMPEG_SHA"; sha_probe="$FF_X86_FFPROBE_SHA" ;;
        esac
        echo "Installing ffmpeg (one time, about 60 MB; used only for very large videos)..."
        ok=1
        for pair in "ffmpeg:$sha_mpeg" "ffprobe:$sha_probe"; do
            name="${pair%%:*}"; sha="${pair#*:}"
            have_ff "$name" && continue
            if fetch "$WORK/$name.zip" "$sha" "$FF_BASE/$dir/$name.zip" \
               && rm -rf "$WORK/u" && mkdir -p "$WORK/u" \
               && unzip -o -q "$WORK/$name.zip" -d "$WORK/u" >> "$LOG_FILE" 2>&1 \
               && [ -f "$WORK/u/$name" ]; then
                chmod +x "$WORK/u/$name"
                mv -f "$WORK/u/$name" "$BIN/$name"
                if [ "$(uname)" = "Darwin" ] && ! "$BIN/$name" -version >/dev/null 2>>"$LOG_FILE"; then
                    log "$name would not run; removed"
                    rm -f "$BIN/$name"
                    ok=0
                fi
            else
                ok=0
            fi
        done
        if [ $ok = 1 ]; then
            say "  ffmpeg installed."
        else
            say "  Could not install ffmpeg (no internet?). Only needed for videos over 10 GB; it will try again next start."
        fi
    fi
fi
exit 0
