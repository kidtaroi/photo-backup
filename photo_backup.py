#!/usr/bin/env python3
"""Photo Backup — one script that installs and runs itself.

It downloads the verified uploader, opens a private browser for Google sign-in,
creates the photo drop folder, imports photos from Android or manually, uploads
them in the background, and removes only verified local copies.

One copy per person, with their own throwaway Google account. The script never
reads cookies from a normal browser and never sends the sign-in token anywhere
except the local gotohp config file.
"""

import hashlib
import importlib
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import simpledialog

IS_MAC = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

DATA_DIR = Path.home() / ".photo-backup"
BIN_DIR = DATA_DIR / "bin"
DB_PATH = DATA_DIR / "gphotos.db"
LOG_PATH = DATA_DIR / "activity.log"
LOCK_PATH = DATA_DIR / "watcher.lock"
BROWSER_MARKER = DATA_DIR / "browser.ready"

if IS_MAC:
    DROP_DIR = Path.home() / "google-photos"
    DESKTOP_ITEM = Path.home() / "Desktop" / "google-photos"
    BIN_NAME = "gotohp-cli-macos-universal"
    BIN_URL = "https://github.com/xob0t/gotohp/releases/download/v0.11.0/gotohp-cli-macos-universal"
    BIN_SHA = "d697e23c648881cf5e7db7b93f815f6d3dcbd9d7718a40d0edffee90456b0557"
elif IS_WINDOWS:
    DROP_DIR = Path.home() / "Desktop" / "google-photos"
    DESKTOP_ITEM = DROP_DIR
    BIN_NAME = "gotohp-cli-x64.exe"
    BIN_URL = "https://github.com/xob0t/gotohp/releases/download/v0.11.0/gotohp-cli-x64.exe"
    BIN_SHA = "c272a285a03aeea02a909f0b74d36f84c4a29c235c8dee47f7de75c83f15d2b1"
else:
    DROP_DIR = Path.home() / "google-photos"
    DESKTOP_ITEM = DROP_DIR
    BIN_NAME = "gotohp-cli_amd64"
    BIN_URL = "https://github.com/xob0t/gotohp/releases/download/v0.11.0/gotohp-cli_amd64"
    BIN_SHA = "945021d5dbc36a96f53121eb4f907ace39d9457cea1b43107ed1986441b29030"

TRASH_DIR = DROP_DIR / "Deleted after upload"
SIGNIN_URL = "https://accounts.google.com/embedded/setup/v2/android"
TOKEN_COOKIE = "oauth_token"
LAUNCH_LABEL = "com.photobackup.watcher"
TASK_NAME = "PhotoBackup"

MEDIA_SUFFIXES = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".bmp",
    ".tiff", ".tif", ".avif", ".dng", ".raw", ".cr2", ".cr3", ".nef",
    ".arw", ".orf", ".rw2", ".pef", ".srw", ".raf", ".mp4", ".mov",
    ".mkv", ".avi", ".m4v", ".3gp", ".3g2", ".wmv", ".webm", ".mpg",
    ".mpeg", ".mts", ".m2ts", ".ts", ".flv", ".vob",
}

messages = queue.Queue()
stop_event = threading.Event()
UI = None
_lock_handle = None


def emit(text):
    text = str(text)
    messages.put(text)
    if UI is None:
        print(text, flush=True)


def run(cmd, *, stdin=None, timeout=None):
    return subprocess.run(
        cmd, input=stdin, text=True, capture_output=True,
        check=False, timeout=timeout,
    )


