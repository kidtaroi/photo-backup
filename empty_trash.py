#!/usr/bin/env python3
"""Move remaining old Hermes tools to Trash, then empty Trash."""

import os
import shutil

HOME = os.path.expanduser("~")
TRASH = os.path.join(HOME, ".Trash")


def allocated(path):
    total = 0
    if os.path.islink(path) or os.path.isfile(path):
        try:
            return os.lstat(path).st_blocks * 512
        except OSError:
            return 0
    for root, dirs, files in os.walk(path):
        for name in files:
            p = os.path.join(root, name)
            try:
                total += os.stat(p, follow_symlinks=False).st_blocks * 512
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


extra = [
    f"{HOME}/.hermes/tools/node-26.7.0-darwin-arm64",
    f"{HOME}/.hermes/tools/python-3.14.7+20260901-darwin-arm64",
    f"{HOME}/.hermes/tools/uv-0.12.3-darwin-arm64",
]

for src in extra:
    if not os.path.lexists(src):
        print(f"MISSING {src}")
        continue
    name = os.path.basename(src)
    dest = os.path.join(TRASH, name)
    i = 1
    while os.path.lexists(dest):
        stem, ext = os.path.splitext(name)
        dest = os.path.join(TRASH, f"{stem}_{i}{ext}")
        i += 1
    os.rename(src, dest)
    print(f"Moved to Trash: {name} ({human(allocated(dest))})")

freed = 0
failed = []
for name in os.listdir(TRASH):
    path = os.path.join(TRASH, name)
    if os.path.realpath(path).startswith(TRASH + os.sep) is False and os.path.realpath(path) != TRASH:
        failed.append(f"skipped outside Trash: {name}")
        continue
    size = allocated(path)
    try:
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        else:
            shutil.rmtree(path)
        freed += size
    except OSError as exc:
        failed.append(f"{name}: {exc}")

print(f"Emptied Trash: {human(freed)}")
for item in failed:
    print(f"FAILED {item}")
