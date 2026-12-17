# Google setup (one time, about 15 minutes)

Photo Mover uploads with **your own** Google Cloud "OAuth client". Nothing goes through
anyone else's servers. You do this once, as the Google Workspace admin of `studentrelief.ca`.

You need: a computer with a browser, signed in to Google as your `@studentrelief.ca` admin account.

---

## 1. Create a Google Cloud project (inside your organization)

1. Open **https://console.cloud.google.com/projectcreate**
2. **Project name:** `Photo Mover`
3. **Organization:** `studentrelief.ca` (important: this is what lets the app be "Internal" in step 3).
   **Location:** the organization (or any folder in it).
4. Click **Create**, wait a few seconds, then make sure the project picker at the top shows **Photo Mover**.

## 2. Turn on the APIs

1. Open **https://console.cloud.google.com/apis/library/photoslibrary.googleapis.com**
   and click **Enable** (Photos Library API).
2. *(Optional, only used to show "Plenty of space")* open
   **https://console.cloud.google.com/apis/library/drive.googleapis.com** and click **Enable** (Google Drive API).
   If you skip this, the app just says "Couldn't check Google storage". That's harmless.

## 3. OAuth consent screen: **Internal**

1. Open **https://console.cloud.google.com/auth/overview** (Google Auth Platform). If it asks, click **Get started**.
2. **App name:** `Photo Mover`. **User support email:** your address.
3. **Audience / User type:** **Internal**. ← This matters.
   With "External" + "Testing", Google expires the sign-in after **7 days**, which would stop a
   multi-week upload. "Internal" sign-ins don't expire that way. If "Internal" is greyed out, the project
   isn't inside your `studentrelief.ca` organization: redo step 1 with the right Organization.
4. **Contact email:** your address. Finish/Create.
5. **Data access** (or "Scopes") → **Add or remove scopes** → paste these one per line in
   "Manually add scopes", click **Add to table**, then **Update** and **Save**:
   ```
   https://www.googleapis.com/auth/photoslibrary.appendonly
   https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata
   https://www.googleapis.com/auth/photoslibrary.edit.appcreateddata
   https://www.googleapis.com/auth/drive.metadata.readonly
   ```
   (The last one is optional; it only reads your storage quota.) Photo Mover also asks for your
   email address (`openid`, `userinfo.email`) so it can show which account it will upload to.

What these allow: **add** photos and albums, and read/edit **only what Photo Mover itself
uploaded**. Photo Mover can't see the rest of your library and has **no permission to delete** anything.

## 4. Create the OAuth client (Desktop app) and download it

1. Open **https://console.cloud.google.com/auth/clients** → **Create client**.
2. **Application type:** **Desktop app**. **Name:** `Photo Mover Mac`. Click **Create**.
3. Click **Download JSON** on the confirmation box **straight away**. Google shows the client
   secret only at this moment; a file downloaded later may not contain it. If you missed it, delete
   the client and create a new one. (Google also deletes OAuth clients that go unused for about
   6 months, so if Photo Mover says the client is invalid after a long break, make a new one.)
   The file is named like `client_secret_1234-abc.apps.googleusercontent.com.json`.
4. Give it to Photo Mover, using either method:
   * **Easiest:** in Photo Mover open the **Google account** screen, choose the downloaded file in
     step 1 (the button says *Choose File* or *Browse*), then click **Use this file**, or
   * put it at `~/PhotoMover/client_secret.json` (rename it to exactly that).

Keep this file private: it identifies your app. (Your actual Google sign-in is never stored in a
file; it goes in the Mac's **Keychain**.)

## 5. Make sure Google Photos is turned on for your account

Google Photos is an "additional Google service" in Workspace and can be off by default.

1. Open **https://admin.google.com** → **Apps** → **Additional Google services**.
2. Find **Google Photos**. Its status must be **ON for everyone** (or ON for the organizational unit
   your account is in). Click it to change.
3. Changes can take a few minutes (rarely up to 24 h) to apply. Check by opening
   **https://photos.google.com** with the account: if Photos opens, you're good.

## 6. (Optional, recommended for big libraries) ask for a higher daily limit

Google allows **10,000 Library API requests per project per day**. Each small photo is about one
request, so at that limit about **9,500 photos a day** go up, whatever your internet speed. For
150,000–400,000 files that's roughly **2–6 weeks**. The app plans for this automatically: it pauses
when the day's limit is reached and resumes after midnight Pacific time (3 a.m. Eastern).

To go faster you can ask Google for more:
1. Open **https://console.cloud.google.com/apis/api/photoslibrary.googleapis.com/quotas**
2. Select **Requests per day**, click **Edit quota** (or "Request increase") and explain:
   *"One-time migration of our nonprofit's photo archive (about N files) into our own Workspace account."*
3. If Google approves, set the new number in Photo Mover → **Settings → Speed → Google requests per day**.

## 7. Sign in from Photo Mover

1. Open Photo Mover → **Google account** → **Sign in with Google**. A browser tab opens.
2. Choose your `@studentrelief.ca` account and click **Allow**. If you see checkboxes, **tick all of them**.
3. Back in Photo Mover, check the email shown, tick **"Yes, upload to this account"** and click **Confirm**.
   No upload can start until you've done this.
4. Click **Test connection**: it checks that the sign-in works, Google Photos accepts uploads from
   your account, and how fast your Wi-Fi uploads.

### If something goes wrong

| Message | What to do |
|---|---|
| "This is a 'Web application' client" | You picked the wrong type in step 4. Create a **Desktop app** client. |
| "Access blocked: Photo Mover can only be used within its organization" | You're signed in to a personal Gmail account in that browser tab. Choose the `@studentrelief.ca` account. |
| "Google Photos is turned off for this account" / permission denied | Step 5. |
| "Photos Library API has not been used in project … or it is disabled" | Step 2. |
| "Google sign-in expired or was revoked" after about a week | The consent screen isn't **Internal** (step 3). Fix it, then sign in again. |
| macOS asks whether "python" may use the Keychain | Click **Always Allow** (it's Photo Mover storing your sign-in securely). |
| "Access blocked" / "admin policy" / "This app is blocked" | The Workspace admin console blocks apps it doesn't trust. In **admin.google.com → Security → Access and data control → API controls**, tick **Trust internal, domain-owned apps** (or mark this app as trusted), then sign in again. |
| "The client file has no secret in it" | Google shows a client's secret only when it is created. Create a new Desktop app client (step 4) and click **Download JSON** right away. |
| "Daily Google limit reached" | Normal for big libraries. Leave the Mac on: it resumes by itself after the reset. |

To revoke Photo Mover's access at any time: **https://myaccount.google.com/permissions** → Photo Mover → **Remove access**.
Removing access does **not** delete anything that was uploaded.
