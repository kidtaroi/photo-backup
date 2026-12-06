#!/bin/bash
# Double-click this file on macOS.
cd "$(dirname "$0")" || exit 1

SCRIPT_DIR="$(pwd)"
PRIVATE_PY="$HOME/.photo-backup/python/bin/python3"
PY=""

good_python() {
  "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null
}

if command -v python3 >/dev/null 2>&1 && good_python "$(command -v python3)"; then
  PY="$(command -v python3)"
elif [ -x "$PRIVATE_PY" ] && good_python "$PRIVATE_PY"; then
  PY="$PRIVATE_PY"
else
  echo "A compatible Python 3 was not found. Installing a private Python 3.12..."
  ARCH="$(uname -m)"
  case "$ARCH" in
    arm64)
      URL='https://github.com/astral-sh/python-build-standalone/releases/download/20261201/cpython-3.12.16%2B20261201-aarch64-apple-darwin-install_only.tar.gz'
      SHA='0e261d16dc690890b864c7e4895dd353b2b90d53177822ad3c16c5949e1417c2'
      ;;
    x86_64)
      URL='https://github.com/astral-sh/python-build-standalone/releases/download/20261201/cpython-3.12.16%2B20261201-x86_64-apple-darwin-install_only.tar.gz'
      SHA='5f511089f588c511ed3c26bbbc1de5047dcbead229d2a715160f4dd159c0180e'
      ;;
    *)
      echo "Unsupported Mac architecture: $ARCH"
      read -r -p "Press Return to close..."
      exit 1
      ;;
  esac

  mkdir -p "$HOME/.photo-backup" || exit 1
  ARCHIVE="$HOME/.photo-backup/python.tar.gz"
  curl -fL --retry 3 -o "$ARCHIVE" "$URL" || exit 1
  ACTUAL="$(shasum -a 256 "$ARCHIVE" | awk '{print $1}')"
  if [ "$ACTUAL" != "$SHA" ]; then
    echo "Python download failed checksum verification."
    read -r -p "Press Return to close..."
    exit 1
  fi
  tar -xzf "$ARCHIVE" -C "$HOME/.photo-backup" || exit 1
  PY="$PRIVATE_PY"
fi

exec "$PY" "$SCRIPT_DIR/photo_backup.py"
