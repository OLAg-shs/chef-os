#!/usr/bin/env bash
# Reproducible Alpine Linux base rootfs for Chef OS (user-space, no root required).
# First run downloads Alpine v3.21 packages into build/cache; later runs reuse build/rootfs.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$ROOT_DIR/build"
ROOTFS="$BUILD_DIR/rootfs"
CACHE_DIR="$BUILD_DIR/cache"
MARKER="$BUILD_DIR/.rootfs-ready"

ALPINE_BRANCH="${ALPINE_BRANCH:-v3.21}"
ALPINE_MIRROR="${ALPINE_MIRROR:-https://dl-cdn.alpinelinux.org/alpine}"
MINIROOTFS="alpine-minirootfs-3.21.9-x86_64.tar.gz"
APK_TOOLS="apk-tools-static-2.14.14-r0.apk"
MINIROOTFS_SHA256="3d5912d47e004ac77746d63ab848abd9e37164465cf1c866eb574bc526135012"
APK_TOOLS_SHA256="76be87c225cae8a5462d9849c8d770c80fba2260d924ed77033bdf91474ddba9"

PACKAGES=(
  python3 python3-tkinter eudev linux-lts
  xorg-server xf86-input-libinput xf86-video-vmware
  xinit openbox xterm xdotool xrandr xsetroot tint2 scrot feh
  font-dejavu font-misc-misc xkeyboard-config imagemagick
  picom rofi font-jetbrains-mono-nerd papirus-icon-theme fastfetch jq xclip
  util-linux-misc dillo
)

# Embedded local inference (Alpine edge llama.cpp + its edge OpenSSL runtime).
# Pinned versions keep the live image reproducible; the base stays on v3.21.
EDGE_PACKAGES=(
  libssl3=3.5.10-r0 libcrypto3=3.5.10-r0
  llama-server=1.2.0-r0 llama-cli=1.2.0-r0
)

# Kernel modules needed by QEMU and VirtualBox (plus their dependencies),
# including read-only model-disk filesystems and USB/SATA/virtio storage.
FEATURE_MODULES=(
  isofs squashfs overlay loop sr_mod cdrom ata_piix ahci sd_mod
  virtio_blk virtio_scsi virtio_pci virtio-gpu bochs vmwgfx vboxvideo simpledrm qxl
  evdev psmouse usbhid hid_generic hid_multitouch xhci-pci ehci-pci uhci-hcd usbcore
  virtio_net e1000 e1000e af_packet
  ext4 vfat fat exfat ntfs3 nls_cp437 nls_utf8 nls_iso8859_1 usb-storage uas
)

if [ "${FORCE_ROOTFS:-0}" != "1" ] && [ -x "$ROOTFS/bin/busybox" ] && [ -x "$ROOTFS/usr/bin/llama-server" ] && [ -f "$MARKER" ] && [ -f "$BUILD_DIR/kernel/vmlinuz-lts" ]; then
  echo "[rootfs] reusing cached $ROOTFS"
  exit 0
fi

mkdir -p "$CACHE_DIR" "$BUILD_DIR/kernel" "$BUILD_DIR/tools"
rm -rf "$ROOTFS" "$MARKER"
mkdir -p "$ROOTFS"

fetch() {
  local url="$1" out="$2" expect="$3"
  if [ ! -s "$out" ]; then
    echo "[rootfs] fetching $(basename "$out")"
    curl -fsSL --retry 3 --retry-delay 2 "$url" -o "$out"
  fi
  if [ -n "$expect" ]; then
    echo "$expect  $out" | sha256sum -c - >/dev/null || {
      echo "[rootfs] ERROR: checksum mismatch for $(basename "$out")" >&2
      exit 1
    }
  fi
}

MINI_URL="$ALPINE_MIRROR/$ALPINE_BRANCH/releases/x86_64/$MINIROOTFS"
APK_URL="$ALPINE_MIRROR/$ALPINE_BRANCH/main/x86_64/$APK_TOOLS"
fetch "$MINI_URL" "$CACHE_DIR/$MINIROOTFS" "$MINIROOTFS_SHA256"
fetch "$APK_URL" "$CACHE_DIR/$APK_TOOLS" "$APK_TOOLS_SHA256"

echo "[rootfs] extracting Alpine minirootfs"
tar -xzf "$CACHE_DIR/$MINIROOTFS" -C "$ROOTFS" 2>/dev/null || tar -xzf "$CACHE_DIR/$MINIROOTFS" -C "$ROOTFS"

if [ ! -x "$BUILD_DIR/tools/sbin/apk.static" ]; then
  tar -xzf "$CACHE_DIR/$APK_TOOLS" -C "$BUILD_DIR/tools" sbin/apk.static 2>/dev/null || \
    (mkdir -p "$BUILD_DIR/tools/apk-extract" && tar -xzf "$CACHE_DIR/$APK_TOOLS" -C "$BUILD_DIR/tools/apk-extract" && \
     cp "$(find "$BUILD_DIR/tools/apk-extract" -name apk.static | head -1)" "$BUILD_DIR/tools/sbin/apk.static" && chmod +x "$BUILD_DIR/tools/sbin/apk.static")
