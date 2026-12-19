#!/usr/bin/env bash
# Host-side control for a running Chef OS guest (serial log + chef-agentd HTTP API).
# Works with make verify or a guest started by scripts/run_qemu.sh.
# Env: CHEF_AGENT_URL, CHEF_AGENT_PORT (18787), CHEF_AGENT_TOKEN, QEMU_SERIAL_LOG.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export CHEF_REPO_ROOT="$ROOT_DIR"
exec python3 - "$@" <<'PY'
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

os.umask(0o077)

ROOT = os.environ.get("CHEF_REPO_ROOT", ".")
DEFAULT_SERIAL = os.environ.get("QEMU_SERIAL_LOG") or os.path.join(ROOT, "build", "qemu-serial.log")
DEFAULT_URL = os.environ.get("CHEF_AGENT_URL") or (
    "http://127.0.0.1:" + os.environ.get("CHEF_AGENT_PORT", "18787"))


def die(msg, code=1):
    print(json.dumps({"ok": False, "error": msg}))
    sys.exit(code)


def resolve_token(args):
    if args.token:
        return args.token.strip()
    env_tok = os.environ.get("CHEF_AGENT_TOKEN", "").strip()
    if env_tok:
        return env_tok
    for cand in (os.environ.get("CHEF_AGENT_TOKEN_FILE"), "/run/chef/agent.token"):
        if cand and os.path.isfile(cand):
            try:
                tok = open(cand, "r", encoding="utf-8").read().strip()
                if tok:
                    return tok
            except OSError:
                pass
    serial = args.serial or DEFAULT_SERIAL
    if os.path.isfile(serial):
        try:
            with open(serial, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 512 * 1024))
                tail = fh.read().decode("utf-8", "replace")
            matches = re.findall(r"CHEF_AGENT_HTTP_TOKEN=([0-9a-fA-F]{16,})", tail)
            if matches:
                return matches[-1]
        except OSError:
            pass
    return ""


def api(args, method, path, body=None, timeout=15, raw=False):
    url = args.url.rstrip("/") + path
    headers = {}
    token = resolve_token(args)
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        status = exc.code
    except Exception as exc:  # noqa: BLE001
        die(f"request to {url} failed: {exc}")
    if raw:
        return status, payload
    try:
        obj = json.loads(payload.decode("utf-8"))
    except Exception:  # noqa: BLE001
        obj = {"ok": False, "error": payload[:500].decode("utf-8", "replace")}
    return status, obj


def emit(obj):
    print(json.dumps(obj, indent=2, sort_keys=False))


def cmd_serial_tail(args):
    path = args.serial or DEFAULT_SERIAL
    if not os.path.isfile(path):
        die(f"serial log not found: {path}")
    if not args.follow:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        sys.stdout.write("".join(lines[-args.lines:]))
        return
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        if args.lines:
            lines = fh.readlines()
            sys.stdout.write("".join(lines[-args.lines:]))
            sys.stdout.flush()
        try:
            while True:
                chunk = fh.read()
                if chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                time.sleep(0.2)
        except KeyboardInterrupt:
            return


def cmd_token(args):
    print(resolve_token(args))


def cmd_health(args):
    status, obj = api(args, "GET", "/health")
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_wait(args):
    deadline = time.time() + args.timeout
    last = None
    while time.time() < deadline:
        try:
            status, obj = api(args, "GET", "/health", timeout=3)
            if status == 200 and obj.get("ok"):
                emit({"ok": True, "waited_seconds": round(args.timeout - (deadline - time.time()), 1),
                      "health": obj})
                return
            last = obj
        except SystemExit:
            last = "unreachable"
        time.sleep(0.5)
    die(f"agent not ready after {args.timeout}s (last={last})")


def cmd_state(args):
    status, obj = api(args, "GET", "/state")
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_events(args):
    status, obj = api(args, "GET", f"/events?since={args.since}")
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_history(args):
    status, obj = api(args, "GET", f"/history?limit={args.limit}")
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_screenshot(args):
    out = args.path or os.path.join(ROOT, "build", "screenshot.png")
    status, payload = api(args, "GET", "/screenshot", timeout=30, raw=True)
    if status != 200 or not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        die(f"screenshot failed (HTTP {status}): {payload[:300].decode('utf-8', 'replace')}")
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    with open(out, "wb") as fh:
        fh.write(payload)
    emit({"ok": True, "path": os.path.abspath(out), "bytes": len(payload)})


def cmd_capture(args):
    status, obj = api(args, "POST", "/capture_screen", {}, timeout=30)
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") and (obj.get("result") or {}).get("non_blank") else 1)


def cmd_goal(args):
    goal = " ".join(args.goal).strip()
    if not goal:
        die("goal text is required")
    status, obj = api(args, "POST", "/goal", {"goal": goal}, timeout=args.timeout)
    if status != 200:
        emit(obj)
        sys.exit(1)
    task = obj.get("task") or {}
    task_id = task.get("id")
    deadline = time.time() + args.wait
    while task.get("status") == "running" and task_id and time.time() < deadline:
        time.sleep(0.4)
        st, resp = api(args, "GET", f"/task/{task_id}")
        if st == 200 and resp.get("task"):
            task = resp["task"]
    emit(task)
    sys.exit(0 if task.get("status") == "completed" else 2)


