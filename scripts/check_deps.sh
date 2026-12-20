#!/usr/bin/env bash
# Check that this machine has everything needed to build and boot Chef OS.
# Usage: bash scripts/check_deps.sh   (or: make doctor)
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOOLS_DIR="${CHEF_TOOLS:-$HOME/tools}"
for d in "$TOOLS_DIR/chefos-pkgs/root/usr/bin" "$TOOLS_DIR/qemu-local/usr/bin"; do
  [ -d "$d" ] && PATH="$d:$PATH"
done
export PATH
LIBPATH=""
for d in "$TOOLS_DIR/chefos-pkgs/root/usr/lib/x86_64-linux-gnu" "$TOOLS_DIR/qemu-local/usr/lib/x86_64-linux-gnu"; do
  [ -d "$d" ] && LIBPATH="${LIBPATH:+$LIBPATH:}$d"
done
[ -n "$LIBPATH" ] && export LD_LIBRARY_PATH="$LIBPATH${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

MISSING=0
check_cmd() {
  if command -v "$1" >/dev/null 2>&1; then
    printf '  ok       %-22s %s\n' "$1" "$(command -v "$1")"
  else
    printf '  MISSING  %-22s package: %s\n' "$1" "$2"
    MISSING=$((MISSING + 1))
  fi
}

echo "[doctor] host: $(grep -E '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d= -f2- | tr -d '"' || uname -s) $(uname -m)"
if [ "$(uname -m)" != "x86_64" ]; then
  echo "  WARN     host CPU is $(uname -m); building x86_64 needs an x86_64 host"
fi

echo "[doctor] required build tools"
check_cmd bash "bash"
check_cmd python3 "python3"
check_cmd curl "curl"
check_cmd tar "tar"
check_cmd gzip "gzip"
check_cmd cpio "cpio"
check_cmd xorriso "xorriso"
check_cmd mksquashfs "squashfs-tools"
check_cmd mformat "mtools"
check_cmd mmd "mtools"
check_cmd mcopy "mtools"
check_cmd qemu-system-x86_64 "qemu-system-x86"
check_cmd sha256sum "coreutils"

echo "[doctor] Limine bootloader files"
find_limine() {
  local d
  for d in "$@"; do
    if [ -n "$d" ] && [ -f "$d/BOOTX64.EFI" ] && [ -f "$d/limine-bios-cd.bin" ] \
       && [ -f "$d/limine-bios.sys" ] && [ -f "$d/limine-uefi-cd.bin" ]; then
      printf '%s\n' "$d"
      return 0
    fi
  done
  return 1
}
LIMINE_FOUND=""
if [ -n "${LIMINE_DIR:-}" ]; then
  LIMINE_FOUND="$(find_limine "$LIMINE_DIR" "$LIMINE_DIR/share/limine" || true)"
else
  LIMINE_FOUND="$(find_limine \
    "$TOOLS_DIR/limine/share/limine" "$TOOLS_DIR/limine" "$TOOLS_DIR/share/limine" \
    "$TOOLS_DIR" "$HOME/tools/limine/share/limine" "$HOME/tools/limine" || true)"
fi
if [ -n "$LIMINE_FOUND" ]; then
  echo "  ok       Limine files in $LIMINE_FOUND"
else
  echo "  MISSING  Limine files (BOOTX64.EFI, limine-bios-cd.bin, limine-bios.sys, limine-uefi-cd.bin)"
  echo "           run: bash scripts/fetch_limine.sh   (or set LIMINE_DIR=/path/to/limine/files)"
  MISSING=$((MISSING + 1))
fi

echo "[doctor] optional"
if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then
  echo "  ok       KVM available: QEMU boots fast"
else
  echo "  note     KVM not available: QEMU uses software emulation (TCG); boot and verify are slower"
fi
if [ -n "${QEMU_UEFI:-}" ] && [ "${QEMU_UEFI:-0}" = "1" ]; then
  if [ -f /usr/share/OVMF/OVMF_CODE_4M.fd ] || [ -f /usr/share/ovmf/OVMF_CODE_4M.fd ] \
     || [ -f /usr/share/OVMF/OVMF.fd ] || [ -f /usr/share/ovmf/OVMF.fd ] \
     || [ -f "$TOOLS_DIR/chefos-pkgs/root/usr/share/qemu/OVMF.fd" ]; then
    echo "  ok       OVMF firmware found for QEMU_UEFI=1"
  else
    echo "  note     QEMU_UEFI=1 set but no OVMF firmware found (install edk2-ovmf/ovmf or set OVMF_CODE)"
  fi
fi
FREE_GB="$(df -Pk "$ROOT_DIR" 2>/dev/null | awk 'NR==2 {printf "%d", $4/1024/1024}')"
if [ -n "${FREE_GB:-}" ]; then
  if [ "$FREE_GB" -lt 5 ]; then
    echo "  WARN     only ${FREE_GB} GB free in $ROOT_DIR; the build needs about 5 GB (rootfs, model, ISO)"
  else
    echo "  ok       ${FREE_GB} GB free in $ROOT_DIR"
  fi
fi

if [ "$MISSING" -gt 0 ]; then
  echo
  echo "[doctor] install the missing host packages, for example:"
  echo "  Arch/Omarchy:  sudo pacman -S --needed qemu-full xorriso squashfs-tools mtools cpio curl tar gzip python3 unzip edk2-ovmf"
  echo "  Debian/Ubuntu: sudo apt-get update && sudo apt-get install -y qemu-system-x86 xorriso squashfs-tools mtools cpio curl tar gzip python3 unzip ovmf"
  echo "  Fedora:        sudo dnf install -y qemu-system-x86 xorriso squashfs-tools mtools cpio curl tar gzip python3 unzip edk2-ovmf"
  echo "  Alpine:        sudo apk add qemu-system-x86_64 xorriso squashfs-tools mtools cpio curl tar gzip python3 unzip ovmf"
  echo "Then run: bash scripts/fetch_limine.sh"
  echo "See README.md section 'Quick start' for details."
  exit 1
fi

echo
echo "[doctor] all required tools are present"
echo "Next:"
echo "  make start     # build dist/chef-os.iso and boot it in QEMU"
echo "  make smoke     # headless desktop input check (quick)"
echo "  make verify    # full headless end-to-end check"
