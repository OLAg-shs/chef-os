#!/usr/bin/env bash
# Build dist/chef-os.iso: Alpine Linux rootfs + custom initramfs + Limine (UEFI + BIOS).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$ROOT_DIR/build"
DIST_DIR="$ROOT_DIR/dist"
ISO_PATH="$DIST_DIR/chef-os.iso"
ROOTFS="$BUILD_DIR/rootfs"
ISO_ROOT="$BUILD_DIR/iso_root"
TOOLS_DIR="${CHEF_TOOLS:-$HOME/tools}"
MODEL_NAME="qwen2.5-1.5b-instruct-q4_k_m.gguf"
MODEL_URL="${CHEF_MODEL_URL:-https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/$MODEL_NAME}"
MODEL_SHA256="${CHEF_MODEL_SHA256:-6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e}"
MODEL_CACHE="$BUILD_DIR/cache/models/$MODEL_NAME"
BAKE_MODEL="${CHEF_BAKE_MODEL:-1}"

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

if [ -n "${LIMINE_DIR:-}" ]; then
  if ! FOUND_LIMINE="$(find_limine "$LIMINE_DIR" "$LIMINE_DIR/share/limine")"; then
    echo "[iso] ERROR: Limine files not found in LIMINE_DIR=$LIMINE_DIR" >&2
    echo "[iso] expected BOOTX64.EFI, limine-bios-cd.bin, limine-bios.sys, limine-uefi-cd.bin" >&2
    exit 1
  fi
else
  if ! FOUND_LIMINE="$(find_limine \
      "$TOOLS_DIR/limine/share/limine" \
      "$TOOLS_DIR/limine" \
      "$TOOLS_DIR/share/limine" \
      "$TOOLS_DIR" \
      "$HOME/tools/limine/share/limine")"; then
    echo "[iso] ERROR: Limine files not found under CHEF_TOOLS=$TOOLS_DIR" >&2
    echo "[iso] set CHEF_TOOLS (tools root) or LIMINE_DIR (dir containing BOOTX64.EFI etc.)" >&2
    exit 1
  fi
fi
LIMINE_DIR="$FOUND_LIMINE"

# User-space server toolchain fallbacks (harmless when absent on other hosts).
for d in "$TOOLS_DIR/chefos-pkgs/root/usr/bin" "$TOOLS_DIR/qemu-local/usr/bin"; do
  [ -d "$d" ] && PATH="$d:$PATH"
done
export PATH
[ -d "$TOOLS_DIR/chefos-pkgs/root/usr/lib/x86_64-linux-gnu" ] && \
  export LD_LIBRARY_PATH="$TOOLS_DIR/chefos-pkgs/root/usr/lib/x86_64-linux-gnu:$TOOLS_DIR/qemu-local/usr/lib/x86_64-linux-gnu:${LD_LIBRARY_PATH:-}"

echo "=== Building Chef OS Linux Live ISO ==="
bash "$ROOT_DIR/scripts/build_rootfs.sh"

KVER="$(ls "$ROOTFS/lib/modules" | head -1)"
echo "[iso] overlay session + agent + UI (kernel $KVER)"
cp -a "$ROOT_DIR/image/overlay/." "$ROOTFS/"
mkdir -p "$ROOTFS/usr/share/backgrounds"
if [ -f "$ROOT_DIR/image/chef-wallpaper.png" ]; then
  cp "$ROOT_DIR/image/chef-wallpaper.png" "$ROOTFS/usr/share/backgrounds/chef-os.png"
else
  python3 "$ROOT_DIR/scripts/make_wallpaper.py" "$ROOTFS/usr/share/backgrounds/chef-os.png"
fi