def ensure_dirs():
    for folder in (DATA_DIR, BIN_DIR, DROP_DIR, TRASH_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    if IS_MAC:
        DESKTOP_ITEM.parent.mkdir(parents=True, exist_ok=True)
        if not DESKTOP_ITEM.exists() and not DESKTOP_ITEM.is_symlink():
            DESKTOP_ITEM.symlink_to(DROP_DIR, target_is_directory=True)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bin_path():
    return BIN_DIR / BIN_NAME


def bootstrap():
    ensure_dirs()
    binary = bin_path()
    if binary.exists() and sha256(binary) == BIN_SHA:
        return
    emit(f"Downloading the verified uploader ({BIN_NAME})...")
    temp = BIN_DIR / (BIN_NAME + ".download")
    try:
        urllib.request.urlretrieve(BIN_URL, temp)
        actual = sha256(temp)
        if actual != BIN_SHA:
            raise RuntimeError(f"Checksum mismatch. Expected {BIN_SHA[:16]}..., got {actual[:16]}...")
        os.replace(temp, binary)
    finally:
        if temp.exists():
            temp.unlink()
    if not IS_WINDOWS:
        os.chmod(binary, 0o700)
    emit("Uploader ready.")


def ensure_browser():
    try:
        importlib.import_module("playwright")
    except ImportError:
        emit("Installing the private browser component (first time only)...")
        result = run([sys.executable, "-m", "pip", "install", "--user", "playwright"])
        if result.returncode != 0:
            result = run([sys.executable, "-m", "pip", "install", "--user", "--break-system-packages", "playwright"])
        if result.returncode != 0:
            raise RuntimeError(f"Could not install Playwright: {result.stderr[-300:]}")
    if not BROWSER_MARKER.exists():
        emit("Downloading Chromium for the private sign-in window...")
        result = run([sys.executable, "-m", "playwright", "install", "chromium"])
        if result.returncode != 0:
            raise RuntimeError(f"Could not install Chromium: {result.stderr[-300:]}")
        BROWSER_MARKER.touch()


def init_db():
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS uploads ("
            "path TEXT PRIMARY KEY, name TEXT, size INTEGER, "
            "uploaded_at TEXT, media_key TEXT)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS retry_queue ("
            "path TEXT PRIMARY KEY, attempts INTEGER, last_attempt TEXT)"
        )
        connection.commit()
    finally:
        connection.close()


def config_path():
    if IS_MAC:
        return Path.home() / "Library/Application Support/gotohp/gotohp.config"
    if IS_WINDOWS:
        return Path(os.environ.get("APPDATA", "")) / "gotohp" / "gotohp.config"
    return Path.home() / ".config/gotohp/gotohp.config"


def sign_in():
    bootstrap()
    ensure_browser()
    from playwright.sync_api import sync_playwright

    emit("Opening a private sign-in window. Use the window that appears.")
    with tempfile.TemporaryDirectory(prefix="photo-backup-browser-") as profile:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                profile, headless=False, args=["--no-first-run"]
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(SIGNIN_URL, timeout=60_000, wait_until="domcontentloaded")
                emit("Sign in with your throwaway Google account, then click I agree.")
                emit("The page may keep spinning. That is normal. Come back here afterward.")

                deadline = time.time() + 300
                token = None
                while time.time() < deadline and not stop_event.is_set():
                    for cookie in context.cookies():
                        if cookie.get("name") == TOKEN_COOKIE and "accounts.google.com" in cookie.get("domain", ""):
                            token = cookie.get("value")
                            break
                    if token:
                        break
                    time.sleep(1)
            finally:
                context.close()

    if not token:
        emit("No sign-in was detected. Nothing was changed. You can try again.")
        return

    emit("Sign-in detected. Saving the account locally...")
    result = run([str(bin_path()), "creds", "add", "-"], stdin=token + "\n")
    if result.returncode != 0:
        raise RuntimeError(f"Could not save credentials: {result.stderr[-300:]}")

    cfg = config_path()
    if cfg.exists() and not IS_WINDOWS:
        os.chmod(cfg, 0o600)

    init_db()
    start_background()
    emit("Done. Drop photos into 'google-photos' on your Desktop.")
    emit(f"The real folder is {DROP_DIR}")


def launch_agent_path():
    return Path.home() / "Library/LaunchAgents" / f"{LAUNCH_LABEL}.plist"


def start_background():
    script = str(Path(__file__).resolve())
    if IS_MAC:
        plist = launch_agent_path()
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f'  <key>Label</key><string>{LAUNCH_LABEL}</string>\n'
            '  <key>ProgramArguments</key><array>\n'
            f'    <string>{sys.executable}</string>\n'
            f'    <string>{script}</string>\n'
            '    <string>--watch</string>\n'
            '  </array>\n'
            '  <key>EnvironmentVariables</key><dict>\n'
            '    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>\n'
            '  </dict>\n'
            '  <key>RunAtLoad</key><true/>\n'
            '  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>\n'
            f'  <key>StandardOutPath</key><string>{LOG_PATH}</string>\n'
            f'  <key>StandardErrorPath</key><string>{LOG_PATH}</string>\n'
            '</dict></plist>\n'
        )
        uid = os.getuid()
        run(["launchctl", "bootout", f"gui/{uid}/{LAUNCH_LABEL}"])
        result = run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)])
        if result.returncode != 0:
            run(["launchctl", "load", "-w", str(plist)])
    elif IS_WINDOWS:
        pythonw = Path(sys.executable)
        candidate = pythonw.with_name("pythonw.exe")
        if candidate.exists():
            pythonw = candidate
        command = f'"{pythonw}" "{script}" --watch'
        run(["schtasks", "/create", "/tn", TASK_NAME, "/tr", command, "/sc", "onlogon", "/f"])
        run(["schtasks", "/run", "/tn", TASK_NAME])


