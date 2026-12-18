# Installing Photo Mover on a Mac

1. **Unzip** `Photo-Mover-mac.zip` (double-click it). You get **Photo Mover.app**.
2. **Drag Photo Mover.app into the Applications folder.**
3. **Open it** from Applications (double-click).

The first start sets itself up (a few minutes, needs internet). A notification says so, and the
Photo Mover window opens by itself when it's ready.

**Before you start:** the Mac needs about **40–50 GB of free disk space** (very large videos are cut
into pieces on the Mac's own disk while they upload; the photo drive is only ever read).

**Google key file:** Photo Mover asks for a Google key file the first time. If you don't have one,
open **How to set up Google.html** (next to the app, or the **How to set up Google** button on Photo
Mover's first screen) and follow it: about 15 minutes, once, for the Google account that will
receive the photos.

## If the Mac says it "can't verify" Photo Mover

Photo Mover isn't registered with Apple (that costs a yearly fee), so the first time macOS may say
*"Photo Mover" can't be opened because Apple cannot check it for malicious software* (or *"could not
verify"*). This happens once:

1. Click **Done** (or **OK**) in that message. Don't click "Move to Bin".
2. Open **System Settings → Privacy & Security**.
3. Scroll down to the line *"Photo Mover" was blocked…* and click **Open Anyway**.
4. Enter the Mac's password if asked, then click **Open Anyway** again.
5. **If nothing happens after that, double-click Photo Mover again.** (Right after "Open Anyway"
   macOS sometimes fails to start it the first time; the second try works.)

From then on it opens normally. If you opened it before moving it into Applications, Photo Mover
offers to **Move to Applications** by itself: click that button.

Tip: copying Photo Mover.app from a USB stick or drive (instead of downloading it) usually
avoids this message altogether.

## Using it

* **Closing the window never stops anything.** Photos keep moving in the background. Open Photo
  Mover again from Applications or the Dock to see how it's going.
* **To stop completely:** click **Quit** at the top right of the Photo Mover window. If photos are
  still moving, it asks first.
* **Power cut or restart:** when the Mac starts again, Photo Mover continues by itself if it was
  moving photos. Keep the Mac on its charger. Plug the photo drive back in if it was unplugged;
  Photo Mover waits for it.
* **First time it reads the drive**, macOS asks whether Photo Mover may access files on a removable
  volume: click **Allow**.
* **Google sign-in** opens in your web browser once; then come back to the Photo Mover window.

## How long it takes (please read)

A big library takes **weeks, not hours**. This is normal, and Photo Mover handles it by itself.

* **Google allows about 10,000 requests a day.** Every photo needs at least one request, so a
  library of 300,000 photos needs roughly a month. When the day's limit is used up, Photo Mover
  says *"Taking a break (Google's daily limit)"* and continues by itself after midnight
  (Pacific time).
* **Very large videos (1 GB and up) go in slowly.** Google only lets in a limited amount of
  them per day. Sometimes it pauses them for a few hours. Photo Mover then shows
  *"Still working — waiting for Google"* and keeps checking. **Nothing is wrong with the Mac,
  the internet or your files**, and nothing is lost.
* Photos and small videos go first; the largest videos come last.
* The main screen shows **about how long is left and the expected finish date**. It
  includes these Google limits.

**What helps:** keep the Mac on its charger, connected to the internet, with the photo drive
plugged in, and **keep the lid open** (closing the lid puts a MacBook to sleep). Closing the
Photo Mover window is fine. If it was
interrupted, it carries on where it stopped.
