#!/usr/bin/env python3
"""Move selected cleanup targets to ~/.Trash with a manifest."""

import os
import shutil
import sys
from datetime import datetime

HOME = os.path.expanduser("~")
TRASH = os.path.join(HOME, ".Trash")
APPLY = "--apply" in sys.argv
STAMP = datetime.now().strftime("%Y-%m-%d_%H%M%S")
MANIFEST = os.path.join(HOME, f"cleanup-manifest-{STAMP}.txt")

GROUPS = {
    "Old installers": [
        f"{HOME}/Downloads/Windows11_Client_x64_en-us_26300_9457.iso",
        f"{HOME}/Downloads/fw/AP_M426BXXU9DXK2_M426BXXU9DXK2_MQB89143801_REV00_user_low_ship_MULTI_CERT_meta_OS13.tar.md5",
        f"{HOME}/Downloads/ubuntu-26.04.1-live-server-amd64.iso",
        f"{HOME}/Downloads/lineage-20.0-20231103-UNOFFICIAL-a42xq.zip",
        f"{HOME}/Downloads/kayosports/cdm/avd/ndk30.zip",
        f"{HOME}/tools/ghidra_12.1.4.zip",
        f"{HOME}/Downloads/OpenMausBot.dmg",
    ],
    "Caches": [
        f"{HOME}/Library/Caches/ms-playwright",
        f"{HOME}/Library/Caches/Firefox",
        f"{HOME}/Library/Caches/immich-go",
        f"{HOME}/Library/Caches/openmausbot-updater",
        f"{HOME}/Library/Caches/Mozilla",
        f"{HOME}/Library/Caches/go-build",
        f"{HOME}/Library/Caches/Homebrew",
        f"{HOME}/Library/Caches/pip",
        f"{HOME}/.cache/uv",
        f"{HOME}/.cache/frida",
    ],
    "Old tool versions": [
        f"{HOME}/.nvm/versions/node/v22.22.1",
        f"{HOME}/.nvm/versions/node/v24.14.1",
        f"{HOME}/.agent-browser/browsers/chrome-149.0.7827.22",
        f"{HOME}/.warp/remote-server/oz-v0.2026.06.10.09.27.stable_01",
        f"{HOME}/.warp/remote-server/oz-v0.2026.06.17.09.49.stable_02",
        f"{HOME}/.warp/remote-server/oz-v0.2026.07.08.17.54.stable_02",
        f"{HOME}/.warp/remote-server/oz-v0.2026.10.14.08.27.stable_01",
    ],
    "AI model caches": [
        f"{HOME}/.cache/huggingface",
        f"{HOME}/Library/Application Support/FluidIntelligence/Models",
        f"{HOME}/Library/Application Support/FluidAudio/Models",
    ],
    "Google Photos Uploads": [
        f"{HOME}/Google Photos Uploads",
    ],
}


def allocated(path):
    if os.path.islink(path) or os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, dirs, files in os.walk(path):
        for name in files:
            p = os.path.join(root, name)
            try:
                st = os.stat(p, follow_symlinks=False)
                total += st.st_blocks * 512
            except OSError:
                pass
        for name in dirs:
            p = os.path.join(root, name)
            try:
                total += os.lstat(p).st_blocks * 512
            except OSError:
                pass
    return total


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def unique_dest(name):
    dest = os.path.join(TRASH, name)
    if not os.path.lexists(dest):
        return dest
    stem, ext = os.path.splitext(name)
    i = 1
    while True:
        candidate = os.path.join(TRASH, f"{stem}_{i}{ext}")
        if not os.path.lexists(candidate):
            return candidate
        i += 1


lines = []
grand = 0
for group, paths in GROUPS.items():
    lines.append(f"\n[{group}]")
    for src in paths:
        if not os.path.lexists(src):
            lines.append(f"  MISSING  {src}")
            continue
        size = allocated(src)
        grand += size
        dest = unique_dest(os.path.basename(src.rstrip("/")))
        lines.append(f"  {human(size):>9}  {src}")
        if APPLY:
            try:
                os.rename(src, dest)
                lines.append(f"             -> {dest}")
            except OSError as exc:
                lines.append(f"             FAILED: {exc}")

lines.append(f"\nTotal: {human(grand)}")
print("\n".join(lines))

if APPLY:
    with open(MANIFEST, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"Manifest: {MANIFEST}")
else:
    print("Dry run only. Pass --apply to move items to Trash.")
