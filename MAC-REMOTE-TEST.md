# Testing Photo Mover on a Mac over Chrome Remote Desktop

For the owner, connected to a borrowed Mac. Part A is automatic. Part B tests the real things
the kit can only pretend: the real download, Open Anyway, your Google account and a real folder
of photos. Allow about 1 hour in total.

Download links (open them in the Mac's browser):
- Test kit: https://github.com/psekh007/Google-photos-mass-uploader/raw/main/downloads/Photo-Mover-Mac-test-kit.zip
- The app the client gets: https://github.com/psekh007/Google-photos-mass-uploader/raw/main/downloads/Photo-Mover-mac.zip

## Part A: automatic test (about 15 minutes)

1. Download the **test kit** and double-click the zip in Downloads to unzip it.
2. Open the "Photo Mover Mac test" folder and double-click **Run Mac Test**.
   If the Mac blocks it: click **Done**, open **System Settings → Privacy & Security**, click
   **Open Anyway** next to "Run Mac Test", then enter the Mac's password if asked.
   *Note whether these steps matched what you saw: the client gets the same steps.*
3. Click **Allow / OK** on any permission box (removable volume, Desktop, notifications).
4. When it says **Test finished**, send me the zip on the Desktop. Upload it to the chat, or
   send it to yourself with Chrome Remote Desktop's file transfer.

You can run the kit as often as you like. Each run cleans up after itself.

## Part B: the real flow (about 30–45 minutes)

Use a Google account where a few test photos are fine (Photo Mover never deletes anything,
so you remove them yourself afterwards). It does **not** have to be the client's account.

1. **Photos to test with.** Make a folder that is *not* inside the user's home folder
   (Photo Mover refuses home folders on purpose):
   - best: a USB stick, if one is plugged in, with a folder of ~20 photos and 1–2 videos;
   - otherwise: Finder → Go → Go to Folder → `/Users/Shared`, make a folder
     "Photo Mover test", and put ~20 of **your own** photos in it (for example, downloaded
     from your email or Drive). Don't use her photos.
2. **Install like the client.** Download the **app** zip, unzip it, and drag **Photo Mover.app**
   into **Applications**. Open it. If it's blocked, use Open Anyway as in Part A; if nothing happens after that, double-click it again.
   The first start takes a few minutes, then the window opens.
3. **Google key file.** Send the client_secret JSON to the Mac with Chrome Remote Desktop's file
   transfer (not by email), then click **Choose key file**. Delete the JSON from Downloads
   afterwards.
4. **Sign in** in the browser tab that opens, then come back and **confirm the account**.
   If macOS asks about the **Keychain**, note exactly what it says, then click Allow.
5. **Add the photos folder**, let it scan, read the pre-upload summary, and **Start upload**.
6. Check them in photos.google.com: albums named after the folders, right dates, videos play.
7. **Close the window**: the upload must carry on (reopen Photo Mover from Applications).
   Then click **Quit** and reopen it: it should show everything as done.
8. Optional, only if she's nearby: Apple menu → **Restart** during a small upload. After she
   logs back in (and gives you a new code), Photo Mover should continue by itself.

## Clean up afterwards

In Photo Mover: **Sign out** (this removes the Keychain entry), then **Quit**. Then open Terminal
and paste this one line. It removes the app, its data folder and its login item:

```
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/app.photomover.resume.plist 2>/dev/null; rm -f ~/Library/LaunchAgents/app.photomover.resume.plist; rm -rf ~/PhotoMover "/Applications/Photo Mover.app" "/Users/Shared/Photo Mover test"
```

Finally, delete the test photos from Google Photos yourself, and uninstall Chrome Remote Desktop
if she wants (open its download, run the uninstaller).

## What to send back

- the kit's results zip (Part A);
- anything in Part B that looked wrong or confusing, ideally with a screenshot;
- if something failed: in Photo Mover, **Detailed view → Help & diagnostics → Create
  diagnostics file**, and send that file (file names are hidden in it).
