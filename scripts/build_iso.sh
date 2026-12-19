#!/usr/bin/env bash
# Build dist/chef-os.iso: Alpine Linux rootfs + custom initramfs + Limine (UEFI + BIOS).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$ROOT_DIR/build"
DIST_DIR="$ROOT_DIR/dist"
ISO_PATH="$DIST_DIR/chef-os.iso"
ROOTFS="$BUILD_DIR/rootfs"
ISO_ROOT="$BUILD_DIR/iso_root"
TOOLS_DIR="${CHEF_TOOLS:-/home/bronsoftlab/tools}"
LIMINE_DIR="${LIMINE_DIR:-$TOOLS_DIR/limine/share/limine}"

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
python3 "$ROOT_DIR/scripts/make_wallpaper.py" "$ROOTFS/usr/share/backgrounds/chef-os.png"

rm -rf "$ROOTFS/usr/local/lib/chef-agent" "$ROOTFS/usr/local/lib/chef-os"
mkdir -p "$ROOTFS/usr/local/lib/chef-agent/agentd" "$ROOTFS/usr/local/lib/chef-os"
cp "$ROOT_DIR"/agentd/*.py "$ROOTFS/usr/local/lib/chef-agent/agentd/"
cp "$ROOT_DIR"/ui/*.py "$ROOTFS/usr/local/lib/chef-os/"
find "$ROOTFS/usr/local/lib/chef-agent" "$ROOTFS/usr/local/lib/chef-os" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
chmod 0755 "$ROOTFS/etc/init.d/rcS" \
  "$ROOTFS/usr/local/bin/chef-session" \
  "$ROOTFS/usr/local/bin/chef-agentd" \
  "$ROOTFS/usr/local/bin/chef-ui" \
  "$ROOTFS/usr/local/bin/udhcpc.script"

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