fi
APK="$BUILD_DIR/tools/sbin/apk.static"
chmod +x "$APK"
mkdir -p "$CACHE_DIR/apk"

INITDB=()
[ -f "$ROOTFS/lib/apk/db/installed" ] || INITDB=(--initdb)

echo "[rootfs] installing userspace + display stack (user-space apk --root)"
"$APK" --root "$ROOTFS" "${INITDB[@]}" --arch x86_64 \
  --repository "$ALPINE_MIRROR/$ALPINE_BRANCH/main" \
  --repository "$ALPINE_MIRROR/$ALPINE_BRANCH/community" \
  --no-scripts --cache-dir "$CACHE_DIR/apk" \
  add "${PACKAGES[@]}" >"$BUILD_DIR/apk-install.log" 2>&1 || {
    tail -40 "$BUILD_DIR/apk-install.log"
    exit 1
  }
echo "[rootfs] installing embedded llama.cpp runtime"
"$APK" --root "$ROOTFS" --arch x86_64 \
  --repository "$ALPINE_MIRROR/$ALPINE_BRANCH/main" \
  --repository "$ALPINE_MIRROR/$ALPINE_BRANCH/community" \
  --repository "$ALPINE_MIRROR/edge/main" \
  --repository "$ALPINE_MIRROR/edge/community" \
  --no-scripts --no-cache \
  add "${EDGE_PACKAGES[@]}" >>"$BUILD_DIR/apk-install.log" 2>&1 || {
    tail -40 "$BUILD_DIR/apk-install.log"
    exit 1
  }
echo "[rootfs] installed $(ls "$ROOTFS/lib/apk/db/installed" >/dev/null && grep -c '^P:' "$ROOTFS/lib/apk/db/installed") packages"

KVER="$(ls "$ROOTFS/lib/modules" | head -1)"
if [ -z "$KVER" ]; then
  echo "[rootfs] ERROR: kernel module directory missing" >&2
  exit 1
fi
echo "[rootfs] kernel $KVER"

# Alpine ships compressed modules; kmod/busybox modprobe in this image use plain .ko.
find "$ROOTFS/lib/modules/$KVER" -name '*.ko.gz' -print0 | \
  xargs -0 -r -n1 -P4 gunzip -f
depmod -b "$ROOTFS" "$KVER"

echo "[rootfs] pruning kernel modules to QEMU/VirtualBox feature set"
MODULE_LIST="$BUILD_DIR/module-files.txt"
: > "$MODULE_LIST"
for mod in "${FEATURE_MODULES[@]}"; do
  modprobe -d "$ROOTFS" -S "$KVER" --show-depends "$mod" 2>/dev/null | \
    awk '$1 == "insmod" { print $2 }' >> "$MODULE_LIST" || true
done
sed -i "\#^$ROOTFS/lib/modules/$KVER/#!d" "$MODULE_LIST"
sort -u -o "$MODULE_LIST" "$MODULE_LIST"
if [ "$(wc -l < "$MODULE_LIST")" -lt 10 ]; then
  echo "[rootfs] ERROR: module dependency resolution failed" >&2
  cat "$MODULE_LIST" >&2
  exit 1
fi

PRUNED="$BUILD_DIR/modules-pruned"
rm -rf "$PRUNED"
while IFS= read -r modpath; do
  rel="${modpath#"$ROOTFS/lib/modules/$KVER/"}"
  mkdir -p "$PRUNED/$(dirname "$rel")"
  cp -a "$modpath" "$PRUNED/$rel"
done < "$MODULE_LIST"
for meta in modules.builtin modules.builtin.modinfo modules.order; do
  [ -f "$ROOTFS/lib/modules/$KVER/$meta" ] && cp -a "$ROOTFS/lib/modules/$KVER/$meta" "$PRUNED/$meta"
done
rm -rf "$ROOTFS/lib/modules/$KVER"
mv "$PRUNED" "$ROOTFS/lib/modules/$KVER"
depmod -b "$ROOTFS" "$KVER"

cp "$ROOTFS/boot/vmlinuz-lts" "$BUILD_DIR/kernel/vmlinuz-lts"
cp "$ROOTFS/boot/config-$KVER" "$BUILD_DIR/kernel/kernel.config" 2>/dev/null || true
mkdir -p "$ROOTFS/boot"
rm -rf "$ROOTFS/boot/"* "$ROOTFS/var/cache/apk/"* 2>/dev/null || true

touch "$MARKER"
echo "[rootfs] ready: $ROOTFS ($(du -sh "$ROOTFS" | cut -f1), modules: $(wc -l < "$MODULE_LIST"))"
