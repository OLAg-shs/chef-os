#!/usr/bin/env bash
# Quick desktop input smoke check for Chef OS:
# verifies Xorg/libinput devices, click-to-focus (dock <-> xterm), window drag,
# typing into xterm, and typing/submitting a goal in the Chef AI dock.
# Usage: scripts/vm_smoke.sh [--attach]
#   --attach  test an already-running guest (CHEF_AGENT_PORT/QEMU_SERIAL_LOG)
set -euo pipefail
umask 077

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${SMOKE_OUT_DIR:-$ROOT_DIR/build/smoke}"
CTL="$ROOT_DIR/scripts/agent_ctl.sh"
ATTACH=0
if [ "${1:-}" = "--attach" ]; then
  ATTACH=1
fi

PORT="${CHEF_AGENT_PORT:-${SMOKE_HTTP_PORT:-18789}}"
SERIAL_LOG="${QEMU_SERIAL_LOG:-$OUT_DIR/serial.log}"
QEMU_PID=""

log() { echo "[smoke] $*"; }
fail() {
  echo "[smoke] FAIL: $*" >&2
  if [ -f "$SERIAL_LOG" ]; then
    echo "----- serial tail -----" >&2
    tail -n 30 "$SERIAL_LOG" >&2 || true
  fi
  exit 1
}
cleanup() {
  if [ -n "$QEMU_PID" ] && kill -0 "$QEMU_PID" 2>/dev/null; then
    kill "$QEMU_PID" 2>/dev/null || true
    for _ in $(seq 1 20); do
      kill -0 "$QEMU_PID" 2>/dev/null || break
      sleep 0.25
    done
    kill -9 "$QEMU_PID" 2>/dev/null || true
    wait "$QEMU_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR"

if [ "$ATTACH" -eq 0 ]; then
  ISO="${CHEF_ISO_PATH:-$ROOT_DIR/dist/chef-os.iso}"
  [ -f "$ISO" ] || fail "ISO not found: $ISO (run 'make iso' first)"
  rm -f "$SERIAL_LOG" "$OUT_DIR/qemu.log"
  export QEMU_DISPLAY=none
  export QEMU_HTTP_PORT="$PORT"
  export QEMU_SERIAL_LOG="$SERIAL_LOG"
  export QEMU_ACCEL="${QEMU_ACCEL:-tcg}"
  export QEMU_HOST_OLLAMA=0
  log "booting QEMU headless on HTTP port $PORT"
  bash "$ROOT_DIR/scripts/run_qemu.sh" >"$OUT_DIR/qemu.log" 2>&1 &
  QEMU_PID=$!
  deadline=$(( $(date +%s) + ${SMOKE_BOOT_TIMEOUT:-300} ))
  ready=0
  while [ "$(date +%s)" -lt "$deadline" ]; do
    kill -0 "$QEMU_PID" 2>/dev/null || fail "QEMU exited before session became ready"
    if [ -f "$SERIAL_LOG" ] && grep -q "SESSION_READY" "$SERIAL_LOG" 2>/dev/null; then
      ready=1
      break
    fi
    sleep 1
  done
  [ "$ready" -eq 1 ] || fail "timed out waiting for SESSION_READY"
fi
export CHEF_AGENT_PORT="$PORT"
export QEMU_SERIAL_LOG="$SERIAL_LOG"

ctl() { bash "$CTL" --serial "$SERIAL_LOG" "$@"; }
run_shell() {
  ctl tool run_shell "$(python3 -c 'import json,sys; print(json.dumps({"cmd": sys.argv[1]}))' "$1")"
}

log "waiting for chef-agentd"
ctl wait --timeout 60 >/dev/null || fail "chef-agentd not ready"

log "checking Xorg libinput keyboard + pointer devices"
run_shell "cat /run/chef/xorg.log" | python3 -c '
import json, sys, re
d = json.load(sys.stdin)
r = d.get("result") or {}
assert r.get("ok"), d
log = r.get("stdout") or ""
assert "Using input driver \x27libinput\x27" in log, "libinput driver missing from Xorg log"
assert re.search(r"XINPUT: Adding extended input device .*\(type: KEYBOARD", log), \
    "no real keyboard device attached in Xorg"
assert re.search(r"XINPUT: Adding extended input device .*\(type: MOUSE", log), \
    "no real pointer device attached in Xorg"
assert "UnloadModule: \"libinput\"" not in log, "Xorg reset tore down input devices"
print("[smoke] Xorg libinput keyboard + pointer attached")
'

log "opening terminal"
ctl goal "open terminal" --wait 30 >"$OUT_DIR/goal-open.json" || fail "open terminal goal failed"
xid=""
for _ in $(seq 1 20); do
  xid=$(run_shell "xdotool search --class XTerm" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
ids = ((d.get("result") or {}).get("stdout") or "").split()
print(max(ids, key=int) if ids else "")
' || true)
  [ -n "$xid" ] && break
  sleep 0.5
done
[ -n "$xid" ] || fail "xterm window not found"

get_geom() {
  local wid="$1"
  run_shell "xdotool getwindowgeometry --shell $wid" | python3 -c '
import json, sys
d = json.load(sys.stdin)
r = d.get("result") or {}
assert r.get("ok"), d
vals = {}
for line in (r.get("stdout") or "").splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip()
print(int(vals["X"]), int(vals["Y"]), int(vals["WIDTH"]), int(vals["HEIGHT"]))
'
}

dock_entry_xy() {
  run_shell "xdotool search --class ChefAI getwindowgeometry --shell" | python3 -c '
import json, sys
d = json.load(sys.stdin)
r = d.get("result") or {}
assert r.get("ok"), d
vals = {}
for line in (r.get("stdout") or "").splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip()
x, y, w, h = int(vals["X"]), int(vals["Y"]), int(vals["WIDTH"]), int(vals["HEIGHT"])
print(int(x + w * 0.42), int(y + h * 0.5))
'
}

focus_name() {
  run_shell "xdotool getwindowfocus getwindowname" | python3 -c '
import json, sys
d = json.load(sys.stdin)
r = d.get("result") or {}
assert r.get("ok"), d
print((r.get("stdout") or "").strip())
'
}

click_at() {
  ctl tool input_mouse "$(python3 -c '
import json, sys
print(json.dumps({"x": int(sys.argv[1]), "y": int(sys.argv[2]), "action": "click"}))
' "$1" "$2")" >/dev/null || fail "mouse click at $1,$2 failed"
  sleep 0.3
}

log "checking click-to-focus: Chef AI dock then xterm"
read -r dx dy <<<"$(dock_entry_xy)"
click_at "$dx" "$dy"
fname="$(focus_name)"
case "$fname" in
  *"Chef OS"*) log "click focused dock: $fname" ;;
  *) fail "click on Chef AI dock did not focus it (focus=$fname)" ;;
