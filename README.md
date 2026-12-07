# Photo Backup

**New to GitHub?** Read [SIMPLE-INSTRUCTIONS.md](SIMPLE-INSTRUCTIONS.md) for plain download and usage steps.

One script that handles the whole backup workflow. Anyone who has this script has the workflow: it downloads its own verified uploader, creates the photo folder, handles Google sign-in, uploads in the background, and removes only verified local copies.

## Use it

**macOS:** download `photo_backup.py` and `PhotoBackup.command` into the same folder, then double-click `PhotoBackup.command`. If the Mac's Python is older than 3.10, the launcher installs a private Python 3.12 into `~/.photo-backup/python` and uses that. It does not change the system Python.

**Windows:** download `photo_backup.py` and `PhotoBackup.bat` into the same folder, then double-click `PhotoBackup.bat`. The launcher always uses a private portable Python in `%LOCALAPPDATA%\PhotoBackup`, downloading it if needed, and installs components directly into that interpreter. You do not need to install Python yourself.

**Linux:** run `python3 photo_backup.py`. Most Linux distributions include Python 3. If Tkinter is missing, install it with `sudo apt install python3-tk` or the equivalent for your distribution.

The first run downloads only the uploader binary. When Android import is used, the app installs Android Platform Tools automatically and verifies the download. Sign-in is automatic: the app opens a private browser window, you sign in there, and the app reads the `oauth_token` cookie from that window for you. If the private window does not produce a token, the app falls back to reading the cookie from your normal browser (Chrome or Edge), and if that also fails, it asks you to paste the cookie manually. The uploader checksum is verified before use. The app checks for an existing account at startup and starts the background watcher, so you only need to sign in once.

## Workflow

1. Click **Sign in with Google**. A private browser window opens. Sign in with your own throwaway Google account and click **I agree**. The page may keep spinning; that is normal. The app reads the `oauth_token` cookie from that window automatically and saves it locally. If the private window does not produce a token, the app tries to read it from your normal Chrome or Edge browser, then asks you to paste it manually as a last resort.
2. The bar at the top turns green and shows **✓ Signed in as ...**. You do not need to sign in again. On later launches the app finds the saved account, starts the background watcher, and shows the same green bar.
3. Click **Add photos**. Choose the import method and which phone folders to scan:
   - **Android, USB cable** — wired ADB.
   - **Android, Wi-Fi** — wireless ADB. Enable Wireless debugging in Developer options, then enter the phone IP, pairing port, pairing code, and connection port when asked.
   - **Manually paste** — opens the folder. AirDrop from iPhone or copy from another computer.
   - Scan scope: camera folders only, all photo folders except screenshots and messaging images, or everything with photo and video extensions. The app shows a preview count before copying.
   - The app remembers which files it copied from each phone. Connecting the same phone again copies only new photos, even after cleanup. To copy earlier files again, select **Copy photos I imported before** in the Add photos dialog.
4. Photos in the folder upload automatically in the background. Auto-start is enabled at login. The window shows upload progress and the last activity.
5. Click **Clean up uploaded files** to preview and move verified local copies into `Deleted after upload`. Click **Restore deleted files** to move them back. Files older than 7 days are permanently removed. Nothing is deleted from the phone.

On macOS, the Desktop item `google-photos` is a shortcut to `~/google-photos`. macOS privacy rules block background access to the real Desktop folder, so the app reads the home-directory folder through the shortcut. On Windows and Linux, the folder is real.

## Duplicate protection and the permanent list

Before uploading, the app calculates a SHA-256 hash of the file and compares it with `uploaded-photos.csv` in `~/.photo-backup`. If the same bytes were uploaded before, under any filename, the app skips the upload and marks the copy as done. This prevents duplicates when a photo is copied again, renamed, or imported a second time.

The list is permanent. Cleanup, restore, and re-import never remove entries. Each row records the hash, size, upload date, filename, local path, and Google media key. Click **Open photo list** to view it in a spreadsheet app.

The list only knows about files uploaded by this app on this computer. It cannot see photos that other phones, the Google Photos app, or an earlier version of this tool added to the same account. The uploader has an internal hash check, but during testing it missed files that this app had already uploaded, so the app relies on its own list.

