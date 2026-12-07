# Photo Backup browser extension (optional)

This extension saves you from copying the `oauth_token` cookie by hand. It runs
inside your own browser and sends the token straight to the Photo Backup app on
your computer.

You do **not** need it. Photo Backup still works with the manual paste steps.

## Why an extension is needed

The `oauth_token` cookie is:

- **HttpOnly** — page scripts (and bookmarklets) cannot read it.
- A **session cookie** — Firefox does not write session cookies to disk
  (`browser.sessionstore.privacy_level` defaults to 2), so a separate program
  cannot read it from the cookie database either.

Code running *inside* the browser with the `cookies` permission is the only
place that can see it without a copy-and-paste.

## Install in Firefox

Temporary (works now, removed when Firefox restarts):

1. Open `about:debugging#/runtime/this-firefox`.
2. Click **Load Temporary Add-on…**.
3. Choose `manifest.json` in this folder.
4. The extension appears as **Photo Backup token sender**. Pin it to the toolbar
   if you like.

A permanent install requires signing the extension through
[addons.mozilla.org](https://addons.mozilla.org/developers/), which this
prototype does not do.

## Install in Chrome or Edge

1. Open `chrome://extensions` (or `edge://extensions`).
2. Turn on **Developer mode**.
3. Click **Load unpacked** and choose this folder.

Chrome keeps unpacked extensions after a restart.

## Use it

1. In Photo Backup, click **Sign in with Google**. The app starts listening and
   a browser tab opens at Google.
2. Sign in with your throwaway Google account and click **I agree**.
   The page may keep spinning; that is normal.
3. Click the extension icon. It reads the cookie and sends it automatically.
4. The Photo Backup window shows **✓ Signed in as …**.

If the extension is not installed, the app waits about 12 seconds and then
falls back to the manual paste steps.

## Security notes

- The token only travels over loopback (`http://127.0.0.1:8767`). It never
  leaves your computer and never touches the network.
- The listener only runs while a sign-in is in progress, accepts one token, and
  shuts down afterwards.
- The extension must first fetch a one-time nonce from the app and echo it back,
  so a random web page cannot post a token to the app. The nonce is single-use.
- The extension asks only for the `cookies` permission, limited to
  `accounts.google.com`, plus access to `127.0.0.1`.

## Troubleshooting

| Message | Meaning |
| --- | --- |
| `Photo Backup is not waiting` | Click **Sign in with Google** in the app first. |
| `No oauth_token cookie yet` | Sign in and click **I agree** in the Google tab, then reopen the popup. |
| `Photo Backup rejected it` | The sign-in attempt timed out. Start sign-in again. |

## Files

- `manifest.json` — extension manifest (Manifest V3).
- `popup.html` — the small popup window.
- `popup.js` — reads the cookie and posts it to the app.
