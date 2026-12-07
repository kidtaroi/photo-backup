#!/usr/bin/env python3
"""Photo Backup — one script that installs and runs itself.

It downloads the verified uploader, creates the photo drop folder, handles
Google sign-in, imports photos from Android or manually, uploads them in the
background, and removes only verified local copies.

One copy per person, with their own throwaway Google account. The script never
reads cookies from a normal browser and never sends the sign-in token anywhere
except the local gotohp config file.

Run with --watch for the background watcher and --doctor for a diagnostics
report. Set PHOTO_BACKUP_LOG=DEBUG to record per-file decisions.
"""

import base64
import csv
import hashlib
import importlib
import json
import os
import queue
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import webbrowser
import zipfile
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import messagebox, simpledialog, ttk
except ImportError:
    print("Tkinter is missing. Install Python with Tk support:")
    print("  Linux: sudo apt install python3-tk")
    print("  macOS: install Python from python.org")
    print("  Windows: install Python from python.org with tcl/tk enabled")
    sys.exit(1)

IS_MAC = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

DATA_DIR = Path.home() / ".photo-backup"
BIN_DIR = DATA_DIR / "bin"
DB_PATH = DATA_DIR / "gphotos.db"
LOG_PATH = DATA_DIR / "activity.log"
LOG_ARCHIVE = DATA_DIR / "activity.log.1"
WATCH_OUT_PATH = DATA_DIR / "watcher.out"
LIST_PATH = DATA_DIR / "uploaded-photos.csv"
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}
LOG_LEVEL = os.environ.get("PHOTO_BACKUP_LOG", "INFO").upper()
if LOG_LEVEL not in LOG_LEVELS:
    LOG_LEVEL = "INFO"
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
UPDATE_URL = "https://raw.githubusercontent.com/kidtaroi/photo-backup/main/photo_backup.py"
CHECKSUM_URL = "https://raw.githubusercontent.com/kidtaroi/photo-backup/main/checksums.txt"
WEB_PORT = 8765

EXCLUDED_FOLDER_PARTS = (
    "screenshot", "whatsapp", "messenger", "messages", "signal",
    "telegram", "twitter", "instagram", "snapchat",
)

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
IMPORT_SCOPE = "camera"
FORCE_REIMPORT = False
_web_server = None
ADB_EXE = None
ADB_DIR = DATA_DIR / "platform-tools"


def emit(text):
    text = str(text)
    messages.put(text)
    if UI is None and "--watch" not in sys.argv:
        print(text, flush=True)


def run(cmd, *, stdin=None, timeout=None):
    return subprocess.run(
        cmd, input=stdin, text=True, capture_output=True,
        check=False, timeout=timeout,
    )


def ensure_dirs():
    for folder in (DATA_DIR, BIN_DIR, DROP_DIR, TRASH_DIR):
        if not folder.exists():
            folder.mkdir(parents=True, exist_ok=True)
            debug(f"Created folder {folder}")
    if IS_MAC:
        DESKTOP_ITEM.parent.mkdir(parents=True, exist_ok=True)
        if not DESKTOP_ITEM.exists() and not DESKTOP_ITEM.is_symlink():
            DESKTOP_ITEM.symlink_to(DROP_DIR, target_is_directory=True)
            debug(f"Created Desktop shortcut {DESKTOP_ITEM} to {DROP_DIR}")


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def github_file(name):
    url = f"https://api.github.com/repos/kidtaroi/photo-backup/contents/{name}?ref=main"
    data = json.load(urllib.request.urlopen(url, timeout=20))
    return base64.b64decode(data["content"]).decode("utf-8")


def remote_checksum(name):
    for line in github_file("checksums.txt").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == name:
            return parts[0].lower()
    return ""