rm -rf "$ROOTFS/usr/local/lib/chef-agent" "$ROOTFS/usr/local/lib/chef-os"
mkdir -p "$ROOTFS/usr/local/lib/chef-agent/agentd" "$ROOTFS/usr/local/lib/chef-os"
cp "$ROOT_DIR"/agentd/*.py "$ROOTFS/usr/local/lib/chef-agent/agentd/"
cp "$ROOT_DIR"/ui/*.py "$ROOTFS/usr/local/lib/chef-os/"
find "$ROOTFS/usr/local/lib/chef-agent" "$ROOTFS/usr/local/lib/chef-os" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
chmod 0755 "$ROOTFS/etc/init.d/rcS" \
  "$ROOTFS/usr/local/bin/chef-session" \
  "$ROOTFS/usr/local/bin/chef-modeld" \
  "$ROOTFS/usr/local/bin/chef-agentd" \
  "$ROOTFS/usr/local/bin/chef-ui" \
  "$ROOTFS/usr/local/bin/chef-lock" \
  "$ROOTFS/usr/local/bin/udhcpc.script"

case "$BAKE_MODEL" in
  1)
    mkdir -p "$BUILD_DIR/cache/models"
    if [ ! -s "$MODEL_CACHE" ]; then
      echo "[iso] downloading pinned model $MODEL_NAME"
      curl -fsSL --retry 3 --retry-delay 2 "$MODEL_URL" -o "$MODEL_CACHE.tmp"
      mv "$MODEL_CACHE.tmp" "$MODEL_CACHE"
    fi
    if ! echo "$MODEL_SHA256  $MODEL_CACHE" | sha256sum -c - >/dev/null 2>&1; then
      echo "[iso] ERROR: model checksum mismatch: $MODEL_CACHE" >&2
      exit 1
    fi
    mkdir -p "$ROOTFS/usr/local/share/chef-models"
    rm -f "$ROOTFS/usr/local/share/chef-models/"*.gguf
    cp "$MODEL_CACHE" "$ROOTFS/usr/local/share/chef-models/$MODEL_NAME"
    chmod 0644 "$ROOTFS/usr/local/share/chef-models/$MODEL_NAME"
    echo "[iso] baked model $MODEL_NAME into /usr/local/share/chef-models"
    ;;
  0)
    rm -rf "$ROOTFS/usr/local/share/chef-models"
    echo "[iso] lite ISO: no baked model (attach a GGUF model disk or set CHEF_MODEL_PATH)"
    ;;
  *)
    echo "[iso] ERROR: CHEF_BAKE_MODEL must be 1 (bake model) or 0 (lite ISO)" >&2
    exit 1
    ;;
esac

echo "[iso] building squashfs rootfs"
rm -f "$BUILD_DIR/rootfs.sfs"
mksquashfs "$ROOTFS" "$BUILD_DIR/rootfs.sfs" \
  -noappend -comp zstd -Xcompression-level 3 -all-root -no-xattrs -repro-time 0 -no-progress \
  >/dev/null

echo "[iso] building initramfs"
IR="$BUILD_DIR/initramfs"
rm -rf "$IR"
mkdir -p "$IR/bin" "$IR/sbin" "$IR/dev" "$IR/proc" "$IR/sys" "$IR/run" \
         "$IR/cdrom" "$IR/lower" "$IR/newroot" "$IR/lib" "$IR/lib/modules/$KVER"
cp "$ROOTFS/bin/busybox" "$IR/bin/busybox"
chmod 0755 "$IR/bin/busybox"
ln -s busybox "$IR/bin/sh"
cp "$ROOTFS/lib/ld-musl-x86_64.so.1" "$IR/lib/"
ln -s ld-musl-x86_64.so.1 "$IR/lib/libc.musl-x86_64.so.1"
cp -a "$ROOTFS/lib/modules/$KVER/." "$IR/lib/modules/$KVER/"
cp "$ROOT_DIR/image/initramfs/init" "$IR/init"
chmod 0755 "$IR/init"
rm -f "$BUILD_DIR/initramfs-lts"
(cd "$IR" && find . -print0 | sort -z | cpio --null -o --format=newc --owner=0:0 2>/dev/null | gzip -9 -n) \
  > "$BUILD_DIR/initramfs-lts"

echo "[iso] assembling ISO tree"
rm -rf "$ISO_ROOT"
mkdir -p "$ISO_ROOT/boot" "$ISO_ROOT/EFI/BOOT" "$ISO_ROOT/chef" "$DIST_DIR"
cp "$BUILD_DIR/kernel/vmlinuz-lts" "$ISO_ROOT/boot/vmlinuz-lts"
cp "$BUILD_DIR/initramfs-lts" "$ISO_ROOT/boot/initramfs-lts"
cp "$BUILD_DIR/rootfs.sfs" "$ISO_ROOT/chef/rootfs.sfs"
cp "$ROOT_DIR/image/limine.conf" "$ISO_ROOT/boot/limine.conf"
cp "$LIMINE_DIR/BOOTX64.EFI" "$ISO_ROOT/EFI/BOOT/BOOTX64.EFI"
cp "$LIMINE_DIR/limine-bios-cd.bin" "$ISO_ROOT/boot/"
cp "$LIMINE_DIR/limine-bios.sys" "$ISO_ROOT/boot/"
cp "$LIMINE_DIR/limine-uefi-cd.bin" "$ISO_ROOT/boot/"

EFI_IMG="$BUILD_DIR/efi.img"
dd if=/dev/zero of="$EFI_IMG" bs=512 count=8192 status=none
mformat -i "$EFI_IMG" -F ::
mmd -i "$EFI_IMG" ::/EFI ::/EFI/BOOT
mcopy -i "$EFI_IMG" "$LIMINE_DIR/BOOTX64.EFI" ::/EFI/BOOT/BOOTX64.EFI
cp "$EFI_IMG" "$ISO_ROOT/boot/efi.img"

echo "[iso] writing hybrid UEFI/BIOS ISO"
rm -f "$ISO_PATH"
xorriso -as mkisofs -R -r -J -V CHEF_OS \
  -b boot/limine-bios-cd.bin \
  -no-emul-boot -boot-load-size 4 -boot-info-table \
  --efi-boot boot/limine-uefi-cd.bin \
  -efi-boot-part --efi-boot-image --protective-msdos-label \
  "$ISO_ROOT" -o "$ISO_PATH" >/dev/null

SIZE="$(du -h "$ISO_PATH" | cut -f1)"
echo "=== Chef OS ISO Created: $ISO_PATH ($SIZE) ==="
