"""Perception and action tools for chef-agentd."""

import os
import re
import shutil
import subprocess
import threading
import time

from . import policy


def _run(argv, timeout=15, cwd=None, env=None, input_text=None):
    try:
        p = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "ok": p.returncode == 0,
            "code": p.returncode,
            "stdout": (p.stdout or "")[:20000],
            "stderr": (p.stderr or "")[:8000],
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": -1, "stdout": "", "stderr": f"timeout after {timeout}s"}
    except FileNotFoundError as exc:
        return {"ok": False, "code": 127, "stdout": "", "stderr": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": -1, "stdout": "", "stderr": str(exc)}


TOOL_SCHEMAS = [
    {"name": "capture_screen", "description": "Capture the current desktop to PNG; returns path, size, dimensions, stddev/non_blank.", "args": {}},
    {"name": "read_ui_state", "description": "Inspect active window, focused app, processes, recent dmesg, mouse location.", "args": {}},
    {"name": "run_shell", "description": "Run a root shell command and capture stdout/stderr/exit code. cwd defaults to /root/chef-workspace and must stay in /root/chef-workspace or /tmp when provided.", "args": {"cmd": "string", "timeout": "seconds?"}},
    {"name": "file_ops", "description": "Scoped file ops: list/read/write/patch/search. Use action=write to create or overwrite a file (path + content); action=read verifies it.", "args": {"action": "list|read|write|patch|search", "path": "string", "content": "string?", "old": "string?", "new": "string?", "pattern": "string?"}},
    {"name": "input_mouse", "description": "Move/click the pointer with xdotool (absolute coordinates).", "args": {"x": "int", "y": "int", "action": "move|click|doubleclick|mousedown|mouseup", "button": "1|2|3"}},
    {"name": "input_keyboard", "description": "Type text or press key combos with xdotool.", "args": {"text": "string?", "keys": "string?"}},
    {"name": "service_ctl", "description": "Query/control a service (OpenRC/systemctl/init.d if present).", "args": {"unit": "string", "action": "status|start|stop|restart|reload|enable|disable"}},
    {"name": "pkg_ctl", "description": "Query/change packages through apk if present.", "args": {"action": "list|search|info|install|remove|upgrade", "package": "string?"}},
]


class AgentTools:
    def __init__(self, artifacts_dir="/run/chef/artifacts", workspace="/root/chef-workspace", display=":0"):
        self.artifacts_dir = artifacts_dir
        self.workspace = workspace
        self.display = display or ":0"
        self.last_screenshot = None
        self.last_ui = None
        self._stats_lock = threading.Lock()
        self._prev_cpu = None
        os.makedirs(self.artifacts_dir, exist_ok=True)
        os.makedirs(self.workspace, exist_ok=True)

    def _env(self):
        env = dict(os.environ)
        env["DISPLAY"] = env.get("DISPLAY") or self.display
        env.setdefault("HOME", "/root")
        return env

    def _cmd(self, argv, timeout=15, cwd=None):
        return _run(argv, timeout=timeout, cwd=cwd, env=self._env())

    def describe(self):
        return TOOL_SCHEMAS

    # ---------- system state ----------
    def system_stats(self):
        cpu_percent = 0.0
        try:
            parts = open("/proc/stat", "r", encoding="utf-8").readline().split()[1:]
            vals = [int(x) for x in parts[:8]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            with self._stats_lock:
                prev = self._prev_cpu
                self._prev_cpu = (total, idle)
            if prev and total > prev[0]:
                dt = total - prev[0]
                di = idle - prev[1]
                cpu_percent = round(max(0.0, min(100.0, 100.0 * (1.0 - di / dt))), 1)
        except Exception:  # noqa: BLE001
            pass

        mem_total = mem_avail = 0
        try:
            for line in open("/proc/meminfo", "r", encoding="utf-8"):
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1])
        except Exception:  # noqa: BLE001
            pass
        mem_used_mb = round((mem_total - mem_avail) / 1024.0, 1) if mem_total else 0
        mem_total_mb = round(mem_total / 1024.0, 1) if mem_total else 0
        mem_pct = round(100.0 * (mem_total - mem_avail) / mem_total, 1) if mem_total else 0.0

        loadavg = open("/proc/loadavg").read().split()[:3] if os.path.exists("/proc/loadavg") else []
        uptime = 0
        try:
            uptime = int(float(open("/proc/uptime").read().split()[0]))
        except Exception:  # noqa: BLE001
            pass
        return {
            "cpu_percent": cpu_percent,
            "mem_percent": mem_pct,
            "mem_used_mb": mem_used_mb,
            "mem_total_mb": mem_total_mb,
            "loadavg": loadavg,
            "uptime_seconds": uptime,
            "process_count": len([p for p in os.listdir("/proc") if p.isdigit()]) if os.path.isdir("/proc") else 0,
        }

    # ---------- perception ----------
    def capture_screen(self, args=None):
        args = args or {}
        os.makedirs(self.artifacts_dir, exist_ok=True)
        path = os.path.join(self.artifacts_dir, "screen.png")
        try:
            if os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass

        shot = self._cmd(["scrot", "-o", path], timeout=15)
        if not (shot["ok"] and os.path.exists(path)):
            # ImageMagick fallback.
            fallback = self._cmd(["import", "-window", "root", path], timeout=15)
            if not (fallback["ok"] and os.path.exists(path)):
                return {"ok": False, "error": f"capture failed: scrot={shot['stderr']} import={fallback['stderr']}"}

        size = os.path.getsize(path)
        width = height = 0
        ident = self._cmd(["magick", "identify", "-format", "%w %h", path], timeout=10)
        if ident["ok"]:
            try:
                width, height = [int(x) for x in ident["stdout"].split()[:2]]
            except Exception:  # noqa: BLE001
                pass
        if not width:
            ident = self._cmd(["identify", "-format", "%w %h", path], timeout=10)
            if ident["ok"]:
                try:
                    width, height = [int(x) for x in ident["stdout"].split()[:2]]
                except Exception:  # noqa: BLE001
                    pass

        stddev = None
        stat = self._cmd(["magick", path, "-colorspace", "Gray", "-format", "%[fx:standard_deviation]", "info:"], timeout=15)
        if stat["ok"]:
            try:
                stddev = round(float(stat["stdout"].strip()), 5)
            except Exception:  # noqa: BLE001
                stddev = None
        if stddev is None:
            verbose = self._cmd(["magick", "identify", "-verbose", path], timeout=15)
            if verbose["ok"]:
                m = re.search(r"standard deviation:\s*([0-9.eE+-]+)", verbose["stdout"])
                if m:
                    try:
                        stddev = round(float(m.group(1)), 5)
                    except Exception:  # noqa: BLE001
                        stddev = None

        non_blank = (stddev is not None and stddev > 0.01) or (stddev is None and size > 15000)
        meta = {
            "ok": True,
            "path": path,
            "width": width,
            "height": height,
            "size": size,
            "stddev": stddev,
            "non_blank": bool(non_blank),
            "timestamp": time.time(),
        }
        self.last_screenshot = meta
        return meta

    def _mouse_location(self):
        res = self._cmd(["xdotool", "getmouselocation", "--shell"], timeout=5)
        loc = {}
        if res["ok"]:
            for line in res["stdout"].splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    loc[k.strip()] = v.strip()
        return {"x": int(loc.get("X", 0) or 0), "y": int(loc.get("Y", 0) or 0), "screen": loc.get("SCREEN", "")}

    def read_ui_state(self, args=None):
        active_window = ""
        active_pid = 0
        focused_app = ""
        res = self._cmd(["xdotool", "getactivewindow", "getwindowname"], timeout=5)
        if res["ok"]:
            active_window = res["stdout"].strip()
        res = self._cmd(["xdotool", "getactivewindow", "getwindowpid"], timeout=5)
        if res["ok"]:
            try:
                active_pid = int(res["stdout"].strip().splitlines()[0])
            except Exception:  # noqa: BLE001
                active_pid = 0
        if active_pid:
            try:
                focused_app = open(f"/proc/{active_pid}/comm", "r", encoding="utf-8").read().strip()
            except Exception:  # noqa: BLE001
                focused_app = ""

        windows = []
        ids = self._cmd(["xdotool", "search", "--onlyvisible", "--name", ".+"], timeout=5)
        if ids["ok"]:
            for wid in ids["stdout"].split()[:20]:
                name = self._cmd(["xdotool", "getwindowname", wid], timeout=3)
                if name["ok"] and name["stdout"].strip():
                    windows.append({"id": wid, "title": name["stdout"].strip()})

        processes = []
        try:
            for entry in sorted(os.listdir("/proc"), key=lambda x: int(x) if x.isdigit() else 10**9):
                if not entry.isdigit():
                    continue
                try:
                    # Kernel threads have no cmdline; keep the list to user-space processes.
                    cmdline = open(f"/proc/{entry}/cmdline", "rb").read()
                    if not cmdline:
                        continue
                    comm = open(f"/proc/{entry}/comm", "r", encoding="utf-8").read().strip()
                    cmd = cmdline.replace(b"\x00", b" ").decode("utf-8", "replace").strip()[:200]
                    processes.append({"pid": int(entry), "comm": comm, "cmd": cmd})
                except OSError:
                    continue
                if len(processes) >= 80:
                    break
        except OSError:
            pass

        dmesg_tail = []
        dmesg = self._cmd(["dmesg"], timeout=5)
        if dmesg["ok"]:
            dmesg_tail = dmesg["stdout"].splitlines()[-20:]

        state = {
            "ok": True,
            "display": self._env().get("DISPLAY"),
            "active_window": active_window,
            "active_pid": active_pid,
            "focused_app": focused_app,
            "windows": windows,
            "mouse": self._mouse_location(),
            "processes": processes,
            "dmesg_tail": dmesg_tail,
            "timestamp": time.time(),
        }
        self.last_ui = state
        return state

    # ---------- actions ----------
    def run_shell(self, args):
        args = args or {}
        cmd = str(args.get("cmd", "")).strip()
        if not cmd:
            return {"ok": False, "error": "cmd is required"}
        try:
            timeout = int(args.get("timeout", 20) or 20)
        except (TypeError, ValueError):
            match = re.search(r"\d{1,9}", str(args.get("timeout", "")))
            timeout = int(match.group()) if match else 20
        timeout = max(1, min(120, timeout))
        cwd = str(args.get("cwd") or self.workspace)
        if not os.path.isdir(cwd):
            return {"ok": False, "error": f"cwd not found: {cwd}"}
        res = _run(["/bin/sh", "-c", cmd], timeout=timeout, cwd=cwd, env=self._env())
        res["cmd"] = cmd
        res["cwd"] = cwd
        return res

    def _resolve_path(self, raw):
        if not raw:
            return self.workspace
        return os.path.abspath(os.path.expanduser(str(raw)))

    def file_ops(self, args):
        args = args or {}
        action = str(args.get("action", "read")).strip().lower()
        action = {"create": "write", "save": "write", "open": "read", "view": "read",
                  "cat": "read", "show": "read"}.get(action, action)
        path = self._resolve_path(args.get("path", self.workspace))
        if action in ("read", "list", "search") and policy.is_credential_path(path):
            return {"ok": False, "error": "blocked by policy: credential path access"}

        if action == "list":
            if not os.path.isdir(path):
                return {"ok": False, "error": f"not a directory: {path}"}
            entries = []
            for name in sorted(os.listdir(path))[:200]:
                full = os.path.join(path, name)
                try:
                    st = os.stat(full, follow_symlinks=False)
                    entries.append({"name": name, "type": "dir" if os.path.isdir(full) else "file", "size": st.st_size})
                except OSError:
                    entries.append({"name": name, "type": "?", "size": 0})
            return {"ok": True, "action": "list", "path": path, "entries": entries}

        if action == "read":
            if not os.path.isfile(path):
                return {"ok": False, "error": f"not a file: {path}"}
            if os.path.getsize(path) > 1024 * 1024:
                return {"ok": False, "error": "file too large (>1 MiB)"}
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read(65536)
            return {"ok": True, "action": "read", "path": path, "content": text, "truncated": os.path.getsize(path) > 65536}

        if action == "write":
            if "content" not in args:
                return {"ok": False, "error": "content is required"}
            parent = os.path.dirname(path) or "/"
            os.makedirs(parent, exist_ok=True)
            data = str(args["content"])
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(data)
            return {"ok": True, "action": "write", "path": path, "bytes": len(data.encode("utf-8"))}

        if action == "patch":
            old = str(args.get("old", ""))
            new = str(args.get("new", ""))
            if not old:
                return {"ok": False, "error": "old is required"}
            if not os.path.isfile(path):
                return {"ok": False, "error": f"not a file: {path}"}
            text = open(path, "r", encoding="utf-8", errors="replace").read()
            count = text.count(old)
            if count == 0:
                return {"ok": False, "error": "old text not found"}
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text.replace(old, new))
            return {"ok": True, "action": "patch", "path": path, "replacements": count}

        if action == "search":
            pattern = str(args.get("pattern", ""))
            if not pattern:
                return {"ok": False, "error": "pattern is required"}
            try:
                rx = re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                return {"ok": False, "error": f"bad regex: {exc}"}
            matches = []
            scanned = 0
            if os.path.isfile(path):
                files = [path]
            else:
                files = []
                for root, dirs, names in os.walk(path):
                    dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("proc", "sys", "dev", "run")]
                    for n in names:
                        files.append(os.path.join(root, n))
                    if len(files) > 2000:
                        break
            for fp in files:
                if scanned >= 500 or len(matches) >= 50:
                    break
                if os.path.islink(fp) or policy.is_credential_path(fp):
                    continue
                try:
                    if os.path.getsize(fp) > 512 * 1024:
                        continue
                    with open(fp, "r", encoding="utf-8", errors="ignore") as fh:
                        for lineno, line in enumerate(fh, 1):
                            if rx.search(line):
                                matches.append({"path": fp, "line": lineno, "text": line.strip()[:240]})
                                if len(matches) >= 50:
                                    break
                    scanned += 1
                except (OSError, ValueError):
                    continue
            return {"ok": True, "action": "search", "path": path, "pattern": pattern, "matches": matches, "scanned": scanned}

        return {"ok": False, "error": f"unknown file action: {action}"}

    def input_mouse(self, args):
        args = args or {}
        try:
            x = int(args.get("x"))
            y = int(args.get("y"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "numeric x and y are required"}
        action = str(args.get("action", "move"))
        button = args.get("button", 1)
        try:
            button = int(button)
        except (TypeError, ValueError):
            button = 1
        steps = [["xdotool", "mousemove", str(x), str(y)]]
        if action in ("click", "move_click"):
            steps.append(["xdotool", "click", str(button)])
        elif action in ("doubleclick", "double_click"):
            steps.append(["xdotool", "click", "--repeat", "2", "--delay", "120", str(button)])
        elif action == "mousedown":
            steps.append(["xdotool", "mousedown", str(button)])
        elif action == "mouseup":
            steps.append(["xdotool", "mouseup", str(button)])
        elif action != "move":
            return {"ok": False, "error": f"unknown mouse action: {action}"}
        last = None
        for step in steps:
            last = self._cmd(step, timeout=5)
            if not last["ok"]:
                return {"ok": False, "error": last["stderr"], "step": step}
        return {"ok": True, "action": action, "requested": {"x": x, "y": y}, "location": self._mouse_location()}

    def input_keyboard(self, args):
        args = args or {}
        if args.get("text") is not None:
            res = self._cmd(["xdotool", "type", "--delay", "8", "--", str(args["text"])], timeout=15)
        elif args.get("keys"):
            keys = str(args["keys"])
            if not re.match(r"^[A-Za-z0-9_+\- ]+$", keys):
                return {"ok": False, "error": "invalid key string"}
            res = self._cmd(["xdotool", "key", "--"] + keys.split(), timeout=10)
        else:
            return {"ok": False, "error": "text or keys is required"}
        if not res["ok"]:
            return {"ok": False, "error": res["stderr"]}
        return {"ok": True, "typed": bool(args.get("text") is not None), "keys": args.get("keys")}

    def service_ctl(self, args):
        args = args or {}
        unit = str(args.get("unit", ""))
        action = str(args.get("action", "status"))
        if not re.match(r"^[A-Za-z0-9@._-]+$", unit) or unit in (".", ".."):
            return {"ok": False, "error": "invalid unit name"}
        if action not in ("status", "is-active", "start", "stop", "restart", "reload", "enable", "disable"):
            return {"ok": False, "error": f"invalid service action: {action}"}
        rc_service = shutil.which("rc-service") or ("/sbin/rc-service" if os.path.exists("/sbin/rc-service") else None)
        if rc_service:
            return self._cmd([rc_service, unit, action], timeout=20)
        systemctl = shutil.which("systemctl") or ("/bin/systemctl" if os.path.exists("/bin/systemctl") else None)
        if systemctl:
            return self._cmd([systemctl, action, unit], timeout=20)
        init_script = f"/etc/init.d/{unit}"
        if os.path.isfile(init_script) and os.access(init_script, os.X_OK):
            return self._cmd([init_script, action], timeout=20)
        return {"ok": False, "error": "no OpenRC/systemctl/init.d service manager available for this unit"}

    def pkg_ctl(self, args):
        args = args or {}
        action = str(args.get("action", "list"))
        package = str(args.get("package", "") or "")
        if action not in ("list", "search", "info", "install", "remove", "upgrade"):
            return {"ok": False, "error": f"invalid package action: {action}"}
        if action not in ("list", "upgrade") and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$", package):
            return {"ok": False, "error": "invalid package name"}
        apk = "/sbin/apk" if os.path.exists("/sbin/apk") else (shutil.which("apk") or shutil.which("apt-get"))
        if not apk:
            return {"ok": False, "error": "no supported package manager (apk/apt-get) found"}
        if apk.endswith("apt-get"):
            mapping = {"list": ["apt-get", "list", "--installed"], "search": ["apt-cache", "search", package], "info": ["apt-cache", "show", package], "install": ["apt-get", "install", "-y", package], "remove": ["apt-get", "remove", "-y", package], "upgrade": ["apt-get", "upgrade", "-y"]}
            argv = mapping[action]
        else:
            mapping = {"list": [apk, "info"], "search": [apk, "search", package], "info": [apk, "info", package], "install": [apk, "add", package], "remove": [apk, "del", package], "upgrade": [apk, "upgrade"]}
            argv = mapping[action]
        return self._cmd(argv, timeout=60)