**Copy photos I imported before** clears the saved upload record for the copied files and lets them upload again, even when their hashes are in the list.

## Phone drop page

Click **Phone drop page on** to start a small web page on your local network. Open the displayed address in a phone browser and pick photos to upload. Click **Phone drop page off** when done.

Use this page only on a trusted home network. It has no login and is not encrypted, but files stay on your computer and never leave the local network during the transfer.

## Buttons

- **Sign in with Google** — one-time sign-in and starts background backups.
- **Check account** — shows the active account in the green bar so you can skip signing in again.
- **iPhone instructions** — explains sign-in and photo transfer for iPhone.
- **Add photos** — choose wired ADB, wireless ADB, manual copy, and scan scope.
- **Clean up uploaded files** — preview, then move verified local files to trash.
- **Restore deleted files** — move files back from `Deleted after upload`.
- **Check status** — show upload count, pending retries, and recent uploads.
- **Open log** — open the activity log.
- **Open photo list** — open `uploaded-photos.csv`, the permanent record of uploaded files.
- **Run diagnostics** — show the app path, folders, account, uploader checksum state, autostart state, and upload counts.
- **Open backup folder** — open `google-photos` in Finder or Explorer.
- **Stop backups** / **Start backups** — stop or start the background watcher.
- **Phone drop page on** / **off** — start or stop the local web uploader.
- **Check for updates** — download a newer version only if its checksum matches. Configuration, database, and photos are preserved.
- **Open Image Capture** (macOS only) — import straight from a connected iPhone.

## Logs and diagnostics

The app writes a structured log to `~/.photo-backup/activity.log`, or `%USERPROFILE%\.photo-backup\activity.log` on Windows. Each line records the time, the level, the process, and the message. The log rotates at 2 MB and keeps the previous file as `activity.log.1`. Unexpected crash output from the background watcher goes to `watcher.out` in the same folder.

To record per-file decisions, start the app with debug logging:

- macOS: `PHOTO_BACKUP_LOG=DEBUG ./PhotoBackup.command`
- Windows: run `set PHOTO_BACKUP_LOG=DEBUG` in the same Command Prompt, then `PhotoBackup.bat`
- Linux: `PHOTO_BACKUP_LOG=DEBUG python3 photo_backup.py`

Click **Open log** to open the file, or click **Run diagnostics** to print a report in the window. The same report is available from a terminal:

```
python3 photo_backup.py --doctor
```

The report shows the app path, data folder, drop folder, saved account, uploader checksum state, ADB state, autostart state, and upload counts.

## Android setup

The app installs Android Platform Tools automatically on first Android import. You do not need to install `adb` yourself. On the phone, enable Developer options and USB debugging. For wireless use, enable Wireless debugging and keep the phone on the same Wi-Fi network as the computer.

## iPhone and Mac

Sign in on a Mac or Windows computer, not on the iPhone, because iPhone browsers do not expose the `oauth_token` cookie. Click **iPhone instructions** in the app for the full steps. AirDrop photos to the `google-photos` folder, or use **Open Image Capture** and import directly from the connected iPhone. For original files from the Photos app, select photos and use **File > Export > Export Unmodified Originals**, then copy them into the folder.

On Windows with an iPhone, connect by USB and use Photos > Import, then choose the `google-photos` folder. iCloud for Windows also works: download the originals and copy them into the folder.

## Storage and cleanup

Each person uses their own throwaway Google account. Do not use a primary account.

The tool impersonates an original Pixel device to get unlimited, original-quality backup. This is an unofficial loophole and may violate Google's Terms of Service or stop working at any time. Keep independent backups of anything important.

The uploader is an unsigned third-party binary from `xob0t/gotohp`. This script verifies it against the published SHA-256 checksum, but the risk of using an unsigned binary still applies.

## Commands

Run `python3 photo_backup.py --watch` to start the background watcher directly. The launchd agent and Windows scheduled task use this mode.

## Repository files

- `photo_backup.py` — the complete application.
- `PhotoBackup.command` — macOS launcher.
- `PhotoBackup.bat` — Windows launcher with portable Python bootstrap.
- `checksums.txt` — SHA-256 checksum used by **Check for updates**.