esac

read -r x y w h <<<"$(get_geom "$xid")"
click_at "$((x + w / 2))" "$((y + h / 2))"
fname="$(focus_name)"
case "$fname" in
  *"Chef Terminal"*|*xterm*) log "click focused xterm: $fname" ;;
  *) fail "click on xterm content did not focus it (focus=$fname)" ;;
esac

log "typing into focused xterm"
ctl tool input_keyboard "$(python3 -c '
import json
print(json.dumps({"text": "echo CHEFOS_SMOKE_XTERM_OK > /root/chef-workspace/smoke-xterm.txt"}))
')" >/dev/null || fail "typing into xterm failed"
ctl tool input_keyboard '{"keys":"Return"}' >/dev/null || fail "Return into xterm failed"
sleep 1.2
ctl tool file_ops '{"action":"read","path":"/root/chef-workspace/smoke-xterm.txt"}' | python3 -c '
import json, sys
d = json.load(sys.stdin)
r = d.get("result") or {}
assert r.get("ok"), d
assert "CHEFOS_SMOKE_XTERM_OK" in (r.get("content") or ""), r
print("[smoke] xterm typed command executed")
'

log "dragging xterm by its titlebar"
read -r x y w h <<<"$(get_geom "$xid")"
moved=0
for off in 8 12 6 16 20 24; do
  sx=$((x + w / 2))
  sy=$((y - off))
  pwin=$(run_shell "xdotool mousemove $sx $sy getmouselocation --shell" | python3 -c '
import json, sys
d = json.load(sys.stdin)
r = d.get("result") or {}
for line in (r.get("stdout") or "").splitlines():
    if line.startswith("WINDOW="):
        print(line.split("=", 1)[1])
')
  [ -n "$pwin" ] && [ "$pwin" != "$xid" ] || continue
  mx=$((sx + 30)); my=$((sy + 15))
  ex=$((sx + 90)); ey=$((sy + 45))
  run_shell "xdotool mousemove $sx $sy mousedown 1 sleep 0.3 mousemove $mx $my sleep 0.2 mousemove $ex $ey sleep 0.3 mouseup 1" >/dev/null || true
  sleep 0.5
  read -r nx ny _nw _nh <<<"$(get_geom "$xid")"
  if [ $((nx - x)) -ge 40 ] || [ $((x - nx)) -ge 40 ] || [ $((ny - y)) -ge 20 ] || [ $((y - ny)) -ge 20 ]; then
    log "window dragged (${x},${y}) -> (${nx},${ny})"
    moved=1
    break
  fi
done
[ "$moved" -eq 1 ] || fail "titlebar drag did not move xterm"

log "typing and submitting a goal in the Chef AI dock"
read -r dx dy <<<"$(dock_entry_xy)"
click_at "$dx" "$dy"
fname="$(focus_name)"
case "$fname" in
  *"Chef OS"*) ;;
  *) fail "click on Chef AI dock input did not focus it (focus=$fname)" ;;
esac
ctl tool input_keyboard '{"text":"what can you do?"}' >/dev/null || fail "typing into Chef AI dock failed"
ctl tool input_keyboard '{"keys":"Return"}' >/dev/null || fail "Return in Chef AI dock failed"

deadline=$(( $(date +%s) + 30 ))
submitted=0
state_json=""
while [ "$(date +%s)" -lt "$deadline" ]; do
  state_json="$(ctl state 2>/dev/null || true)"
  if printf '%s' "$state_json" | python3 -c '
import json, sys
try:
    s = json.load(sys.stdin)
except Exception:
    sys.exit(1)
t = s.get("last_task") or {}
sys.exit(0 if t.get("goal") == "what can you do?" and t.get("status") == "completed" else 1)
'; then
    submitted=1
    break
  fi
  sleep 0.5
done
[ "$submitted" -eq 1 ] || fail "goal typed in Chef AI dock did not complete"
printf '%s' "$state_json" | python3 -c '
import json, sys
s = json.load(sys.stdin)
t = s.get("last_task") or {}
assert t.get("goal") == "what can you do?", t
assert t.get("status") == "completed", t
assert (t.get("result") or "").strip(), t
print("[smoke] Chef AI dock submitted goal:", (t.get("result") or "")[:80])
'
log "PASS"
echo "SMOKE PASS"
