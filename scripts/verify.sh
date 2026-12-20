#!/usr/bin/env bash
# End-to-end check: build ISO, boot headless in QEMU, confirm compositor + agent,
# capture a non-blank screenshot, inject mouse/keyboard, and run a goal to completion.
set -euo pipefail
umask 077

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="$ROOT_DIR/build/verify"
SERIAL_LOG="$OUT_DIR/serial.log"
PORT="${QEMU_HTTP_PORT:-18787}"
BOOT_TIMEOUT="${VERIFY_BOOT_TIMEOUT:-300}"
CTL="$ROOT_DIR/scripts/agent_ctl.sh"
QEMU_PID=""
PASS=0

log()  { echo "[verify] $*"; }
fail() {
  echo "[verify] FAIL: $*" >&2
  echo "----- serial tail -----" >&2
  [ -f "$SERIAL_LOG" ] && tail -n 60 "$SERIAL_LOG" >&2 || true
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
log "running host-side agent logic self-check"
python3 "$ROOT_DIR/scripts/selfcheck_agent.py" || fail "agent logic self-check failed"
if [ "${VERIFY_SKIP_BUILD:-0}" != "1" ] || [ ! -f "$ROOT_DIR/dist/chef-os.iso" ]; then
  log "building ISO"
  bash "$ROOT_DIR/scripts/build_iso.sh"
fi

rm -f "$SERIAL_LOG" "$OUT_DIR/screenshot.png" "$OUT_DIR/qemu.log" "$OUT_DIR"/*.json
export QEMU_DISPLAY=none
export QEMU_HTTP_PORT="$PORT"
export CHEF_AGENT_PORT="$PORT"
export QEMU_SERIAL_LOG="$SERIAL_LOG"
export QEMU_ACCEL="${QEMU_ACCEL:-tcg}"
# Keep verification deterministic/offline: use the embedded local model, not host Ollama.
export QEMU_HOST_OLLAMA=0

log "booting QEMU (TCG unless KVM available) on HTTP port $PORT"
bash "$ROOT_DIR/scripts/run_qemu.sh" >"$OUT_DIR/qemu.log" 2>&1 &
QEMU_PID=$!

# Wait for guest initramfs + userspace + session markers on serial.
log "waiting up to ${BOOT_TIMEOUT}s for guest session readiness"
deadline=$(( $(date +%s) + BOOT_TIMEOUT ))
ready=0
while [ "$(date +%s)" -lt "$deadline" ]; do
  if ! kill -0 "$QEMU_PID" 2>/dev/null; then
    fail "QEMU exited before session became ready"
  fi
  if [ -f "$SERIAL_LOG" ] && grep -q "SESSION_READY" "$SERIAL_LOG" 2>/dev/null; then
    ready=1
    break
  fi
  sleep 1
done
[ "$ready" -eq 1 ] || fail "timed out waiting for SESSION_READY"
grep -q "Xorg ready on :0" "$SERIAL_LOG" || fail "Xorg readiness marker missing"
grep -q "CHEF_AGENT_HTTP_TOKEN=" "$SERIAL_LOG" || fail "agent HTTP token not announced on serial"
log "guest serial reported boot + Xorg + session ready"

log "checking chef-agentd health"
bash "$CTL" --serial "$SERIAL_LOG" wait --timeout 90 >/dev/null || fail "chef-agentd health check failed"
bash "$CTL" --serial "$SERIAL_LOG" health >"$OUT_DIR/health.json" || fail "health endpoint unhealthy"
python3 - "$OUT_DIR/health.json" <<'EOF' || fail "health/root/kernel assertion failed"
import json, sys
h = json.load(open(sys.argv[1]))
assert h.get("ok") is True, h
assert h.get("uid") == 0, f"agent not root: uid={h.get('uid')}"
assert str(h.get("kernel", "")).strip(), f"missing live kernel release: {h}"
assert h.get("autopilot") is False, "autopilot must default off"
assert int(h.get("max_steps", 0)) >= 20, h.get("max_steps")
b = h.get("backend") or {}
assert b.get("name") == "llama-server", f"embedded llama backend not active: {b}"
assert b.get("mode") == "local", f"backend is not local: {b}"
assert b.get("ready") is True, f"local model not ready: {b}"
assert b.get("supervisor_state") == "ready", f"model supervisor not ready: {b}"
assert "127.0.0.1:11435" in (b.get("endpoint") or ""), f"model not on loopback endpoint: {b}"
assert (b.get("model") or "").endswith(".gguf"), f"baked model name missing: {b}"
assert not b.get("last_error") and not b.get("supervisor_error"), f"model error present: {b}"
print(f"[verify] root uid=0 kernel={h.get('kernel')} arch={h.get('arch')} "
      f"model={b.get('model')} mode={b.get('mode')}")
EOF
PASS=$((PASS + 1))

log "checking compositor, dashboard window and input stack"
bash "$CTL" --serial "$SERIAL_LOG" ui-state >"$OUT_DIR/ui-state.json" || fail "read_ui_state failed"
python3 - "$OUT_DIR/ui-state.json" <<'PY' || fail "UI/compositor assertion failed"
import json, sys
s = json.load(open(sys.argv[1]))
wins = " | ".join(w.get("title", "") for w in s.get("windows") or [])
comms = {p.get("comm", "") for p in s.get("processes") or []}
assert s.get("ok"), s
assert "Chef OS" in wins, f"dashboard window missing: {wins!r}"
for want in ("Xorg", "openbox", "picom", "tint2"):
    assert want in comms, f"process {want} not running: {sorted(comms)}"
print(f"[verify] windows: {wins}")
PY
PASS=$((PASS + 1))

log "capturing live screenshot and asserting non-blank"
bash "$CTL" --serial "$SERIAL_LOG" capture >"$OUT_DIR/capture.json" || fail "capture_screen reported blank/failure"
bash "$CTL" --serial "$SERIAL_LOG" screenshot "$OUT_DIR/screenshot.png" >"$OUT_DIR/screenshot.json" || fail "screenshot download failed"
python3 - "$OUT_DIR/capture.json" "$OUT_DIR/screenshot.png" <<'PY' || fail "screenshot assertion failed"
import json, os, struct, sys
res = json.load(open(sys.argv[1])).get("result") or {}
png = open(sys.argv[2], "rb").read()
assert png[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
w, h = struct.unpack(">II", png[16:24])
assert w >= 800 and h >= 600, f"unexpected dimensions {w}x{h}"
assert res.get("non_blank") is True, f"guest reports blank: {res}"
assert res.get("width") == w and res.get("height") == h, "dimension mismatch"
assert len(png) > 10000, f"png too small: {len(png)}"
print(f"[verify] screenshot {w}x{h}, {len(png)} bytes, stddev={res.get('stddev')}")
PY
PASS=$((PASS + 1))

log "running quick desktop input smoke check"
bash "$ROOT_DIR/scripts/vm_smoke.sh" --attach || fail "desktop input smoke check failed"
PASS=$((PASS + 1))

log "injecting absolute mouse movement"
bash "$CTL" --serial "$SERIAL_LOG" mouse 317 241 --action move >"$OUT_DIR/mouse.json" || fail "input_mouse failed"
bash "$CTL" --serial "$SERIAL_LOG" ui-state >"$OUT_DIR/ui-state-mouse.json" || fail "read_ui_state after mouse failed"
python3 - "$OUT_DIR/ui-state-mouse.json" <<'PY' || fail "pointer did not move to injected coordinates"
import json, sys
s = json.load(open(sys.argv[1]))
m = s.get("mouse") or {}
assert abs(m.get("x", -1) - 317) <= 2 and abs(m.get("y", -1) - 241) <= 2, f"mouse at {m}"
print(f"[verify] pointer at ({m.get('x')}, {m.get('y')})")
PY
PASS=$((PASS + 1))

log "injecting keyboard input through agent tool into a terminal"
bash "$CTL" --serial "$SERIAL_LOG" goal "open terminal" --wait 30 >"$OUT_DIR/goal-open-terminal.json" || fail "open terminal goal failed"
sleep 2
# Make sure the xterm window has focus, then type a command via input_keyboard.
bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"xdotool search --class XTerm windowactivate --sync"}' >/dev/null \
  || fail "could not focus xterm"
bash "$CTL" --serial "$SERIAL_LOG" keyboard --text 'echo CHEFOS_KEY_INPUT_OK > /root/chef-workspace/input_check.txt' >/dev/null \
  || fail "input_keyboard type failed"
bash "$CTL" --serial "$SERIAL_LOG" keyboard --keys 'Return' >/dev/null || fail "input_keyboard Return failed"
sleep 2
if ! bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"grep -q CHEFOS_KEY_INPUT_OK /root/chef-workspace/input_check.txt"}' >/dev/null; then
  fail "typed command did not execute in focused terminal"
fi
PASS=$((PASS + 1))

log "verifying embedded local model (hi) and explicit test.txt goal"
bash "$CTL" --serial "$SERIAL_LOG" goal "hi" --wait 60 --timeout 300 >"$OUT_DIR/goal-hi.json" \
  || fail "local-model greeting goal failed"
python3 - "$OUT_DIR/goal-hi.json" <<'PY' || fail "local-model greeting assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed", t
assert t.get("steps_count", 0) == 0, t.get("steps_count")
assert not t.get("backend_error"), t
res = (t.get("result") or "").strip()
assert res and "Offline" not in res, t.get("result")
print(f"[verify] local model replied: {res[:100]}")
PY
bash "$CTL" --serial "$SERIAL_LOG" tool file_ops '{"action":"list","path":"/root/chef-workspace"}' >"$OUT_DIR/goal-list-pre.json" \
  || fail "workspace list tool failed"
bash "$CTL" --serial "$SERIAL_LOG" goal "create test.txt in /root/chef-workspace and verify it" --wait 30 >"$OUT_DIR/goal-test-txt.json" \
  || fail "explicit test.txt goal did not complete"
python3 - "$OUT_DIR/goal-test-txt.json" <<'PY' || fail "explicit test.txt goal assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed", t
assert not t.get("backend_error"), t
assert t.get("steps_count", 0) >= 2, t.get("steps_count")
res = t.get("result") or ""
assert "/root/chef-workspace/test.txt" in res, res
steps = t.get("steps") or []
assert any((s.get("args") or {}).get("path") == "/root/chef-workspace/test.txt"
           and (s.get("args") or {}).get("action") == "read"
           and (s.get("result") or {}).get("ok") for s in steps), steps
print(f"[verify] test.txt goal completed in {t.get('steps_count')} steps")
PY
bash "$CTL" --serial "$SERIAL_LOG" tool file_ops '{"action":"read","path":"/root/chef-workspace/test.txt"}' >"$OUT_DIR/test-txt-check.json" \
  || fail "agent-created test.txt missing"
python3 - "$OUT_DIR/test-txt-check.json" "$OUT_DIR/goal-list-pre.json" <<'PY' || fail "test.txt readback assertion failed"
import json, sys
r = json.load(open(sys.argv[1])).get("result") or {}
assert r.get("ok"), r
assert r.get("path") == "/root/chef-workspace/test.txt", r
assert (r.get("content") or "").strip(), r
before = json.load(open(sys.argv[2])).get("result") or {}
names = {e.get("name") for e in (before.get("entries") or [])}
assert "agent-created.txt" not in names, sorted(names)
print(f"[verify] /root/chef-workspace/test.txt exists ({len(r.get('content') or '')} bytes)")
PY
bash "$CTL" --serial "$SERIAL_LOG" goal "what can you do?" --wait 120 --timeout 300 >"$OUT_DIR/goal-capabilities.json" \
  || fail "capabilities goal failed"
python3 - "$OUT_DIR/goal-capabilities.json" <<'PY' || fail "capabilities assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed" and not t.get("backend_error"), t
assert t.get("steps_count", 0) == 0, t.get("steps_count")
assert len((t.get("result") or "").strip()) > 10, t.get("result")
print(f"[verify] local chat capabilities: {(t.get('result') or '')[:100]}")
PY
bash "$CTL" --serial "$SERIAL_LOG" goal "what is the spec of this machine?" --wait 30 --timeout 120 >"$OUT_DIR/goal-machine-specs.json" \
  || fail "machine specs goal failed"
python3 - "$OUT_DIR/goal-machine-specs.json" <<'PY' || fail "machine specs assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed" and not t.get("backend_error"), t
assert t.get("steps_count", 0) == 1, t.get("steps_count")
res = t.get("result") or ""
assert "Linux" in res and "Mem:" in res and "model name" in res, res[:300]
print("[verify] machine specs reported from live system")
PY
bash "$CTL" --serial "$SERIAL_LOG" goal "open test.txt" --wait 20 >"$OUT_DIR/goal-open-test-txt.json" \
  || fail "open test.txt goal failed"
python3 - "$OUT_DIR/goal-open-test-txt.json" <<'PY' || fail "open test.txt assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed" and not t.get("backend_error"), t
assert t.get("steps_count", 0) == 1, t.get("steps_count")
steps = t.get("steps") or []
assert len(steps) == 1 and steps[0].get("tool") == "file_ops", steps
args = steps[0].get("args") or {}
assert args.get("action") == "read" and args.get("path") == "/root/chef-workspace/test.txt", args
assert (steps[0].get("result") or {}).get("ok"), steps[0]
print("[verify] open test.txt read the exact file in 1 step")
PY
PASS=$((PASS + 1))

log "running test goals and asserting completion"
bash "$CTL" --serial "$SERIAL_LOG" goal "Report system status with CPU, memory and uptime." --wait 40 >"$OUT_DIR/goal-status.json" \
  || fail "status goal did not complete"
python3 - "$OUT_DIR/goal-status.json" <<'PY' || fail "goal result assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed", t.get("status")
assert "Linux" in (t.get("result") or ""), t.get("result")
assert t.get("steps_count", 0) >= 1
print(f"[verify] goal completed in {t.get('steps_count')} steps: {t.get('result','')[:120]}")
PY
bash "$CTL" --serial "$SERIAL_LOG" goal "Take a screenshot of the screen." --wait 40 >"$OUT_DIR/goal-screenshot.json" \
  || fail "screenshot goal did not complete"
python3 - "$OUT_DIR/goal-screenshot.json" <<'PY' || fail "screenshot goal result assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed", t.get("status")
assert "screenshot" in (t.get("result") or "").lower(), t.get("result")
PY
PASS=$((PASS + 1))

log "checking agent creates and verifies a requested file"
bash "$CTL" --serial "$SERIAL_LOG" goal "Create a file at /root/chef-workspace/agent-filecheck.txt containing exactly the text chef-file-ok, then read it back to verify." --wait 30 >"$OUT_DIR/goal-file.json" \
  || fail "file creation goal did not complete"
python3 - "$OUT_DIR/goal-file.json" <<'EOF' || fail "file creation goal assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed", t
assert t.get("steps_count", 0) >= 2, t.get("steps_count")
assert "agent-filecheck.txt" in (t.get("result") or ""), t.get("result")
print(f"[verify] file goal completed in {t.get('steps_count')} steps: {t.get('result','')[:120]}")
EOF
bash "$CTL" --serial "$SERIAL_LOG" tool file_ops '{"action":"read","path":"/root/chef-workspace/agent-filecheck.txt"}' >"$OUT_DIR/file-check.json" \
  || fail "agent-created file missing"
python3 - "$OUT_DIR/file-check.json" <<'EOF' || fail "agent-created file content assertion failed"
import json, sys
r = json.load(open(sys.argv[1])).get("result") or {}
assert r.get("ok"), r
assert (r.get("content") or "").strip() == "chef-file-ok", r
print("[verify] agent-created file present with verified content")
EOF
PASS=$((PASS + 1))

log "building/continuing the OS and autopilot toggle probes"
bash "$CTL" --serial "$SERIAL_LOG" goal "Continue building Chef OS: inspect kernel, memory and disk, write the next OS build plan in /root/chef-workspace/os-build/PLAN.md, verify it, and take a screenshot." --wait 60 >"$OUT_DIR/goal-build.json" \
  || fail "build/continue goal did not complete"
python3 - "$OUT_DIR/goal-build.json" <<'EOF' || fail "build goal assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed", t
assert t.get("steps_count", 0) >= 4, t.get("steps_count")
assert "PLAN.md" in (t.get("result") or ""), t.get("result")
print(f"[verify] build goal completed in {t.get('steps_count')} steps")
EOF
bash "$CTL" --serial "$SERIAL_LOG" tool file_ops '{"action":"read","path":"/root/chef-workspace/os-build/PLAN.md"}' >"$OUT_DIR/build-plan.json" \
  || fail "agent-created OS build plan missing"
python3 - "$OUT_DIR/build-plan.json" <<'EOF' || fail "build plan content assertion failed"
import json, sys
r = (json.load(open(sys.argv[1])).get("result") or {})
assert r.get("ok"), r
text = r.get("content") or ""
assert "Chef OS Build Plan" in text and "Next iteration" in text, text[:200]
print(f"[verify] workspace OS build plan present ({len(text)} bytes)")
EOF
bash "$CTL" --serial "$SERIAL_LOG" continue "Add another verified iteration to the OS build plan." --wait 60 >"$OUT_DIR/goal-continue.json" \
  || fail "continue endpoint goal did not complete"
python3 - "$OUT_DIR/goal-continue.json" <<'EOF' || fail "continue goal assertion failed"
import json, sys
t = json.load(open(sys.argv[1]))
assert t.get("status") == "completed", t
assert t.get("steps_count", 0) >= 4, t.get("steps_count")
assert "Previous goal" in (t.get("goal") or ""), t.get("goal")
print(f"[verify] continuation completed in {t.get('steps_count')} steps")
EOF
bash "$CTL" --serial "$SERIAL_LOG" autopilot >"$OUT_DIR/autopilot-on.json" || fail "autopilot on failed"
grep -q '"autopilot": true' "$OUT_DIR/autopilot-on.json" || fail "autopilot on not reported"
bash "$CTL" --serial "$SERIAL_LOG" state >"$OUT_DIR/state-autopilot.json" || fail "state failed while autopilot on"
python3 - "$OUT_DIR/state-autopilot.json" <<'EOF' || fail "autopilot state not active"
import json, sys
assert json.load(open(sys.argv[1])).get("autopilot") is True
EOF
bash "$CTL" --serial "$SERIAL_LOG" autopilot --off >"$OUT_DIR/autopilot-off.json" || fail "autopilot off failed"
grep -q '"autopilot": false' "$OUT_DIR/autopilot-off.json" || fail "autopilot off not reported"
PASS=$((PASS + 1))

log "checking policy gates (safe / confirm / blocked)"
bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"df -h /"}' >"$OUT_DIR/policy-safe.json" || fail "safe command rejected"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"rm -rf /tmp/chef-verify-nonexistent"}' >"$OUT_DIR/policy-confirm.json" 2>&1; then
  fail "confirm action ran without approval"
fi
grep -q "approval" "$OUT_DIR/policy-confirm.json" || fail "confirm action not gated by approval"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"rm -rf /"}' >"$OUT_DIR/policy-blocked.json" 2>&1; then
  fail "blocked action was allowed"
fi
grep -q "blocked" "$OUT_DIR/policy-blocked.json" || fail "blocked action lacked policy error"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"find /tmp -delete"}' >"$OUT_DIR/policy-unlisted.json" 2>&1; then
  fail "unlisted mutating shell command ran without approval"
fi
grep -q "approval" "$OUT_DIR/policy-unlisted.json" || fail "unlisted shell command not gated"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"cat /etc/./shadow"}' >"$OUT_DIR/policy-cred.json" 2>&1; then
  fail "credential file read was allowed"
fi
grep -q "blocked" "$OUT_DIR/policy-cred.json" || fail "credential read lacked policy error"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"cat < /etc/./shadow"}' >"$OUT_DIR/policy-redirect-cred.json" 2>&1; then
  fail "credential read through input redirection was allowed"
fi
grep -q "blocked" "$OUT_DIR/policy-redirect-cred.json" || fail "redirected credential read lacked policy error"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"cat < /etc/shad?w"}' >"$OUT_DIR/policy-redirect-glob.json" 2>&1; then
  fail "glob-expanded input redirection ran without approval"
fi
grep -q "approval" "$OUT_DIR/policy-redirect-glob.json" || fail "glob-expanded input redirection not gated"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"PATH=/tmp cat /etc/passwd"}' >"$OUT_DIR/policy-env.json" 2>&1; then
  fail "environment assignment ran without approval"
fi
grep -q "approval" "$OUT_DIR/policy-env.json" || fail "environment assignment not gated"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"cat shadow","cwd":"/etc"}' >"$OUT_DIR/policy-cwd.json" 2>&1; then
  fail "shell working directory outside workspace ran without approval"
fi
grep -q "approval" "$OUT_DIR/policy-cwd.json" || fail "out-of-scope shell cwd not gated"
if bash "$CTL" --serial "$SERIAL_LOG" tool run_shell '{"cmd":"cat /etc/shad?w"}' >"$OUT_DIR/policy-glob.json" 2>&1; then
  fail "glob-expanded credential read ran without approval"
fi
grep -q "approval" "$OUT_DIR/policy-glob.json" || fail "glob-expanded shell command not gated"
if bash "$CTL" --serial "$SERIAL_LOG" tool file_ops '{"action":"read","path":"/run/chef/agent.token"}' >"$OUT_DIR/policy-token-read.json" 2>&1; then
  fail "agent token file was readable through file_ops"
fi
grep -q "blocked" "$OUT_DIR/policy-token-read.json" || fail "token path lacked policy block"
bash "$CTL" --serial "$SERIAL_LOG" tool file_ops '{"action":"search","path":"/etc","pattern":"root:"}' >"$OUT_DIR/policy-search.json" \
  || fail "non-credential search failed"
if grep -q '/etc/shadow' "$OUT_DIR/policy-search.json"; then
  fail "credential file leaked through recursive search"
fi
PASS=$((PASS + 1))

log "checking dev_server hosting of workspace files"
bash "$CTL" --serial "$SERIAL_LOG" tool file_ops '{"action":"write","path":"/root/chef-workspace/dev-index.html","content":"chef-dev-ok"}' >"$OUT_DIR/dev-write.json" || fail "dev_server fixture write failed"
bash "$CTL" --serial "$SERIAL_LOG" tool dev_server '{"action":"start","name":"verify","dir":"/root/chef-workspace"}' >"$OUT_DIR/dev-start.json" || fail "dev_server start failed"
python3 - "$OUT_DIR/dev-start.json" <<'PY' || fail "dev_server start assertion failed"
import json, sys
d = json.load(open(sys.argv[1]))
r = d.get("result") or {}
assert d.get("ok") and r.get("ok"), d
assert r.get("url") == f"http://localhost:{r['port']}", d
assert r.get("host_url") == r["url"], f"host_url missing for forwarded dev port: {d}"
assert r.get("running") is True and r.get("listening") is True, d
print(f"[verify] dev server started on port {r['port']} url={r['url']} host_url={r['host_url']}")
PY
DEV_PORT="$(python3 -c 'import json,sys; print(int((json.load(open(sys.argv[1])).get("result") or {})["port"]))' "$OUT_DIR/dev-start.json")"
bash "$CTL" --serial "$SERIAL_LOG" tool run_shell "$(python3 -c 'import json,sys; print(json.dumps({"cmd": f"wget -qO- http://127.0.0.1:{sys.argv[1]}/dev-index.html"}))' "$DEV_PORT")" >"$OUT_DIR/dev-fetch.json" || fail "fetch from dev server failed"
grep -q "chef-dev-ok" "$OUT_DIR/dev-fetch.json" || fail "dev server did not serve the workspace file"
bash "$CTL" --serial "$SERIAL_LOG" tool dev_server '{"action":"stop","name":"verify"}' >"$OUT_DIR/dev-stop.json" || fail "dev_server stop failed"
bash "$CTL" --serial "$SERIAL_LOG" tool dev_server '{"action":"list"}' >"$OUT_DIR/dev-list.json" || fail "dev_server list failed"
python3 - "$OUT_DIR/dev-list.json" <<'PY' || fail "dev_server list still shows the stopped server"
import json, sys
d = json.load(open(sys.argv[1]))
r = d.get("result") or {}
assert d.get("ok") and r.get("ok"), d
assert not any(s.get("name") == "verify" and s.get("running") for s in r.get("servers") or []), d
PY
PASS=$((PASS + 1))

log "checking SQLite replay history"
bash "$CTL" --serial "$SERIAL_LOG" history --limit 20 >"$OUT_DIR/history.json" || fail "history endpoint failed"
python3 - "$OUT_DIR/history.json" <<'PY' || fail "history assertion failed"
import json, sys
h = json.load(open(sys.argv[1]))
tasks = h.get("tasks") or []
assert h.get("ok") and tasks, h
completed = [t for t in tasks if t.get("status") == "completed" and t.get("steps")]
assert completed, "no completed task with steps in history"
assert any(a.get("kind") == "screenshot" for t in completed for a in (t.get("artifacts") or [])), \
    "screenshot artifact not recorded"
print(f"[verify] history contains {len(tasks)} tasks, {len(completed)} completed with steps")
PY
PASS=$((PASS + 1))

log "final state snapshot"
bash "$CTL" --serial "$SERIAL_LOG" state >"$OUT_DIR/state.json" || fail "state snapshot failed"
log "ALL CHECKS PASSED (${PASS} groups); artifacts in $OUT_DIR"
echo "VERIFY PASS"
