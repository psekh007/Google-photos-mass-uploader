# Google setup (one time, about 15 minutes)

The step-by-step guide now lives inside Photo Mover, so it can be followed on the computer that
runs it without anything else:

* in the app: **How to set up Google** on the *Connect Google Photos* screen, or
  **Help & diagnostics → Google setup guide**;
* next to the app in the download / USB stick: **How to set up Google.html**;
* in this repository: [`photomover/static/google-setup.html`](photomover/static/google-setup.html).

It covers both personal (@gmail.com) and Google Workspace accounts:

1. Create a Google Cloud project.
2. Turn on the Photos Library API (and optionally the Drive API, for the free-space check).
3. Set up the sign-in screen: **Internal** for Workspace; **External + Publish app** for personal
   accounts (otherwise Google ends the sign-in after 7 days). Add the scopes.
4. Create a **Desktop app** OAuth client and **Download JSON** straight away.
5. Workspace only: Google Photos must be on in the admin console (and internal apps trusted).
6. Optional: ask for more than 10,000 requests a day.
7. Choose the key file in Photo Mover, sign in, confirm the account.

Error messages in the app refer to these step numbers ("How to set up Google, step N"); keep them
stable when editing the guide.