def stop_background():
    if IS_MAC:
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCH_LABEL}"])
    elif IS_WINDOWS:
        run(["schtasks", "/end", "/tn", TASK_NAME])
    emit("Background backups stopped.")


def open_folder():
    ensure_dirs()
    if IS_MAC:
        subprocess.run(["open", str(DROP_DIR)], check=False)
    elif IS_WINDOWS:
        subprocess.run(["explorer", str(DROP_DIR)], check=False)


def open_image_capture():
    if IS_MAC:
        subprocess.run(["open", "-a", "Image Capture"], check=False)
    else:
        emit("On Windows, open Photos > Import from a connected device.")


def ask_string(prompt, title="Photo Backup"):
    if UI is None:
        return None
    answer = {}
    done = threading.Event()

    def ask():
        answer["value"] = simpledialog.askstring(title, prompt, parent=UI.root)
        done.set()

    UI.root.after(0, ask)
    done.wait()
    return answer.get("value")


def adb_devices():
    result = run(["adb", "devices"])
    if result.returncode != 0:
        emit("ADB is not installed. On macOS run: brew install android-platform-tools")
        emit("On Windows, install Android Platform Tools and add it to PATH.")
        return []
    devices = []
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def pull_camera_photos(serial):
    ensure_dirs()
    listing = None
    for remote in ("/sdcard/DCIM/Camera", "/storage/emulated/0/DCIM/Camera"):
        attempt = run(["adb", "-s", serial, "shell", "ls", remote])
        if attempt.returncode == 0 and attempt.stdout.strip():
            listing = (remote, attempt.stdout)
            break
    if not listing:
        emit("Could not list the camera folder on the phone.")
        return

    remote, output = listing
    names = [n.strip() for n in output.splitlines()]
    names = [n for n in names if Path(n).suffix.lower() in MEDIA_SUFFIXES]
    names = [n for n in names if not (DROP_DIR / n).exists()]
    if not names:
        emit("No new camera photos found on the phone.")
        return

    emit(f"Found {len(names)} new photos on device {serial}.")
    paths = [f"{remote}/{n}" for n in names]
    for i in range(0, len(paths), 150):
        chunk = paths[i:i + 150]
        result = run(["adb", "-s", serial, "pull", *chunk, str(DROP_DIR)])
        if result.returncode != 0:
            emit(f"Pull failed for batch {i // 150 + 1}.")
        emit(f"Copied {min(i + 150, len(paths))} of {len(paths)}.")
    emit("Import finished. The background watcher uploads them automatically.")


