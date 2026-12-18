#!/bin/bash
# Photo Mover: one-click Mac test, for a helper with no photos, no drive and no Google account.
# Double-click it (keep it next to "Photo Mover.app"). It takes about 15 minutes, uses only
# Photo Mover's built-in pretend Google, cleans up after itself, and leaves ONE zip file on the
# Desktop to send back.
cd "$(dirname "$0")" || exit 1
KIT="$(pwd -P)"
APP="$KIT/Photo Mover.app"
STAMP="$(date +%Y-%m-%d_%H%M)"
NAME="Photo Mover test results $STAMP"
OUT="$HOME/Desktop/$NAME"
AGENT="$HOME/Library/LaunchAgents/app.photomover.resume.plist"
TEST_APP="$HOME/Applications/Photo Mover.app"

clear
echo "=============================================================="
echo "  Photo Mover - Mac test"
echo "=============================================================="
echo "This tests Photo Mover on this Mac. It needs no photos, no drive"
echo "and no Google account, and uploads nothing anywhere."
echo "It takes about 15 minutes. Please keep the Mac awake and online."
echo
echo "If the Mac asks for permission (files on a removable volume,"
echo "the Desktop folder, notifications), please click Allow / OK."
echo "A browser tab and the Photo Mover window will open and close"
echo "by themselves; that's part of the test."
echo "=============================================================="
echo

if [ ! -d "$APP" ]; then
    echo "Photo Mover.app must be in the same folder as this file."
    echo "Unzip the whole kit, then double-click 'Run Mac Test' again."
    read -r -p "Press Return to close. " _
    exit 1
fi

# Remember what was here before, so the clean-up removes only what the test added.
HAD_HOME=0; [ -e "$HOME/PhotoMover" ] && HAD_HOME=1
HAD_AGENT=0; [ -e "$AGENT" ] && HAD_AGENT=1
HAD_TEST_APP=0; [ -e "$TEST_APP" ] && HAD_TEST_APP=1

mkdir -p "$OUT" || { echo "Could not write to the Desktop."; read -r -p "Press Return. " _; exit 1; }
caffeinate -dims -w $$ >/dev/null 2>&1 &

# A copy of the app in your own Applications folder, as the client would have it (removed after).
APP_ARG="$APP"
if [ $HAD_TEST_APP -eq 0 ]; then
    mkdir -p "$HOME/Applications" && ditto "$APP" "$TEST_APP" && xattr -dr com.apple.quarantine "$TEST_APP" 2>/dev/null
    [ -d "$TEST_APP" ] && APP_ARG="$TEST_APP"
fi
xattr -p com.apple.quarantine "$APP" > "$OUT/kit-quarantine.txt" 2>&1

export PM_NO_PAUSE=1 PM_KIT=1
bash "$APP/Contents/Resources/app/Photo Mover.command" mactest --out "$OUT" --app "$APP_ARG" 2>&1 | tee "$OUT/terminal.txt"
STATUS=${PIPESTATUS[0]}
cp "$HOME/PhotoMover/logs/launcher.log" "$HOME/PhotoMover/logs/app-start.log" "$OUT/" 2>/dev/null

echo
echo "Cleaning up..."
osascript -e 'quit app "Photo Mover"' >/dev/null 2>&1
if [ $HAD_AGENT -eq 0 ] && [ -e "$AGENT" ]; then
    launchctl bootout "gui/$(id -u)" "$AGENT" >/dev/null 2>&1
    rm -f "$AGENT"
fi
[ $HAD_TEST_APP -eq 0 ] && rm -rf "$TEST_APP"
[ $HAD_HOME -eq 0 ] && rm -rf "$HOME/PhotoMover"

# The helper's name must not travel with the results.
for f in "$OUT"/*.txt "$OUT"/*.log "$OUT"/*.json; do
    [ -f "$f" ] || continue
    sed -i '' -e "s#$HOME#~#g" -e "s#/Users/$USER#~#g" "$f" 2>/dev/null
done

(cd "$HOME/Desktop" && ditto -c -k --keepParent "$NAME" "$NAME.zip") && rm -rf "$OUT"
echo
echo "=============================================================="
if [ "$STATUS" -eq 0 ]; then echo "  Test finished: PASSED"; else echo "  Test finished: some checks FAILED (that's what we need to know)"; fi
echo
echo "  Please send this file back:"
echo "  Desktop / $NAME.zip"
echo
echo "  Everything else the test made has been removed."
echo "=============================================================="
open -R "$HOME/Desktop/$NAME.zip" >/dev/null 2>&1
read -r -p "Press Return to close this window. " _ || true
exit 0
