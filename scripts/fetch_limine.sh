#!/usr/bin/env bash
# Download the pinned prebuilt Limine bootloader files into the tools folder.
# Usage: bash scripts/fetch_limine.sh
# Env:   CHEF_TOOLS=~/tools  LIMINE_DIR=/custom/dir  LIMINE_VERSION=12.12.0
set -euo pipefail

TOOLS_DIR="${CHEF_TOOLS:-$HOME/tools}"
DEST="${LIMINE_DIR:-$TOOLS_DIR/limine/share/limine}"
VERSION="${LIMINE_VERSION:-12.12.0}"
URL="https://github.com/limine-bootloader/limine/releases/download/v${VERSION}/limine-binary.zip"
NEED=(BOOTX64.EFI limine-bios-cd.bin limine-bios.sys limine-uefi-cd.bin)

have_all() {
  local f
  for f in "${NEED[@]}"; do
    [ -f "$1/$f" ] || return 1
  done
  return 0
}

if have_all "$DEST"; then
  echo "[limine] already present in $DEST"
  exit 0
fi

command -v curl >/dev/null 2>&1 || { echo "[limine] ERROR: curl is required" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "[limine] ERROR: python3 is required to unzip the archive" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$DEST"

echo "[limine] downloading Limine v$VERSION binary release"
echo "[limine] source: $URL"
if ! curl -fsSL --retry 3 --retry-delay 2 "$URL" -o "$TMP/limine-binary.zip"; then
  echo "[limine] ERROR: download failed. Get limine-binary.zip from https://github.com/limine-bootloader/limine/releases/tag/v$VERSION" >&2
  echo "[limine] unzip it and set LIMINE_DIR=/path/to/unzipped/files" >&2
  exit 1
fi

python3 - "$TMP/limine-binary.zip" "$TMP/unpack" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as zf:
    zf.extractall(sys.argv[2])
PY

for f in "${NEED[@]}"; do
  src="$(find "$TMP/unpack" -name "$f" -type f | head -1)"
  if [ -z "$src" ]; then
    echo "[limine] ERROR: $f not found in the downloaded archive" >&2
    exit 1
  fi
  cp "$src" "$DEST/$f"
done
chmod 0644 "$DEST"/* 2>/dev/null || true

if have_all "$DEST"; then
  echo "[limine] installed Limine v$VERSION files into $DEST"
else
  echo "[limine] ERROR: files incomplete in $DEST" >&2
  exit 1
fi