def _poll_task(args, obj):
    task = obj.get("task") or {}
    task_id = task.get("id")
    deadline = time.time() + args.wait
    while task.get("status") == "running" and task_id and time.time() < deadline:
        time.sleep(0.4)
        st, resp = api(args, "GET", f"/task/{task_id}")
        if st == 200 and resp.get("task"):
            task = resp["task"]
    return task


def cmd_continue(args):
    extra = " ".join(args.goal).strip()
    body = {"goal": extra} if extra else {}
    status, obj = api(args, "POST", "/continue", body, timeout=args.timeout)
    if status != 200:
        emit(obj)
        sys.exit(1)
    task = _poll_task(args, obj)
    emit(task)
    sys.exit(0 if task.get("status") == "completed" else 2)


def cmd_autopilot(args):
    status, obj = api(args, "POST", "/autopilot", {"enabled": not args.off})
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_task(args):
    status, obj = api(args, "GET", f"/task/{args.id}")
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_approve(args):
    status, obj = api(args, "POST", "/approve", {"approval_id": args.id, "approve": not args.reject},
                      timeout=args.timeout)
    emit(obj)
    sys.exit(0 if status == 200 else 1)


def cmd_tool(args):
    try:
        targs = json.loads(args.args or "{}")
    except json.JSONDecodeError as exc:
        die(f"invalid JSON args: {exc}")
    status, obj = api(args, "POST", "/tool", {"tool": args.name, "args": targs}, timeout=args.timeout)
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_mouse(args):
    body = {"x": args.x, "y": args.y, "action": args.action, "button": args.button}
    status, obj = api(args, "POST", "/tool", {"tool": "input_mouse", "args": body})
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_keyboard(args):
    body = {"text": args.text} if args.text is not None else {"keys": args.keys}
    status, obj = api(args, "POST", "/tool", {"tool": "input_keyboard", "args": body})
    emit(obj)
    sys.exit(0 if status == 200 and obj.get("ok") else 1)


def cmd_ui_state(args):
    status, obj = api(args, "POST", "/tool", {"tool": "read_ui_state", "args": {}}, timeout=20)
    if status == 200 and obj.get("ok"):
        emit(obj.get("result"))
        return
    emit(obj)
    sys.exit(1)


def main():
    ap = argparse.ArgumentParser(prog="agent-ctl.sh", description="Control a running Chef OS guest")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--token", default="")
    ap.add_argument("--serial", default="")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serial-tail")
    p.add_argument("-n", "--lines", type=int, default=80)
    p.add_argument("-f", "--follow", action="store_true")
    p.set_defaults(func=cmd_serial_tail)

    sub.add_parser("token").set_defaults(func=cmd_token)
    sub.add_parser("health").set_defaults(func=cmd_health)

    p = sub.add_parser("wait")
    p.add_argument("--timeout", type=float, default=60)
    p.set_defaults(func=cmd_wait)

    sub.add_parser("state").set_defaults(func=cmd_state)

    p = sub.add_parser("events")
    p.add_argument("--since", type=int, default=0)
    p.set_defaults(func=cmd_events)

    p = sub.add_parser("history")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("screenshot")
    p.add_argument("path", nargs="?", default="")
    p.set_defaults(func=cmd_screenshot)

    sub.add_parser("capture").set_defaults(func=cmd_capture)

    p = sub.add_parser("goal")
    p.add_argument("goal", nargs="+")
    p.add_argument("--wait", type=float, default=45)
    p.add_argument("--timeout", type=float, default=60)
    p.set_defaults(func=cmd_goal)

    p = sub.add_parser("continue")
    p.add_argument("goal", nargs="*")
    p.add_argument("--wait", type=float, default=45)
    p.add_argument("--timeout", type=float, default=60)
    p.set_defaults(func=cmd_continue)

    p = sub.add_parser("autopilot")
    p.add_argument("--off", action="store_true")
    p.set_defaults(func=cmd_autopilot)

    p = sub.add_parser("task")
    p.add_argument("id")
    p.set_defaults(func=cmd_task)

    p = sub.add_parser("approve")
    p.add_argument("id")
    p.add_argument("--reject", action="store_true")
    p.add_argument("--timeout", type=float, default=60)
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("tool")
    p.add_argument("name")
    p.add_argument("args", nargs="?", default="{}")
    p.add_argument("--timeout", type=float, default=30)
    p.set_defaults(func=cmd_tool)

    p = sub.add_parser("mouse")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--action", default="move", choices=["move", "click", "doubleclick", "mousedown", "mouseup"])
    p.add_argument("--button", type=int, default=1)
    p.set_defaults(func=cmd_mouse)

    p = sub.add_parser("keyboard")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--text")
    g.add_argument("--keys")
    p.set_defaults(func=cmd_keyboard)

    sub.add_parser("ui-state").set_defaults(func=cmd_ui_state)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
PY
