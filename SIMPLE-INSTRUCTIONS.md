# Photo Backup — simple instructions

These steps are for people who do not use GitHub. You do not need an account, and you do not need to know what Git is.

## Download the app

1. Open this address in a web browser:

   https://github.com/kidtaroi/photo-backup

2. Click the green **Code** button.
3. Click **Download ZIP**.
4. Wait for the download to finish. The file is usually called `photo-backup-main.zip`.
5. Open the downloaded file:
   - On macOS, double-click it. It unzips automatically.
   - On Windows, right-click it and choose **Extract All**, then click **Extract**.

You now have a folder called `photo-backup-main`. Keep it. The app files must stay together in that folder.

## Use it on a Mac

1. Open the `photo-backup-main` folder.
2. Hold **Control**, click **PhotoBackup.command**, then choose **Open**.
   - If macOS says the app cannot be verified, open **System Settings > Privacy & Security** and click **Open Anyway**.
3. If the Mac has an old Python, the launcher installs its own private Python first. This is normal and needs no action from you. It does not change the Mac's system Python.
4. A window called **Photo Backup** opens.
5. The bar at the top shows the account state. If it is green and says **✓ Signed in as ...**, the app remembers your account. Skip to step 8.
6. Click **Sign in with Google**.
7. A private browser window opens. Sign in with your own throwaway Google account, then click **I agree**.
   - The sign-in page may keep spinning. That is normal.
   - The Photo Backup app reads the token from that window automatically — you do not need to copy anything.
   - If the private window does not produce a token, the app tries your normal Chrome or Edge browser automatically.
   - Only if both of those fail will the app ask you to paste the cookie manually. If it does, press **F12** on Windows or **Command+Option+I** on Mac, open **Application > Cookies > accounts.google.com**, copy the **oauth_token** value, and paste it into the hidden box.
   - The bar turns green when the app saves the account.
   - Wait for the message **Done**.
8. A folder called `google-photos` appears on your Desktop.
9. Drag photos or videos into that folder. They upload automatically in the background.

## Use it on Windows

1. Open the `photo-backup-main` folder.
2. Double-click **PhotoBackup.bat**.
   - The app uses its own private Python and downloads it if needed. This needs an internet connection. You do not need to install Python yourself.
3. The bar at the top shows the account state. If it is green and says **✓ Signed in as ...**, the app remembers your account. Skip to step 8.
4. Click **Sign in with Google**.
5. A private browser window opens. Sign in with your own throwaway Google account, then click **I agree**.
6. The app reads the token from that window automatically. If it does not, the app tries your normal Chrome or Edge browser automatically. Only if both fail will it ask you to paste the cookie manually — then press **F12**, open **Application > Cookies > accounts.google.com**, copy the **oauth_token** value, and paste it into the hidden box.
7. The bar turns green when the app saves the account. Go back to the Photo Backup window and wait for **Done**.
8. A folder called `google-photos` appears on your Desktop.
9. Copy photos or videos into that folder. They upload automatically in the background.

## Add photos from a phone

In the Photo Backup window, click **Add photos**.

Choose one of these:

- **Android phone, USB cable** — connect the phone by USB and allow USB debugging on the phone. The app installs Android Platform Tools automatically; you do not need to install ADB yourself.
- **Android phone, Wi-Fi** — turn on Wireless debugging in the phone's Developer options. Enter the phone IP, pairing port, pairing code, and connection port when the app asks.
- **Manually paste photos into the folder** — opens the folder so you can copy files into it.

Then choose which folders to scan:

- Camera folders only, skipping screenshots and messaging images.
- All photo folders except screenshots and messaging images.
- Everything with photo or video extensions.

The app shows a count before it copies anything. It remembers which files it copied from this phone, so connecting the phone again copies only new photos. Select **Copy photos I imported before** only if you deleted those photos from Google Photos and want them uploaded again.

## Add photos from an iPhone

Sign in on a Mac or Windows computer, not on the iPhone. iPhone browsers do not expose the `oauth_token` cookie. Click **iPhone instructions** in the app if you need the steps.

- On a Mac, AirDrop photos into the `google-photos` folder, or click **Open Image Capture** and import from the connected iPhone.
- On Windows, connect the iPhone by USB, open the **Photos** app, choose **Import**, and select the `google-photos` folder. iCloud for Windows also works: download the originals, then copy them into the folder.

You can also click **Phone drop page on**, open the address shown in the window on your phone's browser, and pick photos there. Both devices must be on the same Wi-Fi network.

## Check progress and clean up

- **Check status** shows how many files uploaded and whether any are waiting to retry.
- **Open photo list** shows every file that was uploaded, with its upload date and filename. This list is permanent. Cleanup never removes entries from it.
- The app checks each file before uploading and skips a copy when the same photo was uploaded before, even under a different name.
- **Clean up uploaded files** shows a count, then moves verified local copies into `Deleted after upload`.
- **Restore deleted files** moves them back if you changed your mind.
- Files in `Deleted after upload` are permanently removed after 7 days.
- Nothing is deleted from your phone.

## Important safety notes

- Use a throwaway Google account, not your main account.
- This tool uses an unofficial method to back up at original quality without using storage quota. Google may block it at any time, and the method may violate Google's terms.
- Keep another backup of photos that matter to you.
- The first run downloads about 300 MB of components. Give it time and keep the internet on.

## If something goes wrong

Click **Open log** in the app. The log file is `activity.log` in the hidden `.photo-backup` folder in your home folder. Each line records the time, whether the line is information or an error, and what happened. Send the last 20 lines to whoever gave you this script.

Click **Run diagnostics** to show the app path, folders, account, uploader state, autostart state, and upload counts. You can also run `python3 photo_backup.py --doctor` in a terminal.

Do not delete the app folder or the `google-photos` folder while troubleshooting.
