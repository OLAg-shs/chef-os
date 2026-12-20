#!/usr/bin/env bash
# Launch Chef OS live ISO in QEMU (BIOS). Works headless and with a GUI.
# Env: QEMU_DISPLAY=auto|none|gtk|sdl, QEMU_HTTP_PORT=18787, QEMU_SERIAL_LOG=...,
#      QEMU_MEM=4096, QEMU_SMP=4, QEMU_ACCEL=auto|tcg|kvm,
#      QEMU_HOST_OLLAMA=0|1|auto (expose host Ollama at guest 10.0.2.100:11434; off unless set),
#      QEMU_DEV_PORTS="18000,18080" (guest dev-server ports forwarded to host 127.0.0.1),
#      QEMU_MODEL_DISK=path/to/gguf-disk.img (attached read-only via virtio),
#      QEMU_EXTRA="..."
set -euo pipefail
umask 077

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

ISO_PATH="${1:-$ROOT_DIR/dist/chef-os.iso}"
if [ ! -f "$ISO_PATH" ]; then
  echo "ISO not found: $ISO_PATH (run 'make iso' first)" >&2
  exit 1
fi

SERIAL_LOG="${QEMU_SERIAL_LOG:-$ROOT_DIR/build/qemu-serial.log}"
HTTP_PORT="${QEMU_HTTP_PORT:-18787}"
MODE="${QEMU_DISPLAY:-auto}"
if [ "$MODE" = "auto" ]; then
  if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then MODE="gtk"; else MODE="none"; fi
fi

QEMU_SHARE=""
for d in "$TOOLS_DIR/chefos-pkgs/root/usr/share/qemu" "$TOOLS_DIR/qemu-local/usr/share/qemu" /usr/share/qemu; do
  if [ -f "$d/bios.bin" ]; then QEMU_SHARE="$d"; break; fi
done

ACCEL_ARGS=(-accel tcg,thread=multi -cpu max)
if [ "${QEMU_ACCEL:-auto}" != "tcg" ] && [ -r /dev/kvm ] && [ -w /dev/kvm ]; then
  ACCEL_ARGS=(-accel kvm -cpu host)
fi

mkdir -p "$(dirname "$SERIAL_LOG")"
rm -f "$SERIAL_LOG"
(umask 077; : > "$SERIAL_LOG")
chmod 600 "$SERIAL_LOG"

NETDEV="user,id=net0,hostfwd=tcp:127.0.0.1:${HTTP_PORT}-:8787"
DEV_PORTS="${QEMU_DEV_PORTS:-18000,18080}"
DEV_PORT_LIST=""
port_busy() {
  python3 - "$1" <<'PY'
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind(("127.0.0.1", int(sys.argv[1])))
except OSError:
    sys.exit(0)
finally:
    s.close()
sys.exit(1)
PY
}
for spec in ${DEV_PORTS//,/ }; do
  case "$spec" in
    *-*)
      lo="${spec%-*}"; hi="${spec#*-}"
      if ! [[ "$lo" =~ ^[0-9]+$ && "$hi" =~ ^[0-9]+$ ]] || [ "$lo" -lt 1 ] || [ "$hi" -gt 65535 ] || [ "$lo" -gt "$hi" ]; then
        echo "[qemu] invalid QEMU_DEV_PORTS entry: $spec" >&2; exit 1
      fi
      range_ports=$(seq "$lo" "$hi")
      ;;
    *)
      if ! [[ "$spec" =~ ^[0-9]+$ ]] || [ "$spec" -lt 1 ] || [ "$spec" -gt 65535 ]; then
        echo "[qemu] invalid QEMU_DEV_PORTS entry: $spec" >&2; exit 1
      fi
      range_ports="$spec"
      ;;
  esac
  for p in $range_ports; do
    if port_busy "$p"; then
      echo "[qemu] dev port $p is already in use on host 127.0.0.1; set QEMU_DEV_PORTS to free ports (and pass chef.dev_ports=... in the guest)" >&2
      exit 1
    fi
    NETDEV="$NETDEV,hostfwd=tcp:127.0.0.1:${p}-:${p}"
    DEV_PORT_LIST="${DEV_PORT_LIST:+$DEV_PORT_LIST,}$p"
  done
done
HOST_OLLAMA="${QEMU_HOST_OLLAMA:-0}"
if [ "$HOST_OLLAMA" != "0" ]; then
  if python3 -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=1).read(1)' >/dev/null 2>&1; then
    # cmd: spawns a fresh relay per guest connection (persistent chardevs only handle one connection).
    if command -v nc >/dev/null 2>&1; then
      NETDEV="$NETDEV,guestfwd=tcp:10.0.2.100:11434-cmd:nc -N 127.0.0.1 11434"
      echo "[qemu] host Ollama relay: guest 10.0.2.100:11434 -> host 127.0.0.1:11434 (nc per connection)"
    elif command -v socat >/dev/null 2>&1; then
      NETDEV="$NETDEV,guestfwd=tcp:10.0.2.100:11434-cmd:socat - TCP:127.0.0.1:11434"
      echo "[qemu] host Ollama relay: guest 10.0.2.100:11434 -> host 127.0.0.1:11434 (socat per connection)"
    else
      echo "[qemu] WARNING: nc/socat not found; guest cannot reach host Ollama" >&2
    fi
  elif [ "$HOST_OLLAMA" = "1" ]; then
    echo "[qemu] WARNING: QEMU_HOST_OLLAMA=1 but host Ollama is not reachable at 127.0.0.1:11434" >&2
  else
    echo "[qemu] host Ollama not reachable at 127.0.0.1:11434; guest will use the offline planner unless CHEF_OLLAMA_URL points elsewhere" >&2
  fi