def import_wired():
    devices = adb_devices()
    if not devices:
        emit("No Android device found. Connect the phone by USB and allow USB debugging.")
        return
    serial = devices[0]
    if len(devices) > 1:
        answer = ask_string("Multiple devices found. Enter the serial to use:\n" + "\n".join(devices))
        if not answer:
            emit("Import cancelled.")
            return
        serial = answer.strip()
    pull_camera_photos(serial)


def import_wireless():
    ip = ask_string("Enter the phone IP shown under Wireless debugging.")
    if not ip:
        emit("Import cancelled.")
        return
    pair_port = ask_string("Enter the pairing port shown under 'Pair device with pairing code'.")
    code = ask_string("Enter the pairing code shown on the phone.")
    if not pair_port or not code:
        emit("Import cancelled.")
        return

    emit(f"Pairing with {ip.strip()}:{pair_port.strip()} ...")
    pair = run(["adb", "pair", f"{ip.strip()}:{pair_port.strip()}"], stdin=code.strip() + "\n")
    emit(pair.stdout.strip() or pair.stderr.strip() or "Pairing finished.")

    connect_port = ask_string("Enter the connection port shown on the phone (usually 5555).") or "5555"
    connect = run(["adb", "connect", f"{ip.strip()}:{connect_port.strip()}"])
    emit(connect.stdout.strip() or connect.stderr.strip() or "Connect finished.")

    devices = adb_devices()
    target = next((d for d in devices if ip.strip() in d), None)
    if not target:
        emit("Wireless device not connected. Check the IP and try again.")
        return
    pull_camera_photos(target)


def import_manual():
    open_folder()
    if IS_MAC:
        emit("Mac or iPhone: AirDrop photos into the folder, or use Image Capture.")
        emit("From Photos: select photos, File > Export > Export Unmodified Originals.")
    else:
        emit("iPhone: connect by USB, open Photos > Import, and choose this folder.")
        emit("You can also use iCloud for Windows, then copy downloads into this folder.")
    emit("Once files appear in the folder, they upload automatically.")


def acquire_lock():
    global _lock_handle
    ensure_dirs()
    handle = open(LOCK_PATH, "w+")
    try:
        if IS_WINDOWS:
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    handle.write(str(os.getpid()))
    handle.flush()
    _lock_handle = handle
    return True


def activity(message):
    line = f"{datetime.now().isoformat(timespec='seconds')} {message}"
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    emit(message)


def is_uploaded(path):
    connection = sqlite3.connect(DB_PATH)
    try:
        row = connection.execute(
            "SELECT size FROM uploads WHERE path = ?", (str(path),)
        ).fetchone()
        return row is not None and row[0] == path.stat().st_size
    finally:
        connection.close()


def save_upload(path, media_key):
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.execute(
            "INSERT OR REPLACE INTO uploads(path, name, size, uploaded_at, media_key) VALUES (?,?,?,?,?)",
            (str(path), path.name, path.stat().st_size, datetime.now().isoformat(timespec="seconds"), media_key),
        )
        connection.execute("DELETE FROM retry_queue WHERE path = ?", (str(path),))
        connection.commit()
    finally:
        connection.close()


def queue_retry(path, attempts):
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.execute(
            "INSERT OR REPLACE INTO retry_queue(path, attempts, last_attempt) VALUES (?,?,?)",
            (str(path), attempts, datetime.now().isoformat(timespec="seconds")),
        )
        connection.commit()
    finally:
        connection.close()


def upload_file(path):
    result = run([str(bin_path()), "upload", "--no-tui", str(path)], timeout=900)
    text = result.stdout + result.stderr
    if result.returncode == 0 and ('"success": true' in text or '"succeeded": 1' in text):
        match = re.search(r'"mediaKey"\s*:\s*"([^"]+)"', text)
        return True, match.group(1) if match else ""
    error = ""
    try:
        payload = json.loads(text[text.rfind("{"):])
        for item in payload.get("results", []):
            if item.get("error"):
                error = str(item["error"])[:160]
                break
    except Exception:
        error = text[-160:]
    return False, error