def self_update():
    local = Path(__file__).resolve()
    expected = remote_checksum("photo_backup.py")
    if not expected:
        raise RuntimeError("Checksum file did not list photo_backup.py.")
    current = sha256(local)
    info(f"Update check. Local {current[:16]}..., remote {expected[:16]}...")
    if current == expected:
        emit("You already have the latest version.")
        return

    emit("A newer version is available. Downloading it...")
    temp = local.with_suffix(local.suffix + ".download")
    try:
        content = github_file("photo_backup.py")
        with open(temp, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if digest != expected:
            raise RuntimeError(f"Checksum mismatch. Expected {expected[:16]}..., got {digest[:16]}...")
        os.replace(temp, local)
        info(f"Updated {local} to {digest[:16]}...")
    finally:
        if temp.exists():
            temp.unlink()
    emit("Updated. Close and reopen Photo Backup to use the new version.")
    emit("Your credentials, database, and photos were left untouched.")


def bin_path():
    return BIN_DIR / BIN_NAME


def bootstrap():
    ensure_dirs()
    binary = bin_path()
    if binary.exists() and sha256(binary) == BIN_SHA:
        debug(f"Uploader already verified at {binary}")
        return
    info(f"Uploader missing or changed. Downloading {BIN_NAME} from {BIN_URL}")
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
    info(f"Uploader ready at {binary}")


def running_private_python():
    path = str(Path(sys.executable).resolve()).lower()
    return "photo-backup" in path or "photobackup" in path


def pip_install(package):
    if run([sys.executable, "-m", "pip", "--version"]).returncode != 0:
        run([sys.executable, "-m", "ensurepip", "--user"])

    command = [sys.executable, "-m", "pip", "install"]
    if not running_private_python():
        command.append("--user")
    result = run(command + [package])
    if result.returncode == 0:
        return result

    if "externally-managed-environment" not in result.stderr.lower():
        return result
    help_result = run([sys.executable, "-m", "pip", "install", "--help"])
    if "--break-system-packages" in help_result.stdout:
        command.append("--break-system-packages")
        return run(command + [package])
    return result


def playwright_requirement():
    version = sys.version_info
    if version >= (3, 10):
        return "playwright"
    if version >= (3, 9):
        return "playwright<1.61"
    if version >= (3, 8):
        return "playwright<1.49"
    if version >= (3, 7):
        return "playwright<1.36"
    raise RuntimeError(
        f"Python {version.major}.{version.minor} is too old for Photo Backup. "
        "Install Python 3.7 or newer from python.org."
    )


def ensure_browser():
    try:
        importlib.import_module("playwright")
    except ImportError:
        requirement = playwright_requirement()
        emit(f"Installing the private browser component: {requirement} ...")
        result = pip_install(requirement)
        if result.returncode != 0:
            raise RuntimeError(
                f"Could not install {requirement} on Python "
                f"{sys.version_info.major}.{sys.version_info.minor}: {result.stderr[-300:]}"
            )
    if not BROWSER_MARKER.exists():
        for browser in ("firefox", "chromium"):
            emit(f"Downloading {browser} for the private sign-in window...")
            result = run([sys.executable, "-m", "playwright", "install", browser])
            if result.returncode != 0:
                raise RuntimeError(f"Could not install {browser}: {result.stderr[-300:]}")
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
        connection.execute(
            "CREATE TABLE IF NOT EXISTS imports ("
            "device TEXT, remote TEXT, imported_at TEXT, "
            "PRIMARY KEY (device, remote))"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS archive ("
            "sha256 TEXT PRIMARY KEY, path TEXT, name TEXT, size INTEGER, "
            "uploaded_at TEXT, media_key TEXT)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS reupload (path TEXT PRIMARY KEY)"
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


def launch_signin_context(playwright, profile):
    try:
        return playwright.firefox.launch_persistent_context(
            profile,
            headless=False,
            firefox_user_prefs={"dom.webdriver.enabled": False, "useAutomationExtension": False},
        )
    except Exception:
        pass

    kwargs = dict(
        headless=False,
        args=["--no-first-run", "--no-default-browser-check", "--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )
    channels = ["chrome", "msedge"] if IS_WINDOWS else ["chrome"]
    for channel in channels:
        try:
            return playwright.chromium.launch_persistent_context(
                profile, channel=channel, **kwargs
            )
        except Exception:
            continue
    return playwright.chromium.launch_persistent_context(profile, **kwargs)


def account_status():
    config = config_path()
    if not config.exists():
        return ""
    text = config.read_text(encoding="utf-8", errors="replace")
    selected = re.search(r"selected:\s*(\S+)", text)
    if selected:
        return selected.group(1).strip()
    email = re.search(r"Email=([^&\s]+)", text)
    if email:
        return email.group(1).replace("%40", "@").strip()
    return ""


def iphone_instructions():
    emit("iPhone sign-in: use a Mac or Windows computer, not the iPhone browser.")
    emit("On the computer, click Sign in with Google, sign in, then copy the oauth_token cookie from DevTools.")
    emit("For photos: on a Mac, AirDrop them into the google-photos folder or use Open Image Capture.")
    emit("On Windows, connect the iPhone by USB and use Photos > Import, then choose the google-photos folder.")
    emit("You can also use Phone drop page on and pick photos from the iPhone browser on the same Wi-Fi.")
    emit("iPhone browsers do not expose the oauth_token cookie, so sign-in must happen on a computer.")


def sign_in():
    webbrowser.open(SIGNIN_URL)
    emit("A normal browser window opened. Sign in with your throwaway Google account.")
    emit("If you are using an iPhone, sign in on a computer instead; iPhone browsers do not expose this cookie.")
    emit("Click I agree. The page may keep spinning; that is normal.")
    emit("Then press F12 (Windows) or Command+Option+I (Mac).")
    emit("Open Application/Storage > Cookies > accounts.google.com.")
    emit("Copy the full value of the cookie named oauth_token.")
    token = ask_secret("Paste the oauth_token cookie value here. The input is hidden.")
    if not token:
        emit("No token was entered. Nothing was changed.")
        return
    finish_sign_in(token)


def finish_sign_in(token):
    bootstrap()
    emit("Saving the account locally...")
    debug(f"Received token with {len(token)} characters. The value is not written to the log.")
    result = run([str(bin_path()), "creds", "add", "-"], stdin=token + "\n")
    if result.returncode != 0:
        error(f"Credential save failed with exit code {result.returncode}: {result.stderr[-300:]}")
        raise RuntimeError(f"Could not save credentials: {result.stderr[-300:]}")
    debug(f"Credential save returned {result.returncode}")

    cfg = config_path()
    if cfg.exists() and not IS_WINDOWS:
        os.chmod(cfg, 0o600)
    info(f"Credentials saved to {cfg}")

    init_db()
    start_background()
    show_account_state(account_status())
    show_backup_state(True)
    info(f"Signed in as {account_status() or 'unknown account'}")
    emit("Done. Drop photos into 'google-photos' on your Desktop.")
    emit(f"The real folder is {DROP_DIR}")


def launch_agent_path():
    return Path.home() / "Library/LaunchAgents" / f"{LAUNCH_LABEL}.plist"


def xml_escape(value):
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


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
            f'    <string>{xml_escape(sys.executable)}</string>\n'
            f'    <string>{xml_escape(script)}</string>\n'
            '    <string>--watch</string>\n'
            '  </array>\n'
            '  <key>EnvironmentVariables</key><dict>\n'
            '    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>\n'
            '  </dict>\n'
            '  <key>RunAtLoad</key><true/>\n'
            '  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>\n'
            f'  <key>StandardOutPath</key><string>{xml_escape(WATCH_OUT_PATH)}</string>\n'
            f'  <key>StandardErrorPath</key><string>{xml_escape(WATCH_OUT_PATH)}</string>\n'
            '</dict></plist>\n'
        )
        debug(f"Wrote autostart job {plist} for {sys.executable} {script} --watch")
        uid = os.getuid()
        run(["launchctl", "bootout", f"gui/{uid}/{LAUNCH_LABEL}"])
        result = run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)])
        if result.returncode != 0:
            warning(f"launchctl bootstrap failed ({result.returncode}): {result.stderr.strip()[:200]}")
            fallback = run(["launchctl", "load", "-w", str(plist)])
            if fallback.returncode != 0:
                detail = (fallback.stderr or result.stderr or "launchctl returned an error").strip()
                raise RuntimeError(f"Could not start the background watcher: {detail[-300:]}")
            info(f"Autostart job loaded with launchctl load: {plist}")
        else:
            info(f"Autostart job loaded: {plist}")
    elif IS_WINDOWS:
        pythonw = Path(sys.executable)
        candidate = pythonw.with_name("pythonw.exe")
        if candidate.exists():
            pythonw = candidate
        command = f'"{pythonw}" "{script}" --watch'
        created = run(["schtasks", "/create", "/tn", TASK_NAME, "/tr", command, "/sc", "onlogon", "/f"])
        if created.returncode != 0:
            raise RuntimeError(f"Could not create the background task: {created.stderr.strip()[-300:]}")
        started = run(["schtasks", "/run", "/tn", TASK_NAME])
        if started.returncode != 0:
            raise RuntimeError(f"Could not start the background task: {started.stderr.strip()[-300:]}")
        info(f"Autostart task created and started: {TASK_NAME}")


def stop_background():
    if IS_MAC:
        result = run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCH_LABEL}"])
        debug(f"launchctl bootout returned {result.returncode}")
    elif IS_WINDOWS:
        result = run(["schtasks", "/end", "/tn", TASK_NAME])
        debug(f"schtasks end returned {result.returncode}")
    show_backup_state(False)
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


def ask_secret(prompt, title="Photo Backup"):
    if UI is None:
        return None
    answer = {}
    done = threading.Event()

    def ask():
        dialog = tk.Toplevel(UI.root)
        dialog.title(title)
        dialog.geometry("660x200")
        dialog.configure(bg=THEME_BG)
        family = getattr(UI, "family", "Helvetica")
        tk.Label(
            dialog, text=prompt, wraplength=620, justify="left",
            bg=THEME_BG, fg=THEME_TEXT, font=(family, 13),
        ).pack(padx=16, pady=(16, 8))
        value = tk.StringVar()
        entry = tk.Entry(
            dialog, textvariable=value, show="*", width=80, font=(family, 12),
            bg=THEME_PANEL, fg=THEME_TEXT, insertbackground=THEME_TEXT,
            relief="solid", bd=1, highlightthickness=0,
        )
        entry.pack(padx=16, pady=4)
        entry.focus_set()

        def confirm():
            answer["value"] = value.get().strip()
            done.set()
            dialog.destroy()

        def cancel():
            answer["value"] = None
            done.set()
            dialog.destroy()

        buttons = tk.Frame(dialog, bg=THEME_BG)
        buttons.pack(pady=12)
        for label, command in (("OK", confirm), ("Cancel", cancel)):
            tk.Button(
                buttons, text=label, command=command, width=10, font=(family, 12),
                bg=THEME_PANEL, fg=THEME_TEXT, activebackground=THEME_BG,
                relief="solid", bd=1, highlightthickness=0,
                highlightbackground=THEME_BORDER,
            ).pack(side="left", padx=6)
        dialog.transient(UI.root)
        dialog.grab_set()
        dialog.protocol("WM_DELETE_WINDOW", cancel)

    UI.root.after(0, ask)
    done.wait()
    return answer.get("value")


def adb_executable():
    if IS_WINDOWS:
        return str(ADB_DIR / "adb.exe")
    return str(ADB_DIR / "adb")