fi

ARGS=(
  -machine pc
  "${ACCEL_ARGS[@]}"
  -m "${QEMU_MEM:-4096}" -smp "${QEMU_SMP:-4}"
  -boot order=d
  -drive "file=$ISO_PATH,media=cdrom,readonly=on,format=raw"
  -vga std
  -usb -device usb-tablet
  -netdev "$NETDEV"
  -device e1000,netdev=net0
  -no-reboot
  -serial "file:$SERIAL_LOG"
  -monitor none
)
if [ "${QEMU_UEFI:-0}" = "1" ]; then
  OVMF_CODE="${OVMF_CODE:-}"
  if [ -z "$OVMF_CODE" ]; then
    for f in /usr/share/OVMF/OVMF_CODE_4M.fd /usr/share/ovmf/OVMF_CODE_4M.fd \
             /usr/share/OVMF/OVMF.fd /usr/share/ovmf/OVMF.fd \
             "$TOOLS_DIR/chefos-pkgs/root/usr/share/qemu/OVMF.fd"; do
      [ -f "$f" ] && { OVMF_CODE="$f"; break; }
    done
  fi
  if [ -z "$OVMF_CODE" ] || [ ! -f "$OVMF_CODE" ]; then
    echo "QEMU_UEFI=1 but no OVMF firmware found (set OVMF_CODE=...)" >&2
    exit 1
  fi
  UEFI_VARS="${QEMU_UEFI_VARS:-$(dirname "$SERIAL_LOG")/uefi-vars.fd}"
  OVMF_VARS="${OVMF_VARS:-}"
  if [ -z "$OVMF_VARS" ]; then
    for f in "$(dirname "$OVMF_CODE")/OVMF_VARS_4M.fd" \
             "$TOOLS_DIR/chefos-pkgs/root/usr/share/OVMF/OVMF_VARS_4M.fd" \
             /usr/share/OVMF/OVMF_VARS_4M.fd /usr/share/ovmf/OVMF_VARS_4M.fd \
             /usr/share/OVMF/OVMF_VARS.fd /usr/share/ovmf/OVMF_VARS.fd; do
      [ -f "$f" ] && { OVMF_VARS="$f"; break; }
    done
  fi
  mkdir -p "$(dirname "$UEFI_VARS")"
  if [ -n "$OVMF_VARS" ] && [ -f "$OVMF_VARS" ]; then cp "$OVMF_VARS" "$UEFI_VARS"; else : > "$UEFI_VARS"; fi
  ARGS+=(-drive "if=pflash,format=raw,readonly=on,file=$OVMF_CODE")
  ARGS+=(-drive "if=pflash,format=raw,file=$UEFI_VARS")
  echo "[qemu] UEFI firmware: $OVMF_CODE"
fi

[ -n "$QEMU_SHARE" ] && ARGS+=(-L "$QEMU_SHARE")
case "$MODE" in
  none) ARGS+=(-display none) ;;
  gtk)  ARGS+=(-display gtk) ;;
  sdl)  ARGS+=(-display sdl) ;;
  *)    echo "unknown QEMU_DISPLAY=$MODE (use auto|none|gtk|sdl)" >&2; exit 1 ;;
esac
if [ -n "${QEMU_MODEL_DISK:-}" ]; then
  if [ ! -f "$QEMU_MODEL_DISK" ]; then
    echo "QEMU_MODEL_DISK not found: $QEMU_MODEL_DISK" >&2
    exit 1
  fi
  ARGS+=(-drive "file=$QEMU_MODEL_DISK,format=raw,if=virtio,readonly=on")
  echo "[qemu] model disk attached read-only (virtio): $QEMU_MODEL_DISK"
fi
if [ -n "${QEMU_EXTRA:-}" ]; then
  # shellcheck disable=SC2206
  ARGS+=(${QEMU_EXTRA})
fi

echo "[qemu] iso=$ISO_PATH display=$MODE serial=$SERIAL_LOG http=127.0.0.1:${HTTP_PORT}->guest:8787"
if [ -n "$DEV_PORT_LIST" ]; then
  echo "[qemu] dev server ports forwarded 127.0.0.1:<port> -> guest:<port>: $DEV_PORT_LIST (pass chef.dev_ports=$DEV_PORT_LIST on the guest cmdline if you change the default)"
fi
exec qemu-system-x86_64 "${ARGS[@]}" "$@"