def stable(path):
    first = path.stat().st_size
    time.sleep(1)
    return path.is_file() and path.stat().st_size == first


def watch_loop():
    if not acquire_lock():
        emit("A watcher is already running for this copy of Photo Backup.")
        return
    bootstrap()
    init_db()
    activity("Watcher started.")
    while not stop_event.is_set():
        try:
            for path in DROP_DIR.rglob("*"):
                if stop_event.is_set():
                    break
                if not path.is_file() or path.name.startswith("."):
                    continue
                if TRASH_DIR in path.parents or path.suffix.lower() not in MEDIA_SUFFIXES:
                    continue
                if is_uploaded(path):
                    continue
                if not stable(path):
                    continue
                ok, detail = upload_file(path)
                if ok:
                    save_upload(path, detail)
                    activity(f"Uploaded {path.name}")
                else:
                    connection = sqlite3.connect(DB_PATH)
                    row = connection.execute(
                        "SELECT attempts FROM retry_queue WHERE path = ?", (str(path),)
                    ).fetchone()
                    connection.close()
                    attempts = (row[0] if row else 0) + 1
                    queue_retry(path, attempts)
                    activity(f"Failed {path.name} (attempt {attempts}): {detail}")
        except Exception as exc:  # noqa: BLE001 - keep the watcher alive
            activity(f"Watcher error: {exc}")
        stop_event.wait(30)
    activity("Watcher stopped.")


def status_text():
    init_db()
    connection = sqlite3.connect(DB_PATH)
    try:
        total = connection.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
        pending = connection.execute("SELECT COUNT(*) FROM retry_queue").fetchone()[0]
        recent = connection.execute(
            "SELECT uploaded_at, name FROM uploads ORDER BY uploaded_at DESC LIMIT 8"
        ).fetchall()
    finally:
        connection.close()
    lines = [f"Uploaded files: {total}", f"Pending retries: {pending}", "", "Recent uploads:"]
    lines.extend(f"  {ts}  {name}" for ts, name in recent)
    return "\n".join(lines) if recent else "\n".join(lines + ["  (none yet)"])


def clean_uploaded():
    ensure_dirs()
    init_db()
    connection = sqlite3.connect(DB_PATH)
    try:
        uploaded = {row[0]: row[1] for row in connection.execute("SELECT path, size FROM uploads")}
        pending = {row[0] for row in connection.execute("SELECT path FROM retry_queue")}
    finally:
        connection.close()

    moved = 0
    for path in DROP_DIR.rglob("*"):
        if not path.is_file() or TRASH_DIR in path.parents or path.suffix.lower() not in MEDIA_SUFFIXES:
            continue
        if uploaded.get(str(path)) != path.stat().st_size or str(path) in pending:
            continue
        day = datetime.now().strftime("%Y-%m-%d")
        target_dir = TRASH_DIR / day
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / path.name
        if target.exists():
            target = target_dir / f"{path.stem}_{int(time.time())}{path.suffix}"
        path.rename(target)
        moved += 1

    cutoff = datetime.now() - timedelta(days=7)
    purged = 0
    for folder in TRASH_DIR.iterdir():
        if not folder.is_dir():
            continue
        try:
            folder_date = datetime.strptime(folder.name, "%Y-%m-%d")
        except ValueError:
            continue
        if folder_date < cutoff:
            for item in folder.iterdir():
                if item.is_file():
                    item.unlink()
                    purged += 1
            folder.rmdir()

    emit(f"Moved {moved} verified files to 'Deleted after upload'.")
    emit(f"Purged {purged} files older than 7 days.")


def worker(action):
    handlers = {
        "signin": sign_in,
        "status": lambda: emit(status_text()),
        "stop": stop_background,
        "start": lambda: (bootstrap(), init_db(), start_background(), emit("Background backups started.")),
        "import_wired": import_wired,
        "import_wireless": import_wireless,
        "import_manual": import_manual,
        "clean": clean_uploaded,
        "image_capture": open_image_capture,
    }
    try:
        handlers[action]()
    except Exception as exc:  # noqa: BLE001 - show any failure in the window
        emit(f"ERROR: {exc}")