def ensure_adb():
    global ADB_EXE
    if ADB_EXE and Path(ADB_EXE).exists():
        return ADB_EXE

    executable = adb_executable()
    if Path(executable).exists():
        ADB_EXE = executable
        if not IS_WINDOWS:
            os.chmod(executable, 0o700)
        debug(f"Using existing ADB at {executable}")
        return ADB_EXE

    emit("Installing Android Platform Tools for ADB...")
    info("Downloading Android Platform Tools from dl.google.com")
    xml = urllib.request.urlopen(
        "https://dl.google.com/android/repository/repository2-3.xml", timeout=30
    ).read().decode("utf-8", "replace")
    start = xml.find('<remotePackage path="platform-tools">')
    end = xml.find("</remotePackage>", start)
    if start < 0 or end < 0:
        raise RuntimeError("Could not find Platform Tools in Google's repository.")

    host = "macosx" if IS_MAC else "windows" if IS_WINDOWS else "linux"
    for block in re.findall(r"<archive>(.*?)</archive>", xml[start:end], re.S):
        if f"<host-os>{host}</host-os>" not in block:
            continue
        name = re.search(r"<url>(.*?)</url>", block, re.S)
        checksum = re.search(r'<checksum type="sha1">(.*?)</checksum>', block, re.S)
        if not name or not checksum:
            continue

        archive = DATA_DIR / "platform-tools.zip"
        urllib.request.urlretrieve(
            "https://dl.google.com/android/repository/" + name.group(1).strip(), archive
        )
        digest = hashlib.sha1()
        with open(archive, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != checksum.group(1).strip():
            raise RuntimeError("Android Platform Tools failed checksum verification.")
        debug(f"Platform Tools checksum verified: {checksum.group(1).strip()}")

        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(DATA_DIR)
        archive.unlink()
        ADB_EXE = executable
        if not IS_WINDOWS:
            os.chmod(executable, 0o700)
        info(f"ADB installed at {executable}")
        emit("ADB installed.")
        return ADB_EXE

    raise RuntimeError(f"No Android Platform Tools found for {host}.")


def adb_devices():
    ensure_adb()
    result = run([ADB_EXE, "devices"])
    if result.returncode != 0:
        error(f"adb devices failed with exit code {result.returncode}: {result.stderr.strip()[:200]}")
        emit("ADB did not respond. Check that the phone is unlocked and USB debugging is on.")
        return []
    devices = []
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    info(f"ADB devices: {', '.join(devices) if devices else 'none'}")
    return devices


def device_identity(serial):
    result = run([ADB_EXE, "-s", serial, "shell", "settings", "get", "secure", "android_id"])
    value = result.stdout.strip()
    if result.returncode == 0 and value and value.lower() not in ("null", "unknown"):
        return value
    model = run([ADB_EXE, "-s", serial, "shell", "getprop", "ro.product.model"]).stdout.strip()
    return f"{model or 'device'}-{serial}"


def imported_remotes(device):
    init_db()
    connection = sqlite3.connect(DB_PATH)
    try:
        rows = connection.execute(
            "SELECT remote FROM imports WHERE device = ?", (device,)
        ).fetchall()
    finally:
        connection.close()
    return {row[0] for row in rows}


def remember_imports(device, remotes):
    if not remotes:
        return
    init_db()
    stamp = datetime.now().isoformat(timespec="seconds")
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.executemany(
            "INSERT OR REPLACE INTO imports(device, remote, imported_at) VALUES (?,?,?)",
            [(device, remote, stamp) for remote in remotes],
        )
        connection.commit()
    finally:
        connection.close()


def reset_upload_record(path, allow_reupload=False):
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.execute("DELETE FROM uploads WHERE path = ?", (str(path),))
        connection.execute("DELETE FROM retry_queue WHERE path = ?", (str(path),))
        if allow_reupload:
            connection.execute("INSERT OR REPLACE INTO reupload(path) VALUES (?)", (str(path),))
        connection.commit()
    finally:
        connection.close()


def phone_media(serial, remote):
    script = (
        f"find {shlex.quote(remote)} -type f 2>/dev/null | "
        "while IFS= read -r f; do "
        "stat -c '%s|%n' \"$f\" 2>/dev/null || printf '?|%s\\n' \"$f\"; "
        "done"
    )
    result = run([ADB_EXE, "-s", serial, "shell", script])
    items = []
    if result.returncode == 0 and "|" in result.stdout:
        for line in result.stdout.splitlines():
            size_text, _, path = line.partition("|")
            path = path.strip()
            if path:
                items.append((path, int(size_text) if size_text.strip().isdigit() else None))
    if items:
        debug(f"Sized listing for {remote}: {len(items)} files.")
        return items

    listing = run([ADB_EXE, "-s", serial, "shell", "find", remote, "-type", "f"])
    if listing.returncode != 0:
        warning(f"Cannot read {remote} on the phone: {listing.stderr.strip()[:160]}")
        return []
    for item in listing.stdout.splitlines():
        item = item.strip()
        if item:
            items.append((item, None))
    debug(f"Listing without sizes for {remote}: {len(items)} files.")
    return items


def backed_up_names():
    init_db()
    connection = sqlite3.connect(DB_PATH)
    try:
        rows = connection.execute("SELECT name, size FROM uploads").fetchall()
    finally:
        connection.close()
    return {(row[0], row[1]) for row in rows}


def scan_phone(serial):
    ensure_dirs()
    if IMPORT_SCOPE == "camera":
        remotes = ["/sdcard/DCIM/Camera", "/storage/emulated/0/DCIM/Camera"]
    elif IMPORT_SCOPE == "all_except":
        remotes = ["/sdcard/DCIM", "/sdcard/Pictures"]
    else:
        remotes = ["/sdcard/DCIM", "/sdcard/Pictures", "/sdcard/Download"]
    info(f"Scanning device {serial} with scope {IMPORT_SCOPE}")

    found = []
    for remote in remotes:
        items = phone_media(serial, remote)
        count = 0
        for item, size in items:
            if not item or Path(item).suffix.lower() not in MEDIA_SUFFIXES:
                continue
            if IMPORT_SCOPE == "all_except" and any(part in item.lower() for part in EXCLUDED_FOLDER_PARTS):
                continue
            found.append((item, size))
            count += 1
        info(f"Found {count} media files in {remote}")

    unique = {}
    for item, size in found:
        if item not in unique or (unique[item] is None and size is not None):
            unique[item] = size
    found = [(item, unique[item]) for item in sorted(unique)]

    device = device_identity(serial)
    already = set() if FORCE_REIMPORT else imported_remotes(device)
    uploaded = set() if FORCE_REIMPORT else backed_up_names()
    if FORCE_REIMPORT:
        info(f"Device {device}: re-import requested, ignoring earlier import history.")
    else:
        info(f"Device {device}: {len(already)} files imported before, {len(uploaded)} uploads recorded.")
    taken = {item.name for item in DROP_DIR.iterdir() if item.is_file()}
    pairs = []
    remembered = []
    for remote, size in found:
        name = Path(remote).name
        local = DROP_DIR / name
        if remote in already:
            continue
        if size is not None and (name, size) in uploaded:
            remembered.append(remote)
            continue
        if name in taken:
            same = size is None or (local.exists() and local.stat().st_size == size)
            if same:
                remembered.append(remote)
                continue
        local_name = name
        counter = 1
        while local_name in taken:
            local_name = f"{Path(name).stem}_{counter}{Path(name).suffix}"
            counter += 1
        taken.add(local_name)
        pairs.append((remote, local_name))
    remember_imports(device, remembered)

    if not pairs:
        info(
            f"No new photos on the phone. {len(found)} media files found, "
            f"{len(already)} imported before, the rest are already backed up."
        )
        emit("No new photos found on the phone. Everything there was backed up before.")
        return

    folders = sorted({str(Path(remote).parent) for remote, _ in pairs})
    folder_word = "folder" if len(folders) == 1 else "folders"
    file_word = "file" if len(pairs) == 1 else "files"
    photo_word = "photo" if len(pairs) == 1 else "photos"
    info(
        f"{len(pairs)} new {file_word} to copy from {len(folders)} {folder_word}. "
        f"{len(found) - len(pairs)} already imported or present."
    )
    emit(f"Found {len(pairs)} new {photo_word} in {len(folders)} {folder_word}.")
    for folder in folders:
        emit(f"  {folder}")
    emit("Copying now...")

    copied = 0
    for index, (remote, local_name) in enumerate(pairs, 1):
        destination = DROP_DIR / local_name
        result = run([ADB_EXE, "-s", serial, "pull", remote, str(destination)])
        if result.returncode != 0:
            warning(f"Failed to copy {local_name}: {result.stderr.strip()[:160]}")
            emit(f"Failed to copy {local_name}.")
        else:
            copied += 1
            remember_imports(device, [remote])
            reset_upload_record(destination, allow_reupload=FORCE_REIMPORT)
            debug(f"Copied {remote} to {destination}")
        if index % 100 == 0:
            emit(f"Copied {index} of {len(pairs)}.")
    info(f"Import finished. Copied {copied} of {len(pairs)} files from {serial}.")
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
    scan_phone(serial)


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
    ensure_adb()
    pair = run([ADB_EXE, "pair", f"{ip.strip()}:{pair_port.strip()}"], stdin=code.strip() + "\n")
    emit(pair.stdout.strip() or pair.stderr.strip() or "Pairing finished.")

    connect_port = ask_string("Enter the connection port shown on the phone (usually 5555).") or "5555"
    connect = run([ADB_EXE, "connect", f"{ip.strip()}:{connect_port.strip()}"])
    emit(connect.stdout.strip() or connect.stderr.strip() or "Connect finished.")

    devices = adb_devices()
    target = next((d for d in devices if ip.strip() in d), None)
    if not target:
        emit("Wireless device not connected. Check the IP and try again.")
        return
    scan_phone(target)


def import_manual():
    open_folder()
    if IS_MAC:
        emit("Mac or iPhone: AirDrop photos into the folder, or use Image Capture.")
        emit("From Photos: select photos, File > Export > Export Unmodified Originals.")
    else:
        emit("iPhone: connect by USB, open Photos > Import, and choose this folder.")
        emit("You can also use iCloud for Windows, then copy downloads into this folder.")
    emit("Once files appear in the folder, they upload automatically.")


DROP_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Photo Backup</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem}
h1{font-size:1.4rem} input,button{font-size:1rem;padding:.6rem;margin:.4rem 0}
button{background:#1558d6;color:#fff;border:0;border-radius:4px}
small{color:#666}
</style></head><body>
<h1>Photo Backup</h1>
<p>Choose photos or videos and upload them to the backup folder.</p>
<form action="/upload" method="post" enctype="multipart/form-data">
<input type="file" name="files" multiple accept="image/*,video/*"><br>
<button type="submit">Upload</button>
</form>
<p><small>Use this page only on your home Wi-Fi. Files stay on your computer.</small></p>
</body></html>"""


class DropHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_html(self, body, status=200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send_html(DROP_PAGE)

    def do_POST(self):
        if self.path.split("?")[0] != "/upload":
            self.send_html("Not found", 404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 500 * 1024 * 1024:
            self.send_html("No files or file too large.", 400)
            return
        content_type = self.headers.get("Content-Type", "")
        match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
        if not match:
            self.send_html("Invalid upload.", 400)
            return
        boundary = (match.group(1) or match.group(2)).strip()
        body = self.rfile.read(length)
        message = BytesParser(policy=policy.default).parsebytes(
            ("Content-Type: multipart/form-data; boundary=" + boundary + "\r\n"
             "MIME-Version: 1.0\r\n\r\n").encode() + body
        )

        ensure_dirs()
        taken = {item.name for item in DROP_DIR.iterdir() if item.is_file()}
        count = 0
        saved = []
        for part in message.iter_parts():
            filename = part.get_filename()
            if not filename:
                continue
            data = part.get_payload(decode=True)
            if not data:
                continue
            name = Path(filename).name
            if Path(name).suffix.lower() not in MEDIA_SUFFIXES:
                continue
            local_name = name
            counter = 1
            while local_name in taken:
                local_name = f"{Path(name).stem}_{counter}{Path(name).suffix}"
                counter += 1
            taken.add(local_name)
            (DROP_DIR / local_name).write_bytes(data)
            saved.append(local_name)
            count += 1

        info(f"Web drop from {self.client_address[0]}: saved {count} files ({', '.join(saved[:10]) or 'none'})")
        emit(f"Web drop received {count} files.")
        self.send_html(
            "<!doctype html><html><body><h1>Uploaded " + str(count) + " files</h1>"
            '<p><a href="/">Upload more</a></p></body></html>'
        )


def lan_ip():
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        address = sock.getsockname()[0]
        sock.close()
        return address
    except OSError:
        return socket.gethostbyname(socket.gethostname())


def start_web_drop():
    global _web_server
    if _web_server is not None:
        emit(f"Phone drop page is already running at http://{lan_ip()}:{WEB_PORT}")
        return
    ensure_dirs()
    try:
        server = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), DropHandler)
    except OSError as exc:
        emit(f"Could not start the drop page on port {WEB_PORT}: {exc}")
        return
    _web_server = server
    threading.Thread(target=server.serve_forever, daemon=True).start()
    info(f"Phone drop page listening on {lan_ip()}:{WEB_PORT}")
    emit(f"Phone drop page: http://{lan_ip()}:{WEB_PORT}")
    emit("Open this address in a browser on a device on the same Wi-Fi.")


def stop_web_drop():
    global _web_server
    if _web_server is None:
        emit("Phone drop page is not running.")
        return
    _web_server.shutdown()
    _web_server.server_close()
    _web_server = None
    info("Phone drop page stopped.")
    emit("Phone drop page stopped.")


def progress_info():
    ensure_dirs()
    init_db()
    paths = [
        item for item in DROP_DIR.iterdir()
        if item.is_file() and not item.name.startswith(".") and item.suffix.lower() in MEDIA_SUFFIXES
    ]
    connection = sqlite3.connect(DB_PATH)
    try:
        uploaded = {row[0]: row[1] for row in connection.execute("SELECT path, size FROM uploads")}
        last_upload = connection.execute(
            "SELECT name, uploaded_at FROM uploads ORDER BY uploaded_at DESC LIMIT 1"
        ).fetchone()
        last_retry = connection.execute(
            "SELECT path, last_attempt FROM retry_queue ORDER BY last_attempt DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()
    done = sum(1 for item in paths if uploaded.get(str(item)) == item.stat().st_size)
    current = ""
    if last_upload and (not last_retry or last_retry[1] <= last_upload[1]):
        current = f"uploaded {last_upload[0]}"
    elif last_retry:
        current = f"waiting to retry {Path(last_retry[0]).name}"
    return done, len(paths), current


def steps_status():
    """Everything the three-step guide needs, in one read.

    Returns (ever_uploaded, done, total, activity) where done/total describe the
    files currently waiting in the folder.
    """
    ensure_dirs()
    init_db()
    connection = sqlite3.connect(DB_PATH)
    try:
        ever = connection.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
    finally:
        connection.close()
    done, total, current = progress_info()
    return ever, done, total, current


def restore_uploaded():
    ensure_dirs()
    moved = 0
    for folder in sorted(TRASH_DIR.iterdir()):
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            if not item.is_file():
                continue
            destination = DROP_DIR / item.name
            if destination.exists():
                destination = DROP_DIR / f"{item.stem}_restored_{int(time.time())}{item.suffix}"
            item.rename(destination)
            moved += 1
            debug(f"Restored {item.name} from {folder.name}")
        if not any(folder.iterdir()):
            folder.rmdir()
    info(f"Restored {moved} files to the backup folder.")
    emit(f"Restored {moved} files to the backup folder.")


def clean_candidate_count():
    ensure_dirs()
    init_db()
    connection = sqlite3.connect(DB_PATH)
    try:
        uploaded = {row[0]: row[1] for row in connection.execute("SELECT path, size FROM uploads")}
        pending = {row[0] for row in connection.execute("SELECT path FROM retry_queue")}
    finally:
        connection.close()
    return sum(
        1 for item in DROP_DIR.iterdir()
        if item.is_file()
        and item.suffix.lower() in MEDIA_SUFFIXES
        and uploaded.get(str(item)) == item.stat().st_size
        and str(item) not in pending
    )


def acquire_lock():
    global _lock_handle
    ensure_dirs()
    handle = open(LOCK_PATH, "a+")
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
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    _lock_handle = handle
    return True


def rotate_log():
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
            if LOG_ARCHIVE.exists():
                LOG_ARCHIVE.unlink()
            LOG_PATH.rename(LOG_ARCHIVE)
    except OSError:
        pass


def log(level, message):
    if LOG_LEVELS.get(level, 20) < LOG_LEVELS[LOG_LEVEL]:
        return
    stamp = datetime.now().isoformat(timespec="seconds")
    role = "watcher" if "--watch" in sys.argv else "app"
    line = f"{stamp} {level:<7} {role}[{os.getpid()}] {message}"
    try:
        rotate_log()
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    if level in ("WARNING", "ERROR"):
        emit(f"{level}: {message}")
    else:
        emit(message)


def debug(message):
    log("DEBUG", message)


def info(message):
    log("INFO", message)


def warning(message):
    log("WARNING", message)


def error(message):
    log("ERROR", message)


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


def append_list_row(sha, size, uploaded_at, name, path, media_key):
    is_new = not LIST_PATH.exists()
    with open(LIST_PATH, "a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if is_new:
            writer.writerow(["sha256", "size", "uploaded_at", "name", "path", "media_key"])
        writer.writerow([sha, size, uploaded_at, name, str(path), media_key])


def archive_add(path, sha, media_key, uploaded_at=None):
    stamp = uploaded_at or datetime.now().isoformat(timespec="seconds")
    connection = sqlite3.connect(DB_PATH)
    try:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO archive(sha256, path, name, size, uploaded_at, media_key) "
            "VALUES (?,?,?,?,?,?)",
            (sha, str(path), path.name, path.stat().st_size, stamp, media_key),
        )
        connection.commit()
        added = cursor.rowcount > 0
    finally:
        connection.close()
    if added:
        append_list_row(sha, path.stat().st_size, stamp, path.name, path, media_key)
    return added


def archive_lookup(sha):
    connection = sqlite3.connect(DB_PATH)
    try:
        row = connection.execute(
            "SELECT media_key, name, uploaded_at FROM archive WHERE sha256 = ?", (sha,)
        ).fetchone()
    finally:
        connection.close()
    return row


def archive_sizes():
    connection = sqlite3.connect(DB_PATH)
    try:
        return {row[0] for row in connection.execute("SELECT DISTINCT size FROM archive")}
    finally:
        connection.close()


def needs_reupload(path):
    connection = sqlite3.connect(DB_PATH)
    try:
        row = connection.execute("SELECT 1 FROM reupload WHERE path = ?", (str(path),)).fetchone()
        return row is not None
    finally:
        connection.close()


def clear_reupload(path):
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.execute("DELETE FROM reupload WHERE path = ?", (str(path),))
        connection.commit()
    finally:
        connection.close()


def archive_count():
    connection = sqlite3.connect(DB_PATH)
    try:
        return connection.execute("SELECT COUNT(*) FROM archive").fetchone()[0]
    finally:
        connection.close()


def backfill_archive():
    """Add a hash for uploads recorded before the permanent list existed."""
    init_db()
    connection = sqlite3.connect(DB_PATH)
    try:
        rows = connection.execute(
            "SELECT path, name, size, uploaded_at, media_key FROM uploads "
            "WHERE path NOT IN (SELECT path FROM archive)"
        ).fetchall()
    finally:
        connection.close()

    added = 0
    if rows:
        info(f"Building the permanent list from {len(rows)} earlier uploads...")
    for path_text, name, size, uploaded_at, media_key in rows:
        path = Path(path_text)
        try:
            if not path.is_file() or path.stat().st_size != size:
                continue
            digest = sha256(path)
        except OSError as exc:
            warning(f"Could not hash {name}: {exc}")
            continue
        if archive_add(path, digest, media_key or "", uploaded_at):
            added += 1
    if added:
        info(f"Added {added} earlier uploads to the permanent list.")
    else:
        debug("Permanent list is up to date.")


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
    debug(f"Uploader start for {path.name} ({path.stat().st_size} bytes)")
    result = run([str(bin_path()), "upload", "--no-tui", str(path)], timeout=900)
    text = result.stdout + result.stderr
    debug(f"Uploader exit code {result.returncode} for {path.name}")
    if result.returncode == 0 and ('"success": true' in text or '"succeeded": 1' in text):
        match = re.search(r'"mediaKey"\s*:\s*"([^"]+)"', text)
        return True, match.group(1) if match else ""
    error_text = ""
    try:
        payload = json.loads(text[text.rfind("{"):])
        for item in payload.get("results", []):
            if item.get("error"):
                error_text = str(item["error"])[:160]
                break
    except Exception:
        error_text = text[-160:]
    debug(f"Uploader output for {path.name}: {text[-600:].strip()}")
    return False, error_text


def stable(path):
    first = path.stat().st_size
    time.sleep(1)
    return path.is_file() and path.stat().st_size == first


def watch_loop():
    if not acquire_lock():
        holder = ""
        try:
            holder = LOCK_PATH.read_text(encoding="utf-8").strip()
        except OSError:
            pass
        warning(
            f"Another watcher is already running (pid {holder or 'unknown'}). "
            "This copy will not upload."
        )
        emit("A watcher is already running for this copy of Photo Backup.")
        return
    bootstrap()
    init_db()
    info(
        f"Watcher started. Python {sys.version.split()[0]}, "
        f"scope {IMPORT_SCOPE}, drop folder {DROP_DIR}"
    )
    backfill_archive()
    while not stop_event.is_set():
        try:
            needed = 0
            scanned = 0
            skipped = 0
            sizes = archive_sizes()
            for path in DROP_DIR.rglob("*"):
                if stop_event.is_set():
                    break
                if not path.is_file() or path.name.startswith("."):
                    continue
                if TRASH_DIR in path.parents or path.suffix.lower() not in MEDIA_SUFFIXES:
                    continue
                scanned += 1
                if is_uploaded(path):
                    debug(f"Skipping {path.name}: already uploaded")
                    continue
                if not stable(path):
                    debug(f"Skipping {path.name}: still being copied")
                    continue

                size = path.stat().st_size
                digest = None
                if not needs_reupload(path) and size in sizes:
                    hashed = time.time()
                    digest = sha256(path)
                    debug(f"Hashed {path.name} in {time.time() - hashed:.1f}s")
                    entry = archive_lookup(digest)
                    if entry:
                        media_key, archived_name, archived_at = entry
                        save_upload(path, media_key)
                        skipped += 1
                        info(
                            f"Skipped {path.name}: identical to {archived_name}, "
                            f"already uploaded on {archived_at[:10]}."
                        )
                        continue

                needed += 1
                if digest is None:
                    digest = sha256(path)
                started = time.time()
                ok, detail = upload_file(path)
                elapsed = time.time() - started
                if ok:
                    save_upload(path, detail)
                    archive_add(path, digest, detail)
                    clear_reupload(path)
                    info(
                        f"Uploaded {path.name} ({size} bytes) in {elapsed:.1f}s, "
                        f"media key {detail or 'unknown'}"
                    )
                else:
                    connection = sqlite3.connect(DB_PATH)
                    row = connection.execute(
                        "SELECT attempts FROM retry_queue WHERE path = ?", (str(path),)
                    ).fetchone()
                    connection.close()
                    attempts = (row[0] if row else 0) + 1
                    queue_retry(path, attempts)
                    warning(f"Failed {path.name} (attempt {attempts}): {detail}")
            debug(
                f"Scan finished: {scanned} media files, {needed} needed upload, "
                f"{skipped} skipped as duplicates."
            )
        except Exception:  # noqa: BLE001 - keep the watcher alive
            error(f"Watcher error: {traceback.format_exc().strip()}")
        stop_event.wait(30)
    info("Watcher stopped.")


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
    lines = [
        f"Uploaded files: {total}",
        f"Photos in permanent list: {archive_count()}",
        f"Pending retries: {pending}",
        "",
        "Recent uploads:",
    ]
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
        debug(f"Moved {path.name} to {target}")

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

    info(f"Cleanup finished: moved {moved} verified files, purged {purged} files older than 7 days.")
    emit(f"Moved {moved} verified files to 'Deleted after upload'.")
    emit(f"Purged {purged} files older than 7 days.")


def check_account():
    email = account_status()
    show_account_state(email)
    if email:
        info(f"Account check: signed in as {email}")
        emit(f"Already signed in as {email}. You do not need to sign in again.")
        return
    info("Account check: no saved account")
    emit("No active Google account found. Click Sign in with Google once.")


_banner_state = {"email": None, "backups": None}
_banner_lock = threading.Lock()


def show_account_state(email):
    with _banner_lock:
        _banner_state["email"] = email


def show_backup_state(running):
    with _banner_lock:
        _banner_state["backups"] = running


def start_backups():
    bootstrap()
    init_db()
    start_background()
    show_backup_state(True)
    emit("Background backups started.")


def startup():
    info(
        f"App started. Python {sys.version.split()[0]}, app {Path(__file__).resolve()}, "
        f"data {DATA_DIR}, drop {DROP_DIR}"
    )
    email = account_status()
    show_account_state(email)
    if not email:
        info("No saved account at startup")
        emit("No active Google account found. Click Sign in with Google once.")
        return
    start_backups()
    info(f"Startup finished for {email}")
    emit(f"Already signed in as {email}.")


def open_log():
    ensure_dirs()
    if not LOG_PATH.exists():
        LOG_PATH.touch()
    if IS_MAC:
        subprocess.run(["open", "-R", str(LOG_PATH)], check=False)
    elif IS_WINDOWS:
        subprocess.run(["explorer", "/select,", str(LOG_PATH)], check=False)
    else:
        subprocess.run(["xdg-open", str(LOG_PATH.parent)], check=False)
    info(f"Log file opened: {LOG_PATH}")
    emit(f"Log file: {LOG_PATH}")


def open_list():
    ensure_dirs()
    init_db()
    if not LIST_PATH.exists():
        with open(LIST_PATH, "w", newline="", encoding="utf-8") as handle:
            csv.writer(handle).writerow(["sha256", "size", "uploaded_at", "name", "path", "media_key"])
    if IS_MAC:
        subprocess.run(["open", str(LIST_PATH)], check=False)
    elif IS_WINDOWS:
        subprocess.run(["notepad", str(LIST_PATH)], check=False)
    else:
        subprocess.run(["xdg-open", str(LIST_PATH)], check=False)
    info(f"Permanent list opened: {LIST_PATH} ({archive_count()} entries)")
    emit(f"Permanent list: {LIST_PATH}")
    emit(f"Files listed: {archive_count()}")


def doctor_report():
    ensure_dirs()
    init_db()
    lines = [
        "Photo Backup diagnostics",
        f"Time: {datetime.now().isoformat(timespec='seconds')}",
        f"App: {Path(__file__).resolve()}",
        f"Platform: {sys.platform}, Python {sys.version.split()[0]}",
        f"Data folder: {DATA_DIR}",
        f"Drop folder: {DROP_DIR}",
        f"Log file: {LOG_PATH}",
        f"Log level: {LOG_LEVEL}",
        f"Account: {account_status() or 'none'}",
        f"Permanent list: {LIST_PATH} ({archive_count()} entries)",
    ]
    binary = bin_path()
    if binary.exists():
        state = "checksum ok" if sha256(binary) == BIN_SHA else "CHECKSUM MISMATCH"
        lines.append(f"Uploader: {binary} ({state})")
    else:
        lines.append(f"Uploader: missing at {binary}")
    lines.append(f"ADB: {'installed' if Path(adb_executable()).exists() else 'not installed'}")
    if IS_MAC:
        job = run(["launchctl", "print", f"gui/{os.getuid()}/{LAUNCH_LABEL}"])
        running = job.returncode == 0 and "state = running" in job.stdout
        lines.append(f"Autostart: {'running' if running else 'not running'} ({launch_agent_path()})")
    elif IS_WINDOWS:
        job = run(["schtasks", "/query", "/tn", TASK_NAME])
        lines.append(f"Autostart: {'present' if job.returncode == 0 else 'missing'} ({TASK_NAME})")
    try:
        init_db()
        connection = sqlite3.connect(DB_PATH)
        try:
            uploaded = connection.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
            pending = connection.execute("SELECT COUNT(*) FROM retry_queue").fetchone()[0]
        finally:
            connection.close()
        local = [
            item for item in DROP_DIR.iterdir()
            if item.is_file() and item.suffix.lower() in MEDIA_SUFFIXES
        ]
        lines.append(f"Uploaded files recorded: {uploaded}")
        lines.append(f"Pending retries: {pending}")
        lines.append(f"Files in drop folder: {len(local)}")
    except Exception as exc:  # noqa: BLE001 - diagnostics must not crash
        lines.append(f"Database check failed: {exc}")
    return "\n".join(lines)


def run_doctor():
    for line in doctor_report().splitlines():
        emit(line)


def worker(action):
    handlers = {
        "signin": sign_in,
        "account": check_account,
        "startup": startup,
        "iphone": iphone_instructions,
        "status": lambda: emit(status_text()),
        "stop": stop_background,
        "start": start_backups,
        "log": open_log,
        "list": open_list,
        "doctor": run_doctor,
        "import_wired": import_wired,
        "import_wireless": import_wireless,
        "import_manual": import_manual,
        "clean": clean_uploaded,
        "restore": restore_uploaded,
        "update": self_update,
        "web_start": start_web_drop,
        "web_stop": stop_web_drop,
        "image_capture": open_image_capture,
    }
    try:
        handlers[action]()
    except Exception as exc:  # noqa: BLE001 - show any failure in the window
        debug(f"{action} traceback:\n{traceback.format_exc().strip()}")
        error(f"{action} failed: {exc}")


ACCOUNT_COLORS = {
    "signed_in": ("#dfe7de", "#2f5a38"),
    "signed_out": ("#ece3d3", "#6b5327"),
    "checking": ("#e2e2df", "#3c4043"),
}

# The window is themed explicitly. Tk does not follow the macOS dark-mode
# setting, so inheriting system colours gives black text on a black window;
# every widget therefore sets its own colours. The palette is muted grey to
# keep glare down and the interface quiet.
THEME_BG = "#e4e4e1"
THEME_PANEL = "#efefec"
THEME_TEXT = "#242424"
THEME_MUTED = "#5b5b5b"
THEME_ACCENT = "#3c4a55"
THEME_ACCENT_DARK = "#2b363f"
THEME_BORDER = "#c9c9c3"
THEME_TROUGH = "#d6d6d1"

# Minitab uses Segoe UI on Windows, and Lucida Grande on macOS. Prefer those,
# then fall back to other neutral UI sans fonts.
UI_FONT_STACK = ("Segoe UI", "Lucida Grande", "Helvetica Neue", "Arial", "Helvetica")


def pick_ui_font_family(root):
    try:
        import tkinter.font as tkfont
        available = set(tkfont.families(root))
    except Exception:
        return "Helvetica"
    for family in UI_FONT_STACK:
        if family in available:
            return family
    return "Helvetica"


class FlatButton(tk.Frame):
    """A button drawn from plain widgets.

    macOS draws native buttons and ignores bg/fg on tk.Button, which made the
    white label land on a light native button and become unreadable. Drawing
    the button ourselves keeps the intended colours on every platform, while
    still supporting text/command/state the way the rest of the code expects.
    """

    def __init__(self, parent, text="", command=None, font=None,
                 bg=THEME_ACCENT, fg="#ffffff", hover=THEME_ACCENT_DARK,
                 disabled_fg="#9a9a95", **kwargs):
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0, **kwargs)
        self._bg = bg
        self._fg = fg
        self._hover = hover
        self._disabled_fg = disabled_fg
        self._command = command
        self._enabled = True
        self.label = tk.Label(
            self, text=text, bg=bg, fg=fg, font=font,
            padx=14, pady=10, anchor="center",
        )
        self.label.pack(fill="both", expand=True)
        self.label.bind("<Button-1>", self._on_click)
        self.label.bind("<Enter>", self._on_enter)
        self.label.bind("<Leave>", self._on_leave)

    def _on_click(self, _event=None):
        if self._enabled and self._command:
            self._command()

    def _on_enter(self, _event=None):
        if self._enabled:
            self.label.configure(bg=self._hover)

    def _on_leave(self, _event=None):
        if self._enabled:
            self.label.configure(bg=self._bg)

    def invoke(self):
        self._on_click()

    def configure(self, **kwargs):
        command = kwargs.pop("command", None)
        if command is not None:
            self._command = command
        state = kwargs.pop("state", None)
        if state is not None:
            self._enabled = str(state) == "normal"
            self.label.configure(fg=self._fg if self._enabled else self._disabled_fg)
        text = kwargs.pop("text", None)
        if text is not None:
            self.label.configure(text=text)
        font = kwargs.pop("font", None)
        if font is not None:
            self.label.configure(font=font)
        if "bg" in kwargs:
            self._bg = kwargs.pop("bg")
            super().configure(bg=self._bg)
            self.label.configure(bg=self._bg)
        if kwargs:
            super().configure(**kwargs)

    config = configure

    def cget(self, key):
        if key == "text":
            return self.label.cget("text")
        if key == "state":
            return "normal" if self._enabled else "disabled"
        return super().cget(key)


class App:
    def __init__(self):
        global UI
        UI = self
        self.root = tk.Tk()
        self.root.title("Photo Backup")
        self.root.geometry("880x820")
        self.root.configure(bg=THEME_BG)
        self.family = pick_ui_font_family(self.root)
        self.account_email = None
        self.backups_running = None
        self.demo = False

        self.banner = tk.Frame(self.root, bg=THEME_BG)
        self.banner.pack(fill="x", padx=18, pady=(12, 0))
        self.banner_title = tk.Label(
            self.banner, text="Checking Google account…",
            bg=THEME_BG, fg=THEME_TEXT,
            anchor="w", justify="left", pady=2,
            font=(self.family, 14, "bold"),
        )
        self.banner_title.pack(fill="x")
        self.banner_detail = tk.Label(
            self.banner, text="",
            bg=THEME_BG, fg=THEME_MUTED,
            anchor="w", justify="left", wraplength=800,
            font=(self.family, 12),
        )
        self.banner_detail.pack(fill="x")

        self.step_label = tk.Label(
            self.root, text="", justify="left", anchor="w", wraplength=760,
            bg=THEME_BG, fg=THEME_TEXT, font=(self.family, 14),
        )
        self.step_label.pack(fill="x", padx=18, pady=(12, 4))

        self.primary_button = FlatButton(
            self.root, text="Connect Google account",
            command=lambda: self.start("signin"),
            font=(self.family, 15, "bold"),
            bg=THEME_ACCENT, fg="#ffffff", hover=THEME_ACCENT_DARK,
        )
        self.primary_button.pack(fill="x", padx=18, pady=6)
        # Other code disables this handle while a task runs.
        self.signin_button = self.primary_button

        self.more_toggle = tk.Button(
            self.root, text="▸ More options", command=self.toggle_more,
            relief="flat", bd=0, bg=THEME_BG, fg=THEME_ACCENT,
            activebackground=THEME_BG, activeforeground=THEME_ACCENT_DARK,
            font=(self.family, 12), anchor="w", highlightthickness=0,
        )
        self.more_toggle.pack(anchor="w", padx=16)

        self.more_frame = tk.Frame(self.root, bg=THEME_BG)
        buttons = tk.Frame(self.more_frame, bg=THEME_BG)
        buttons.pack(fill="x", padx=14, pady=3)
        entries = [
            ("Add photos", self.choose_import),
            ("Clean up uploaded files", self.on_clean),
            ("Restore deleted files", lambda: self.start("restore")),
            ("Check account", lambda: self.start("account")),
            ("iPhone instructions", lambda: self.start("iphone")),
            ("Check status", lambda: self.start("status")),
            ("Open backup folder", open_folder),
            ("Stop backups", lambda: self.start("stop")),
            ("Start backups", lambda: self.start("start")),
            ("Phone drop page on", lambda: self.start("web_start")),
            ("Phone drop page off", lambda: self.start("web_stop")),
            ("Open log", lambda: self.start("log")),
            ("Open photo list", lambda: self.start("list")),
            ("Run diagnostics", lambda: self.start("doctor")),
            ("Check for updates", lambda: self.start("update")),
        ]
        if IS_MAC:
            entries.append(("Open Image Capture", lambda: self.start("image_capture")))
        for index, (label, command) in enumerate(entries):
            tk.Button(
                buttons, text=label, command=command, width=22,
                font=(self.family, 11), bg=THEME_PANEL, fg=THEME_TEXT,
                activebackground=THEME_BG, activeforeground=THEME_TEXT,
                relief="solid", bd=1, highlightthickness=0,
                highlightbackground=THEME_BORDER,
            ).grid(row=index // 3, column=index % 3, padx=3, pady=3, sticky="ew")
        for column in range(3):
            buttons.columnconfigure(column, weight=1)

        style = ttk.Style(self.root)
        try:
            # 'clam' honours our colours; the native macOS theme ignores them
            # and follows dark mode, which is what made this look black.
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "PhotoBackup.Horizontal.TProgressbar",
            background=THEME_ACCENT, troughcolor=THEME_TROUGH,
            bordercolor=THEME_BORDER, lightcolor=THEME_ACCENT, darkcolor=THEME_ACCENT,
            thickness=8,
        )

        self.progress_frame = tk.Frame(self.root, bg=THEME_BG)
        self.progress_frame.pack(fill="x", padx=18, pady=(10, 2))

        # Three-step guide: each step shows its own bar and a one-line status.
        self.step_rows = []
        for index, title in enumerate(
            ("Connect your Google account",
             "Add photos from your phone",
             "Back up to Google Photos"),
            start=1,
        ):
            row = tk.Frame(self.progress_frame, bg=THEME_BG)
            row.pack(fill="x", pady=(8, 0))
            marker = tk.Label(
                row, text=str(index), width=2, anchor="w", bg=THEME_BG,
                fg=THEME_MUTED, font=(self.family, 13, "bold"),
            )
            marker.pack(side="left", anchor="n")
            body = tk.Frame(row, bg=THEME_BG)
            body.pack(side="left", fill="x", expand=True, padx=(8, 0))
            title_label = tk.Label(
                body, text=title, anchor="w", bg=THEME_BG, fg=THEME_MUTED,
                font=(self.family, 13, "bold"),
            )
            title_label.pack(fill="x")
            bar = ttk.Progressbar(
                body, mode="determinate", maximum=100,
                style="PhotoBackup.Horizontal.TProgressbar",
            )
            bar.pack(fill="x", pady=(3, 0))
            detail = tk.Label(
                body, text="", anchor="w", bg=THEME_BG, fg=THEME_MUTED,
                font=(self.family, 11),
            )
            detail.pack(fill="x")
            self.step_rows.append(
                {"marker": marker, "title": title_label, "bar": bar, "detail": detail}
            )
        # Kept for compatibility with code and tests that read the overall bar.
        self.progress = self.step_rows[2]["bar"]
        self.progress_label = self.step_rows[2]["detail"]

        tk.Label(
            self.root, text="Activity log", bg=THEME_BG, fg=THEME_MUTED,
            font=(self.family, 12, "bold"),
        ).pack(anchor="w", padx=18, pady=(10, 2))
        self.status = tk.Text(
            self.root, height=9, wrap="word", font=(self.family, 11),
            bg=THEME_PANEL, fg=THEME_TEXT, insertbackground=THEME_TEXT,
            relief="solid", bd=1, highlightthickness=0,
            highlightbackground=THEME_BORDER, padx=8, pady=6,
        )
        self.status.pack(fill="both", expand=True, padx=18, pady=(0, 10))
        self.status.configure(state="disabled")
        self.last_progress = None
        info(f"Log file: {LOG_PATH}. Set PHOTO_BACKUP_LOG=DEBUG for per-file details.")

        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def log(self, text):
        self.status.configure(state="normal")
        self.status.insert("end", text + "\n")
        self.status.see("end")
        self.status.configure(state="disabled")

    def toggle_more(self):
        if self.more_frame.winfo_manager():
            self.more_frame.pack_forget()
            self.more_toggle.configure(text="▸ More options")
            self.status.configure(height=9)
        else:
            self.more_frame.pack(fill="x", before=self.progress_frame)
            self.more_toggle.configure(text="▾ More options")
            # Give the extra rows their space from the log, not the window.
            self.status.configure(height=4)

    def refresh_guide(self):
        """Show one plain-English next step and make the primary button match it."""
        if self.account_email is None:
            step = "Checking your Google account…"
            label, command = "Please wait…", None
        elif not self.account_email:
            step = (
                "Click the button below. Sign in with a throwaway Google account "
                "(not your main one) and click 'I agree'. You only do this once."
            )
            label, command = "Connect Google account", lambda: self.start("signin")
        else:
            step = (
                "Connect your phone, or copy photos into the 'google-photos' folder "
                "on your Desktop. They upload automatically."
            )
            label, command = "Add photos from phone", self.choose_import

        self.step_label.configure(text=step)
        self.primary_button.configure(text=label, command=command or (lambda: None))
        self.primary_button.configure(state="normal" if command else "disabled")

    def sync_banner(self):
        if self.demo:
            # Demo mode shows a made-up state; do not let real state overwrite it.
            return
        with _banner_lock:
            email = _banner_state["email"]
            backups = _banner_state["backups"]
        if email == self.account_email and backups == self.backups_running:
            return
        self.account_email = email
        self.backups_running = backups
        self.refresh_banner()

    def refresh_banner(self):
        if self.account_email is None:
            foreground = ACCOUNT_COLORS["checking"][1]
            title = "Checking Google account…"
            detail = ""
        elif self.account_email:
            foreground = ACCOUNT_COLORS["signed_in"][1]
            title = f"✓ Signed in as {self.account_email}"
            if self.backups_running is True:
                detail = "Backups are running in the background. You can close this window."
            elif self.backups_running is False:
                detail = "Backups are paused. Open More options and click Start backups."
            else:
                detail = "You will not need to sign in again."
        else:
            foreground = ACCOUNT_COLORS["signed_out"][1]
            title = "Not connected yet"
            detail = "This is a one-time step. Use a throwaway Google account, not your main one."
        # A quiet line of text rather than a coloured block: the title takes a
        # muted state tint, the detail stays neutral.
        for widget in (self.banner, self.banner_title, self.banner_detail):
            widget.configure(bg=THEME_BG)
        self.banner_title.configure(text=title, fg=foreground)
        self.banner_detail.configure(text=detail, fg=THEME_MUTED)
        self.refresh_guide()
        if hasattr(self, "last_progress"):
            self.refresh_steps()

    def start(self, action):
        self.signin_button.configure(state="disabled")
        threading.Thread(target=worker, args=(action,), daemon=True).start()
        self.poll()

    def on_clean(self):
        count = clean_candidate_count()
        if count == 0:
            emit("No verified files are ready for cleanup.")
            return
        if messagebox.askyesno(
            "Clean up uploaded files",
            f"Move {count} verified files to 'Deleted after upload'?\n"
            "They can be restored for 7 days.",
            parent=self.root,
        ):
            self.start("clean")

    def choose_import(self):
        global IMPORT_SCOPE, FORCE_REIMPORT
        dialog = tk.Toplevel(self.root)
        dialog.title("Add photos")
        dialog.geometry("680x490")
        dialog.configure(bg=THEME_BG)
        family = self.family

        def heading(text):
            tk.Label(
                dialog, text=text, font=(family, 14, "bold"),
                bg=THEME_BG, fg=THEME_TEXT, anchor="w",
            ).pack(fill="x", padx=24, pady=(16, 4))

        def choice(text, variable, value):
            tk.Radiobutton(
                dialog, text=text, variable=variable, value=value, anchor="w",
                justify="left", bg=THEME_BG, fg=THEME_TEXT,
                activebackground=THEME_BG, activeforeground=THEME_TEXT,
                selectcolor=THEME_PANEL, font=(family, 12),
                highlightthickness=0,
            ).pack(fill="x", padx=32, pady=2)

        heading("How do you want to add photos?")
        method = tk.StringVar(value="wired")
        for text, value in [
            ("Android phone with a USB cable (easiest)", "wired"),
            ("Android phone over Wi-Fi (no cable)", "wireless"),
            ("Copy the photos into the folder myself", "manual"),
        ]:
            choice(text, method, value)

        heading("Which photos should it copy?")
        scope = tk.StringVar(value=IMPORT_SCOPE)
        for text, value in [
            ("Only photos taken with the camera (skip screenshots and chats)", "camera"),
            ("All photos and videos, except screenshots and chats", "all_except"),
            ("Everything, including screenshots and chats", "everything"),
        ]:
            choice(text, scope, value)

        reimport = tk.BooleanVar(value=False)
        tk.Checkbutton(
            dialog,
            text="Copy photos I imported before (use this after deleting photos from Google Photos)",
            variable=reimport, anchor="w", justify="left", wraplength=560,
            bg=THEME_BG, fg=THEME_TEXT, activebackground=THEME_BG,
            activeforeground=THEME_TEXT, selectcolor=THEME_PANEL,
            font=(family, 12), highlightthickness=0,
        ).pack(fill="x", padx=24, pady=(14, 0))
        tk.Label(
            dialog, text="The app remembers files already copied from this phone and skips them.",
            anchor="w", justify="left", wraplength=560, fg=THEME_MUTED,
            bg=THEME_BG, font=(family, 11),
        ).pack(fill="x", padx=32, pady=(2, 0))

        def confirm():
            IMPORT_SCOPE = scope.get()
            FORCE_REIMPORT = reimport.get()
            selected = method.get()
            dialog.destroy()
            if selected == "manual":
                import_manual()
            else:
                self.start("import_" + selected)

        continue_button = FlatButton(
            dialog, text="Continue", command=confirm,
            font=(family, 13, "bold"),
            bg=THEME_ACCENT, fg="#ffffff", hover=THEME_ACCENT_DARK,
        )
        continue_button.pack(pady=16, padx=24, fill="x")
        dialog.transient(self.root)
        dialog.grab_set()

    def poll(self):
        while True:
            try:
                text = messages.get_nowait()
            except queue.Empty:
                break
            self.log(text)
        self.sync_banner()
        if any(t.is_alive() for t in threading.enumerate() if t.name != "MainThread"):
            self.root.after(250, self.poll)
        else:
            # Re-enable whatever the current step's primary action is.
            self.refresh_guide()

    def _set_step(self, index, state, detail, value):
        row = self.step_rows[index]
        if state == "done":
            marker, colour = "✓", ACCOUNT_COLORS["signed_in"][1]
        elif state == "current":
            marker, colour = str(index + 1), THEME_TEXT
        else:
            marker, colour = str(index + 1), THEME_MUTED
        row["marker"].configure(text=marker, fg=colour)
        row["title"].configure(fg=colour)
        row["detail"].configure(text=detail)
        row["bar"].configure(value=max(0, min(100, value)))

    def refresh_steps(self):
        """Fill the three-step guide from real state."""
        ever, done, total, current = steps_status()
        signed_in = bool(self.account_email)
        plural = "photo" if total == 1 else "photos"

        # 1. Google account
        if signed_in:
            self._set_step(0, "done", f"Connected as {self.account_email}", 100)
        else:
            self._set_step(0, "current", "Not connected yet", 0)

        # 2. Photos added
        if total:
            self._set_step(1, "done", f"{total} {plural} waiting in the folder", 100)
        elif ever:
            self._set_step(1, "done", f"{ever} photos added so far", 100)
        elif signed_in:
            self._set_step(1, "current", "Copy photos into the 'google-photos' folder", 0)
        else:
            self._set_step(1, "pending", "Connect your account first", 0)

        # 3. Upload
        if total:
            percent = done * 100 / total
            detail = current or f"{done} of {total} {plural} uploaded"
            self._set_step(2, "current", detail, percent)
        elif ever:
            self._set_step(2, "done", f"All uploaded. {ever} photos backed up so far.", 100)
        else:
            self._set_step(2, "pending", "Nothing waiting to upload", 0)

        if (done, total) != self.last_progress:
            debug(f"Progress {done} of {total} files uploaded.")
            self.last_progress = (done, total)

    def refresh_progress(self):
        try:
            self.sync_banner()
            self.refresh_steps()
            self.root.after(2000, self.refresh_progress)
        except tk.TclError:
            return

    def close(self):
        stop_event.set()
        if _web_server is not None:
            stop_web_drop()
        self.root.destroy()

    def run(self, demo_state=None):
        """Start the window. demo_state shows a made-up account state without
        touching the real one, for reviewing the interface."""
        if demo_state:
            self.demo = True
            if demo_state == "signed_in":
                self.account_email = "backup-demo@gmail.com"
                self.backups_running = True
            else:
                self.account_email = ""
                self.backups_running = None
            self.refresh_banner()
            self.log(f"Demo mode: showing the '{demo_state}' state. Backups are not started.")
            self.log("Close this window when you are done looking.")
        else:
            self.root.after(800, lambda: self.start("startup"))
        self.root.after(1000, self.refresh_progress)
        self.root.mainloop()


def demo_state_from_args(argv):
    """--demo signed_in / --demo signed_out, defaulting to signed_out."""
    if "--demo" not in argv:
        return None
    return "signed_in" if "signed_in" in argv else "signed_out"


if __name__ == "__main__":
    if "--doctor" in sys.argv:
        print(doctor_report())
    elif "--watch" in sys.argv:
        watch_loop()
    else:
        App().run(demo_state_from_args(sys.argv))
