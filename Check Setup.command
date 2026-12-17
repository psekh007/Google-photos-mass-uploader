#!/bin/bash
# Double-click to run Photo Mover's setup checks and self-test, then make a
# diagnostics file you can send to whoever is helping you.
unset CDPATH
DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
export PM_NO_PAUSE=1
bash "$DIR/Photo Mover.command" doctor < /dev/null
echo
echo "------------------------------------------------------------"
echo " Self-test (creates fake photos in ~/PhotoMover/selftest)"
echo "------------------------------------------------------------"
bash "$DIR/Photo Mover.command" selftest < /dev/null
echo
bash "$DIR/Photo Mover.command" diagnostics < /dev/null
echo
read -r -p "Press Return to close this window. " _
