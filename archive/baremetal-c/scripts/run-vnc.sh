#!/usr/bin/env bash
# run-vnc.sh — fire QEMU with VNC display for real-time OS preview from your machine
# Usage: bash scripts/run-vnc.sh
#   - QEMU runs on bronsoftlab (100.70.173.22)
#   - VNC display on port 5900 (default; override via VNC_PORT env var)
#   - SSH tunnel already needed: ssh -N -L <local_port>:127.0.0.1:<local_port> bronsoftlab@100.70.173.22
#   - Then connect TigerVNC / RealVNC to: localhost:<local_port>
#   - Ctrl+C in this terminal stops QEMU

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

# Environment: user-space toolchain + OVMF + Limine + Qemu share (keymaps + file lookups)
export PATH="/home/bronsoftlab/tools/chefos-pkgs/root/usr/bin:/home/bronsoftlab/tools/nasm:$PATH"
export LD_LIBRARY_PATH="/home/bronsoftlab/tools/chefos-pkgs/root/usr/lib/x86_64-linux-gnu:/home/bronsoftlab/tools/qemu-local/usr/lib/x86_64-linux-gnu"
export QSHARE="/home/bronsoftlab/tools/qemu-local/usr/share/qemu"

QISO="$PROJECT_DIR/dist/chef-os.iso"
VNC_PORT="${VNC_PORT:-5900}"

# Ensure log directory exists
mkdir -p "$PROJECT_DIR/logs"

echo "=== Starting QEMU with VNC (port $VNC_PORT) ==="
echo "Chef OS ISO: $QISO"
echo "OVMF: /usr/share/OVMF/OVMF_CODE_4M.fd"
echo "QEMU share (keymaps): $QSHARE"
echo "SSH tunnel needed: ssh -N -L $VNC_PORT:127.0.0.1:$VNC_PORT bronsoftlab@100.70.173.22"
echo "Then connect TigerVNC to: localhost:$VNC_PORT"
echo "Ctrl+C to stop QEMU"
echo ""

QEMU_OPTS=(
  -m 2G -smp 2
  -drive if=pflash,format=raw,readonly=on,file="/usr/share/OVMF/OVMF_CODE_4M.fd"
  -cdrom "$QISO"
  -vnc :0
  -L "$QSHARE"
  -usb
  -device usb-tablet
  -no-reboot
)

# Note: we do NOT use -display none here, because QEMU needs a video output
# for the VNC input pipeline to forward pointer events as PS/2 mouse interrupts.
# If you prefer absolute mouse mode, add: -usb -device usb-tablet

timeout 3600 qemu-system-x86_64 "${QEMU_OPTS[@]}" > "$PROJECT_DIR/logs/qemu-vnc.log" 2>&1 &
QEMU_PID=$!
echo "QEMU started with PID $QEMU_PID"

# Wait for Ctrl+C, then kill QEMU
trap "kill $QEMU_PID 2>/dev/null; echo 'Stopped QEMU'; exit 0" INT TERM
wait