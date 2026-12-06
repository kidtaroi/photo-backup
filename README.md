# Photo Backup

One script that handles the whole backup workflow. Anyone who has this script has the workflow: it downloads its own verified uploader, creates the photo folder, handles Google sign-in, uploads in the background, and removes only verified local copies.

## Use it

**macOS:** download `photo_backup.py` and `PhotoBackup.command` into the same folder, then double-click `PhotoBackup.command`.

**Windows:** download `photo_backup.py` and `PhotoBackup.bat` into the same folder, then double-click `PhotoBackup.bat`.

You need Python 3. On macOS, use the system `python3` or install Python 3 from python.org. On Windows, install Python 3 from the Microsoft Store or python.org and select "Add Python to PATH" during setup.

The first run downloads a Chromium browser for sign-in and the uploader binary. The uploader checksum is verified before use.

## Workflow

1. Click **Sign in with Google**. A private browser window opens. Sign in with your own throwaway Google account and click **I agree**. The page may keep spinning; that is normal.
2. Add photos by clicking **Add photos** and choosing one of these:
   - **Android, USB cable** — uses wired ADB to copy `DCIM/Camera`.
   - **Android, Wi-Fi** — uses wireless ADB. Enable Wireless debugging in Developer options, then enter the phone IP, pairing port, pairing code, and connection port when asked.
   - **Manually paste** — opens the folder. AirDrop from iPhone or copy from another computer.
3. Photos in the folder upload automatically in the background. Auto-start is enabled at login.
4. Click **Clean up uploaded files** to move verified local copies into `Deleted after upload`. They are permanently removed after 7 days. Nothing is deleted from the phone.

On macOS, the Desktop item `google-photos` is a shortcut to `~/google-photos`. macOS privacy rules block background access to the real Desktop folder, so the app reads the home-directory folder through the shortcut. On Windows, the Desktop folder is real.

## Buttons

- **Sign in with Google** — one-time sign-in and starts background backups.
- **Add photos** — choose wired ADB, wireless ADB, or manual copy.
- **Clean up uploaded files** — move verified local files to trash, purge after 7 days.
- **Check status** — show upload count, pending retries, and recent uploads.
- **Open backup folder** — open `google-photos` in Finder or Explorer.
- **Stop backups** / **Start backups** — stop or start the background watcher.
- **Open Image Capture** (macOS only) — import straight from a connected iPhone.

## Android setup

Install Android Platform Tools so `adb` is available:

- macOS: `brew install android-platform-tools`
- Windows: install Platform Tools and add the folder to PATH

On the phone, enable Developer options and USB debugging. For wireless use, enable Wireless debugging and keep the phone on the same Wi-Fi network as the computer.

## iPhone and Mac

AirDrop photos to the `google-photos` folder, or use **Open Image Capture** and import directly from the connected iPhone. For original files from the Photos app, select photos and use **File > Export > Export Unmodified Originals**, then copy them into the folder.

On Windows with an iPhone, connect by USB and use Photos > Import, then choose the `google-photos` folder. iCloud for Windows also works: download the originals and copy them into the folder.

## Storage and cleanup

Each person uses their own throwaway Google account. Do not use a primary account.

The tool impersonates an original Pixel device to get unlimited, original-quality backup. This is an unofficial loophole and may violate Google's Terms of Service or stop working at any time. Keep independent backups of anything important.

The uploader is an unsigned third-party binary from `xob0t/gotohp`. This script verifies it against the published SHA-256 checksum, but the risk of using an unsigned binary still applies.

## Commands

Run `python3 photo_backup.py --watch` to start the background watcher directly. The launchd agent and Windows scheduled task use this mode.