class App:
    def __init__(self):
        global UI
        UI = self
        self.root = tk.Tk()
        self.root.title("Photo Backup")
        self.root.geometry("720x480")

        intro = (
            "Back up photos from your phone or computer to Google Photos.\n\n"
            "Use your own throwaway Google account. Sign in once, add photos to the\n"
            "Desktop folder 'google-photos', and the app uploads them in the background.\n\n"
            "Sign-in uses a private temporary browser. The app reads only the sign-in\n"
            "cookie from that session and saves it locally with restricted permissions."
        )
        tk.Label(self.root, text=intro, justify="left", wraplength=680).pack(padx=18, pady=10)

        self.signin_button = tk.Button(self.root, text="Sign in with Google", command=lambda: self.start("signin"))
        self.signin_button.pack(pady=4)

        buttons = tk.Frame(self.root)
        buttons.pack(pady=4)
        for label, action in [
            ("Add photos", "choose_import"),
            ("Clean up uploaded files", "clean"),
            ("Check status", "status"),
            ("Open backup folder", "folder"),
            ("Stop backups", "stop"),
            ("Start backups", "start"),
        ]:
            if action == "folder":
                tk.Button(buttons, text=label, command=open_folder).pack(side="left", padx=4, pady=3)
            elif action == "choose_import":
                tk.Button(buttons, text=label, command=self.choose_import).pack(side="left", padx=4, pady=3)
            else:
                tk.Button(buttons, text=label, command=lambda a=action: self.start(a)).pack(side="left", padx=4, pady=3)

        if IS_MAC:
            tk.Button(buttons, text="Open Image Capture", command=lambda: self.start("image_capture")).pack(side="left", padx=4, pady=3)

        tk.Label(self.root, text="Status", font=("Helvetica", 10, "bold")).pack(anchor="w", padx=18, pady=(8, 2))
        self.status = tk.Text(self.root, height=14, wrap="word")
        self.status.pack(fill="both", expand=True, padx=18, pady=(0, 8))
        self.status.configure(state="disabled")

        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def log(self, text):
        self.status.configure(state="normal")
        self.status.insert("end", text + "\n")
        self.status.see("end")
        self.status.configure(state="disabled")

    def start(self, action):
        self.signin_button.configure(state="disabled")
        threading.Thread(target=worker, args=(action,), daemon=True).start()
        self.poll()

    def choose_import(self):
        choice = {}
        dialog = tk.Toplevel(self.root)
        dialog.title("Add photos")
        dialog.geometry("440x220")
        tk.Label(dialog, text="How do you want to add photos?", font=("Helvetica", 11, "bold")).pack(pady=10)
        var = tk.StringVar(value="wired")
        for text, value in [
            ("Android phone, USB cable (wired ADB)", "wired"),
            ("Android phone, Wi-Fi (wireless ADB)", "wireless"),
            ("Manually paste photos into the folder", "manual"),
        ]:
            tk.Radiobutton(dialog, text=text, variable=var, value=value, anchor="w", justify="left").pack(fill="x", padx=24, pady=3)

        def confirm():
            choice["value"] = var.get()
            dialog.destroy()
            self.start("import_" + choice["value"])

        tk.Button(dialog, text="Continue", command=confirm).pack(pady=12)
        dialog.transient(self.root)
        dialog.grab_set()

    def poll(self):
        while True:
            try:
                text = messages.get_nowait()
            except queue.Empty:
                break
            self.log(text)
        if any(t.is_alive() for t in threading.enumerate() if t.name != "MainThread"):
            self.root.after(250, self.poll)
        else:
            self.signin_button.configure(state="normal")

    def close(self):
        stop_event.set()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    if "--watch" in sys.argv:
        watch_loop()
    else:
        App().run()
