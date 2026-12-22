"""Perception and action tools for chef-agentd."""

import base64
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

from . import policy

_VISION_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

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
    {"name": "dev_server", "description": "Start, stop, list or read logs of a background dev/web server. start with dir serves that workspace directory on localhost (port auto-picked when omitted) and returns url http://localhost:PORT plus host_url when the port is forwarded to the host; start with cmd runs a custom server command (pass port). Use this to host websites or apps the user asked you to build.", "args": {"action": "start|stop|list|logs", "name": "string?", "cmd": "string?", "dir": "string?", "port": "int?", "cwd": "string?"}},
    {"name": "input_mouse", "description": "Move/click the pointer with xdotool (absolute coordinates).", "args": {"x": "int", "y": "int", "action": "move|click|doubleclick|mousedown|mouseup", "button": "1|2|3"}},
    {"name": "input_keyboard", "description": "Type text or press key combos with xdotool.", "args": {"text": "string?", "keys": "string?"}},
    {"name": "service_ctl", "description": "Query/control a service (OpenRC/systemctl/init.d if present).", "args": {"unit": "string", "action": "status|start|stop|restart|reload|enable|disable"}},
    {"name": "pkg_ctl", "description": "Query/change packages through apk if present.", "args": {"action": "list|search|info|install|remove|upgrade", "package": "string?"}},
    {"name": "system_info", "description": "Report live machine specs: OS, kernel, architecture, CPU model/cores, memory, disks, network interfaces, uptime.", "args": {}},
    {"name": "launch_app", "description": "Open a desktop app (terminal, browser, an installed app name/id) or a URL in the browser.", "args": {"app": "string?", "url": "http://...?"}},
    {"name": "wireless_ctl", "description": "Check or switch Wi-Fi and Bluetooth radios (rfkill/ip).", "args": {"device": "wifi|bluetooth", "action": "status|list|on|off"}},
    {"name": "kernel_module", "description": "Inspect or manage kernel drivers/modules with modprobe/rmmod.", "args": {"action": "list|loaded|info|load|unload", "module": "string?"}},
    {"name": "analyze_image", "description": "Analyze an image file or the screen: dimensions, colors, brightness, OCR text, and AI description when a vision endpoint is configured.", "args": {"path": "string?", "prompt": "string?"}},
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
        self._servers = {}
        self._servers_lock = threading.Lock()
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

    # ---------- specs, apps, radios, drivers, images ----------
    def system_info(self, args=None):
        uname = os.uname()
        os_name = ""
        try:
            for line in open("/etc/os-release", "r", encoding="utf-8"):
                if line.startswith("PRETTY_NAME="):
                    os_name = line.split("=", 1)[1].strip().strip('"')
                    break
        except OSError:
            pass
        if not os_name and os.path.exists("/etc/alpine-release"):
            try:
                os_name = "Alpine Linux " + open("/etc/alpine-release", "r", encoding="utf-8").read().strip()
            except OSError:
                pass

        cpu_model = ""
        cpu_cores = 0
        try:
            for line in open("/proc/cpuinfo", "r", encoding="utf-8"):
                low = line.lower()
                if not cpu_model and low.startswith("model name"):
                    cpu_model = line.split(":", 1)[1].strip()
                if low.startswith("processor"):
                    cpu_cores += 1
        except OSError:
            pass

        mem_total = mem_avail = 0
        try:
            for line in open("/proc/meminfo", "r", encoding="utf-8"):
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1])
        except OSError:
            pass

        disks = []
        try:
            st = os.statvfs("/")
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            disks.append({
                "mount": "/",
                "total_mb": round(total / 1048576.0, 1),
                "free_mb": round(free / 1048576.0, 1),
                "used_percent": round(100.0 * (total - free) / total, 1) if total else 0.0,
            })
        except OSError:
            pass

        interfaces = []
        try:
            for name in sorted(os.listdir("/sys/class/net"))[:10]:
                base = f"/sys/class/net/{name}"
                info = {"name": name, "loopback": name == "lo", "wireless": os.path.isdir(f"{base}/wireless") or os.path.isdir(f"{base}/phy80211")}
                try:
                    info["state"] = open(f"{base}/operstate", "r", encoding="utf-8").read().strip()
                    info["mac"] = open(f"{base}/address", "r", encoding="utf-8").read().strip()
                except OSError:
                    pass
                addr = self._cmd(["ip", "addr", "show", name], timeout=5)
                v4 = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", addr.get("stdout", ""))
                if v4:
                    info["ipv4"] = v4
                interfaces.append(info)
        except OSError:
            pass

        loadavg = []
        try:
            loadavg = open("/proc/loadavg", "r", encoding="utf-8").read().split()[:3]
        except OSError:
            pass
        uptime = 0
        try:
            uptime = int(float(open("/proc/uptime", "r", encoding="utf-8").read().split()[0]))
        except (OSError, ValueError, IndexError):
            pass

        return {
            "ok": True,
            "hostname": uname.nodename,
            "os": os_name or uname.sysname,
            "kernel": uname.release,
            "arch": uname.machine,
            "cpu_model": cpu_model or "unknown",
            "cpu_cores": cpu_cores,
            "memory_total_mb": round(mem_total / 1024.0, 1),
            "memory_available_mb": round(mem_avail / 1024.0, 1),
            "uptime_seconds": uptime,
            "loadavg": loadavg,
            "disks": disks,
            "interfaces": interfaces,
            "display": self._env().get("DISPLAY"),
            "uid": os.geteuid(),
        }

    _BROWSER_BINS = ("dillo", "firefox", "chromium-browser", "chromium", "epiphany", "midori", "netsurf", "links")
    _TERMINAL_ARGV = [
        "xterm", "-title", "Chef Terminal", "-bg", "#0d0818", "-fg", "#ede9fe",
        "-fa", "JetBrainsMono Nerd Font", "-fs", "10", "-b", "8", "-bw", "1",
    ]
    _DESKTOP_FIELD_CODES = {"%f", "%F", "%u", "%U", "%i", "%c", "%k", "%d", "%D", "%n", "%N", "%v", "%m"}

    def _desktop_exec(self, name):
        """Return the Exec line for an installed desktop entry matching an id or display name."""
        apps_dir = "/usr/share/applications"
        target = str(name).strip().lower()
        if not target or not os.path.isdir(apps_dir):
            return None
        best = None
        for fn in sorted(os.listdir(apps_dir)):
            if not fn.endswith(".desktop"):
                continue
            try:
                lines = open(os.path.join(apps_dir, fn), "r", encoding="utf-8", errors="replace").read().splitlines()
            except OSError:
                continue
            entries = {}
            in_main = False
            for line in lines:
                s = line.strip()
                if s.startswith("["):
                    in_main = s == "[Desktop Entry]"
                    continue
                if in_main and s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    entries.setdefault(k.strip(), v.strip())
            if entries.get("NoDisplay", "").lower() == "true" or entries.get("Hidden", "").lower() == "true":
                continue
            exec_line = entries.get("Exec", "")
            if not exec_line:
                continue
            if fn[:-8].lower() == target:
                return exec_line
            if best is None and target in (entries.get("Name", "").lower(), entries.get("GenericName", "").lower()):
                best = exec_line
        return best

    def _find_browser(self):
        for cand in self._BROWSER_BINS:
            path = shutil.which(cand)
            if path:
                return path
        return None

    def launch_app(self, args):
        args = args or {}
        app = str(args.get("app", "") or "").strip().lower()
        url = str(args.get("url", "") or "").strip()
        if url and not re.match(r"^https?://[^\s]+$", url):
            return {"ok": False, "error": "url must start with http:// or https://"}

        if not app and url:
            app = "browser"
        if app in ("browser", "web", "internet"):
            browser = self._find_browser()
            if not browser:
                return {"ok": False, "error": "no web browser installed; install one with pkg_ctl (for example dillo)"}
            argv = [browser] + ([url] if url else [])
        elif app in ("terminal", "xterm", "console"):
            argv = list(self._TERMINAL_ARGV)
        else:
            if not re.match(r"^[A-Za-z0-9_.+ -]{1,64}$", app):
                return {"ok": False, "error": "invalid app name"}
            exec_line = self._desktop_exec(app)
            if not exec_line:
                return {"ok": False, "error": f"app not found: {app} (try terminal or browser)"}
            argv = []
            url_used = False
            for tok in shlex.split(exec_line):
                if tok in self._DESKTOP_FIELD_CODES or (tok.startswith("%") and len(tok) == 2):
                    if tok in ("%u", "%U") and url and not url_used:
                        argv.append(url)
                        url_used = True
                    continue
                argv.append(tok)
            if url and not url_used:
                argv.append(url)
            if not argv:
                return {"ok": False, "error": f"desktop entry has no command: {app}"}

        try:
            proc = subprocess.Popen(
                argv, env=self._env(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
        except FileNotFoundError as exc:
            return {"ok": False, "error": f"launch failed: {exc}"}
        except OSError as exc:
            return {"ok": False, "error": f"launch failed: {exc}"}
        time.sleep(0.4)
        alive = proc.poll() is None
        return {
            "ok": bool(alive),
            "app": app,
            "argv": argv,
            "pid": proc.pid,
            "url": url or None,
            "running": alive,
            **({} if alive else {"error": f"process exited with code {proc.returncode}"}),
        }

    # ---------- dev servers ----------
    _DEV_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
    _DEV_DEFAULT_FORWARDS = "18000,18080"

    def _forwarded_dev_ports(self):
        raw = os.environ.get("CHEF_DEV_FORWARD_PORTS", self._DEV_DEFAULT_FORWARDS)
        ports = set()
        for part in re.split(r"[,\s]+", raw.strip()):
            if not part:
                continue
            try:
                if "-" in part:
                    a, b = [int(x) for x in part.split("-", 1)]
                    if 1 <= a <= b <= 65535:
                        ports.update(range(a, b + 1))
                else:
                    p = int(part)
                    if 1 <= p <= 65535:
                        ports.add(p)
            except ValueError:
                continue
        return ports

    @staticmethod
    def _port_free(port):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False
        finally:
            sock.close()

    def _pick_dev_port(self):
        for port in sorted(self._forwarded_dev_ports()):
            if self._port_free(port):
                return port
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]
        finally:
            sock.close()

    @staticmethod
    def _in_write_scope(path):
        return any(path == s or path.startswith(s + "/") for s in policy.WRITE_SCOPE)

    def _dev_entry(self, entry):
        proc = entry["proc"]
        running = proc.poll() is None
        port = entry["port"]
        forwarded = port in self._forwarded_dev_ports()
        url = f"http://localhost:{port}"
        out = {
            "name": entry["name"],
            "running": running,
            "port": port,
            "url": url,
            "pid": proc.pid,
            "kind": entry["kind"],
            "dir": entry.get("dir"),
            "cmd": entry.get("cmd"),
            "cwd": entry["cwd"],
            "log": entry["log"],
            "started_at": entry["started_at"],
            "uptime_seconds": round(max(0.0, time.time() - entry["started_at"]), 1),
        }
        if forwarded:
            out["host_url"] = url
        if not running:
            out["exit_code"] = proc.returncode
        return out

    def _dev_server_list(self):
        with self._servers_lock:
            entries = list(self._servers.values())
        servers = []
        for entry in entries:
            info = self._dev_entry(entry)
            servers.append(info)
            if not info["running"]:
                self._dev_reap(entry["name"])
        return {
            "ok": True,
            "action": "list",
            "servers": servers,
            "forwarded_ports": sorted(self._forwarded_dev_ports()),
        }

    def _dev_reap(self, name):
        with self._servers_lock:
            entry = self._servers.pop(name, None)
        if entry:
            try:
                entry["logf"].close()
            except Exception:  # noqa: BLE001
                pass

    def _dev_server_logs(self, args):
        name = str(args.get("name", "") or "").strip()
        with self._servers_lock:
            if not name:
                if len(self._servers) != 1:
                    return {"ok": False, "error": "name is required when several or no servers exist"}
                name = next(iter(self._servers))
            entry = self._servers.get(name)
        if not entry:
            return {"ok": False, "error": f"unknown dev server: {name}"}
        info = self._dev_entry(entry)
        try:
            with open(entry["log"], "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            return {"ok": False, "error": f"cannot read log: {exc}"}
        lines = text.splitlines()
        return {
            "ok": True,
            "action": "logs",
            "name": name,
            "log": entry["log"],
            "running": info["running"],
            "lines": len(lines),
            "tail": "\n".join(lines[-80:])[-4000:],
        }

    def _dev_server_stop(self, args):
        name = str(args.get("name", "") or "").strip()
        with self._servers_lock:
            if not name:
                if len(self._servers) != 1:
                    return {"ok": False, "error": "name is required when several or no servers exist"}
                name = next(iter(self._servers))
            entry = self._servers.get(name)
        if not entry:
            return {"ok": False, "error": f"unknown dev server: {name}"}
        proc = entry["proc"]
        was_running = proc.poll() is None
        if was_running:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        self._dev_reap(name)
        return {
            "ok": True,
            "action": "stop",
            "name": name,
            "port": entry["port"],
            "stopped": True,
            "was_running": was_running,
        }

    def _dev_server_start(self, args):
        name = str(args.get("name", "") or "").strip()
        if name and not self._DEV_NAME_RE.match(name):
            return {"ok": False, "error": "invalid server name (use letters, digits, _ . -; max 40 chars)"}
        cmd = str(args.get("cmd", "") or "").strip()
        raw_cwd = args.get("cwd")
        cwd = self.workspace
        if raw_cwd not in (None, ""):
            cwd = os.path.abspath(os.path.expanduser(str(raw_cwd)))
        resolved_cwd = os.path.realpath(cwd)
        if not self._in_write_scope(cwd) or not self._in_write_scope(resolved_cwd):
            return {"ok": False, "error": f"cwd outside workspace or /tmp: {cwd}"}
        if not os.path.isdir(cwd):
            return {"ok": False, "error": f"cwd does not exist: {cwd}"}

        raw_port = args.get("port")
        if raw_port not in (None, ""):
            try:
                port = int(raw_port)
                if not (1 <= port <= 65535):
                    raise ValueError
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid port"}
            if not self._port_free(port):
                return {"ok": False, "error": f"port {port} is already in use"}
        else:
            port = self._pick_dev_port()

        serve_dir = None
        if cmd:
            kind = "command"
            argv = ["/bin/sh", "-c", cmd]
        else:
            raw_dir = args.get("dir")
            if raw_dir not in (None, ""):
                serve_dir = os.path.abspath(os.path.expanduser(str(raw_dir)))
            else:
                serve_dir = cwd
            resolved_dir = os.path.realpath(serve_dir)
            if not self._in_write_scope(serve_dir) or not self._in_write_scope(resolved_dir):
                return {"ok": False, "error": f"directory outside workspace or /tmp: {serve_dir}"}
            if not os.path.isdir(serve_dir):
                return {"ok": False, "error": f"directory does not exist: {serve_dir}"}
            kind = "static"
            argv = ["python3", "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", serve_dir]

        if not name:
            base = os.path.basename(serve_dir or cwd) or "server"
            base = re.sub(r"[^A-Za-z0-9_.-]", "-", base).strip(".-") or "server"
            name = base[:32]
            with self._servers_lock:
                candidate, n = name, 2
                while candidate in self._servers:
                    candidate = f"{name[:36]}-{n}"
                    n += 1
                name = candidate
        with self._servers_lock:
            existing = self._servers.get(name)
            if existing and existing["proc"].poll() is None:
                return {"ok": False, "error": f"dev server '{name}' is already running on port {existing['port']}; stop it first"}
            if existing:
                self._servers.pop(name, None)

        log_dir = os.path.join(self.artifacts_dir, "dev-servers")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"{name}.log")
        env = self._env()
        env["PORT"] = str(port)
        env["HOST"] = "127.0.0.1"
        try:
            logf = open(log_path, "wb")
        except OSError as exc:
            return {"ok": False, "error": f"cannot open log: {exc}"}
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
            )
        except FileNotFoundError as exc:
            logf.close()
            return {"ok": False, "error": f"start failed: {exc}"}
        except OSError as exc:
            logf.close()
            return {"ok": False, "error": f"start failed: {exc}"}

        listening = False
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    listening = True
                    break
            except OSError:
                time.sleep(0.1)
        if proc.poll() is not None:
            try:
                logf.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                tail = open(log_path, "r", encoding="utf-8", errors="replace").read()[-1500:]
            except OSError:
                tail = ""
            return {
                "ok": False,
                "error": f"server exited immediately with code {proc.returncode}",
                "exit_code": proc.returncode,
                "log": log_path,
                "log_tail": tail,
            }

        entry = {
            "name": name,
            "port": port,
            "proc": proc,
            "logf": logf,
            "log": log_path,
            "kind": kind,
            "dir": serve_dir,
            "cmd": cmd or None,
            "cwd": cwd,
            "started_at": time.time(),
        }
        with self._servers_lock:
            self._servers[name] = entry
        info = self._dev_entry(entry)
        info.update({"ok": True, "action": "start", "listening": listening})
        if "host_url" not in info:
            info["host_note"] = (
                "port is not forwarded to the host; use QEMU_DEV_PORTS on the host "
                "and chef.dev_ports= in the guest to forward it"
            )
        return info

    def dev_server(self, args=None):
        args = args or {}
        action = str(args.get("action", "list") or "list").strip().lower()
        if action == "list":
            return self._dev_server_list()
        if action == "logs":
            return self._dev_server_logs(args)
        if action == "stop":
            return self._dev_server_stop(args)
        if action == "start":
            return self._dev_server_start(args)
        return {"ok": False, "error": f"invalid dev_server action: {action}"}

    def _rfkill_bin(self):
        for cand in ("/usr/sbin/rfkill", "/sbin/rfkill", "/usr/bin/rfkill"):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        return shutil.which("rfkill")

    def _wireless_interfaces(self):
        ifaces = []
        try:
            for name in sorted(os.listdir("/sys/class/net")):
                base = f"/sys/class/net/{name}"
                if not (os.path.isdir(f"{base}/wireless") or os.path.isdir(f"{base}/phy80211")):
                    continue
                state = ""
                try:
                    state = open(f"{base}/operstate", "r", encoding="utf-8").read().strip()
                except OSError:
                    pass
                ifaces.append({"name": name, "state": state})
        except OSError:
            pass
        return ifaces

    def _bluetooth_adapters(self):
        try:
            return sorted(os.listdir("/sys/class/bluetooth"))
        except OSError:
            return []

    def _network_status(self):
        """Read live network interfaces, IPv4 addresses, default route and DNS servers."""
        out = {"interfaces": [], "default_route": None, "dns_servers": []}
        addrs = {}
        res = self._cmd(["ip", "-4", "addr"], timeout=10)
        if res.get("ok"):
            cur = None
            for line in res.get("stdout", "").splitlines():
                m = re.match(r"^\d+:\s+([^:@\s]+)(?:@\S+)?:\s+", line)
                if m:
                    cur = m.group(1)
                    addrs.setdefault(cur, [])
                    continue
                m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)", line)
                if m and cur:
                    addrs.setdefault(cur, []).append(m.group(1))
        try:
            names = sorted(os.listdir("/sys/class/net"))
        except OSError:
            names = []
        for name in names:
            base = f"/sys/class/net/{name}"
            wireless = os.path.isdir(f"{base}/wireless") or os.path.isdir(f"{base}/phy80211")
            state = ""
            try:
                state = open(f"{base}/operstate", "r", encoding="utf-8").read().strip()
            except OSError:
                pass
            out["interfaces"].append({
                "name": name,
                "wireless": wireless,
                "state": state,
                "ipv4": addrs.get(name, []),
            })
        res = self._cmd(["ip", "route"], timeout=10)
        if res.get("ok"):
            for line in res.get("stdout", "").splitlines():
                if line.startswith("default "):
                    out["default_route"] = line.strip()
                    break
        try:
            for line in open("/etc/resolv.conf", "r", encoding="utf-8"):
                m = re.match(r"^\s*nameserver\s+(\S+)", line)
                if m:
                    out["dns_servers"].append(m.group(1))
        except OSError:
            pass
        return out

    def _no_wifi_error(self, network):
        bits = ["no Wi-Fi adapter is present on this machine"]
        ifaces = (network or {}).get("interfaces") or []
        wired = [i for i in ifaces if not i.get("wireless") and i.get("name") != "lo"]
        if wired:
            items = []
            for i in wired:
                ip = ", ".join(i.get("ipv4") or []) or "no IPv4 address"
                items.append(f"{i.get('name')} ({i.get('state') or 'unknown'}, {ip})")
            bits.append("wired network: " + "; ".join(items))
            rt = (network or {}).get("default_route")
            bits.append("default route: " + str(rt).strip() if rt else "no default route")
        return "; ".join(bits)

    def wireless_ctl(self, args):
        args = args or {}
        device = str(args.get("device", "wifi")).strip().lower()
        device = {"wi-fi": "wifi", "wlan": "wifi", "wireless": "wifi", "bt": "bluetooth"}.get(device, device)
        action = str(args.get("action", "status")).strip().lower()
        if device not in ("wifi", "bluetooth"):
            return {"ok": False, "error": "device must be wifi or bluetooth"}
        if action not in ("status", "list", "on", "off"):
            return {"ok": False, "error": "action must be status, list, on or off"}

        kind = "wifi" if device == "wifi" else "bluetooth"
        rfkill = self._rfkill_bin()
        if action in ("status", "list"):
            out = {
                "ok": True,
                "device": device,
                "action": action,
                "rfkill_available": bool(rfkill),
                "wifi_interfaces": self._wireless_interfaces() if device == "wifi" else [],
                "bluetooth_adapters": self._bluetooth_adapters() if device == "bluetooth" else [],
            }
            if rfkill:
                res = self._cmd([rfkill, "list", kind], timeout=10)
                out["rfkill_output"] = res.get("stdout", "").strip()
                out["blocked"] = bool(re.search(r"(Soft|Hard) blocked:\s*yes", out["rfkill_output"]))
            elif device == "bluetooth":
                btctl = shutil.which("bluetoothctl")
                if btctl:
                    res = self._cmd([btctl, "show"], timeout=10)
                    out["bluetoothctl"] = res.get("stdout", "").strip()
            if device == "wifi":
                out["wifi_hardware"] = bool(out["wifi_interfaces"])
                out["network"] = self._network_status()
            return out

        # on/off: radios are switched with rfkill when present.
        wifi_ifaces = self._wireless_interfaces() if device == "wifi" else []
        network = self._network_status() if device == "wifi" else None
        if rfkill:
            res = self._cmd([rfkill, "unblock" if action == "on" else "block", kind], timeout=15)
            res.update({"device": device, "action": action, "method": "rfkill"})
            if device == "wifi":
                res.update({"wifi_hardware": bool(wifi_ifaces), "wifi_interfaces": wifi_ifaces, "network": network})
                if not wifi_ifaces and not res.get("ok"):
                    res["error"] = self._no_wifi_error(network)
            return res
        if device == "wifi":
            if not wifi_ifaces:
                return {"ok": False, "error": self._no_wifi_error(network),
                        "wifi_hardware": False, "wifi_interfaces": [], "network": network}
            results = []
            ok = True
            for iface in ifaces:
                res = self._cmd(["ip", "link", "set", "dev", iface["name"], "up" if action == "on" else "down"], timeout=10)
                ok = ok and res["ok"]
                results.append({"name": iface["name"], "ok": res["ok"], "stderr": res.get("stderr", "")})
            return {"ok": ok, "device": device, "action": action, "method": "ip link", "interfaces": results}
        btctl = shutil.which("bluetoothctl")
        if btctl:
            res = self._cmd([btctl, "power", action], timeout=15)
            res.update({"device": device, "action": action, "method": "bluetoothctl"})
            return res
        return {"ok": False, "error": "rfkill is not installed; install util-linux-misc to control the bluetooth radio"}

    def kernel_module(self, args):
        args = args or {}
        action = str(args.get("action", "loaded")).strip().lower()
        module = str(args.get("module", "") or "").strip()
        if action not in ("list", "loaded", "info", "load", "unload"):
            return {"ok": False, "error": f"invalid module action: {action}"}
        if action in ("info", "load", "unload") and not re.match(r"^[A-Za-z0-9_-]{1,64}$", module):
            return {"ok": False, "error": "valid module name is required"}

        if action == "loaded":
            mods = []
            try:
                for line in open("/proc/modules", "r", encoding="utf-8"):
                    parts = line.split()
                    if not parts:
                        continue
                    mods.append({
                        "name": parts[0],
                        "size": int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0,
                        "used_by": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0,
                    })
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "action": "loaded", "count": len(mods), "modules": mods[:200]}

        kver = os.uname().release
        modroot = f"/lib/modules/{kver}"
        available = []
        if os.path.isdir(modroot):
            for root_dir, _dirs, names in os.walk(modroot):
                for n in names:
                    if n.endswith((".ko", ".ko.xz", ".ko.gz", ".ko.zst")):
                        base = n.split(".ko")[0]
                        available.append(base)
                if len(available) >= 1000:
                    break
        available = sorted(set(available))

        if action == "list":
            return {"ok": True, "action": "list", "kernel": kver, "count": len(available), "modules": available[:300]}
        if action == "info":
            norm = module.replace("-", "_")
            matches = [m for m in available if m.replace("-", "_") == norm][:10]
            out = {"ok": bool(matches), "action": "info", "module": module, "paths": [f"{modroot}/**/{m}.ko*" for m in matches]}
            modinfo = shutil.which("modinfo") or ("/sbin/modinfo" if os.path.exists("/sbin/modinfo") else None)
            if modinfo:
                res = self._cmd([modinfo, module], timeout=10)
                out["modinfo"] = res.get("stdout", "")[:4000]
                out["ok"] = out["ok"] or res["ok"]
            loaded = any(m["name"].replace("-", "_") == norm for m in self.kernel_module({"action": "loaded"}).get("modules", []))
            out["loaded"] = loaded
            if not out["ok"]:
                out["error"] = f"module not found: {module}"
            return out

        if action == "load":
            modprobe = shutil.which("modprobe") or ("/sbin/modprobe" if os.path.exists("/sbin/modprobe") else None)
            if not modprobe:
                return {"ok": False, "error": "modprobe is not available"}
            res = self._cmd([modprobe, module], timeout=20)
            loaded = any(m["name"].replace("-", "_") == module.replace("-", "_") for m in self.kernel_module({"action": "loaded"}).get("modules", []))
            res.update({"action": "load", "module": module, "loaded": loaded})
            return res

        rmmod = shutil.which("rmmod") or ("/sbin/rmmod" if os.path.exists("/sbin/rmmod") else None)
        if rmmod:
            res = self._cmd([rmmod, module], timeout=20)
        else:
            modprobe = shutil.which("modprobe") or ("/sbin/modprobe" if os.path.exists("/sbin/modprobe") else None)
            if not modprobe:
                return {"ok": False, "error": "rmmod/modprobe is not available"}
            res = self._cmd([modprobe, "-r", module], timeout=20)
        still_loaded = any(m["name"].replace("-", "_") == module.replace("-", "_") for m in self.kernel_module({"action": "loaded"}).get("modules", []))
        res.update({"action": "unload", "module": module, "still_loaded": still_loaded})
        return res

    def _vision_describe(self, path, fmt, prompt):
        base = (os.environ.get("CHEF_VISION_BASE") or "").rstrip("/")
        if not base:
            return None, "not_configured"
        model = os.environ.get("CHEF_VISION_MODEL") or "local-vision"
        key = os.environ.get("CHEF_VISION_API_KEY", "")
        key_file = os.environ.get("CHEF_VISION_KEY_FILE", "")
        if not key and key_file:
            try:
                key = open(key_file, "r", encoding="utf-8").read(512).strip()
            except OSError:
                key = ""
        mime = {"JPEG": "image/jpeg", "JPG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif",
                "WEBP": "image/webp", "BMP": "image/bmp"}.get((fmt or "PNG").upper(), "image/png")
        try:
            with open(path, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
        except OSError as exc:
            return None, f"read_error: {exc}"
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 400,
            "stream": False,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            }],
        }
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(
            base + "/chat/completions", data=json.dumps(payload).encode("utf-8"),
            method="POST", headers=headers,
        )
        try:
            with _VISION_OPENER.open(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            msg = ((data.get("choices") or [{}])[0].get("message") or {})
            text = (msg.get("content") or "").strip()
            if not text:
                return None, "empty_vision_response"
            return text[:4000], model
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
            return None, f"vision_error: {type(exc).__name__}: {exc}"[:300]

    def analyze_image(self, args=None):
        args = args or {}
        raw = str(args.get("path", "") or "").strip()
        if raw.lower() in ("", "screen", "screenshot", ":screen"):
            path = (self.last_screenshot or {}).get("path") or os.path.join(self.artifacts_dir, "screen.png")
        else:
            path = os.path.abspath(os.path.expanduser(raw))
        if policy.is_credential_path(path):
            return {"ok": False, "error": "blocked by policy: credential path access"}
        if not os.path.isfile(path):
            return {"ok": False, "error": f"image not found: {path}"}
        size = os.path.getsize(path)
        if size > 20 * 1024 * 1024:
            return {"ok": False, "error": "image too large (>20 MiB)"}

        prompt = str(args.get("prompt") or "Describe this image in clear detail. Mention any visible text.")[:500]
        fmt, width, height = "", 0, 0
        ident = self._cmd(["identify", "-format", "%m|%w|%h", path], timeout=15)
        if not ident["ok"]:
            ident = self._cmd(["magick", "identify", "-format", "%m|%w|%h", path], timeout=15)
        if ident["ok"]:
            parts = ident["stdout"].strip().split("|")
            if len(parts) >= 3:
                fmt = parts[0]
                try:
                    width, height = int(parts[1]), int(parts[2])
                except ValueError:
                    pass
        if not fmt and not width:
            return {"ok": False, "error": "file is not a readable image"}

        brightness = contrast = None
        stats = self._cmd(["magick", path, "-colorspace", "Gray", "-format", "%[fx:mean]|%[fx:standard_deviation]", "info:"], timeout=20)
        if stats["ok"] and "|" in stats["stdout"]:
            try:
                b, c = stats["stdout"].strip().split("|", 1)
                brightness, contrast = round(float(b), 4), round(float(c), 4)
            except ValueError:
                pass

        colors = []
        hist = self._cmd(["magick", path, "-resize", "120x120", "-colors", "5", "-format", "%c", "histogram:info:-"], timeout=20)
        if hist["ok"]:
            for line in hist["stdout"].splitlines()[:8]:
                m = re.search(r"^\s*(\d+):.*?#([0-9A-Fa-f]{6})", line)
                if m:
                    colors.append({"count": int(m.group(1)), "hex": "#" + m.group(2).upper()})

        ocr_text = None
        tesseract = shutil.which("tesseract") or ("/usr/bin/tesseract" if os.path.exists("/usr/bin/tesseract") else None)
        if tesseract:
            ocr = self._cmd([tesseract, path, "stdout"], timeout=40)
            if ocr["ok"] and ocr["stdout"].strip():
                ocr_text = ocr["stdout"].strip()[:4000]

        description, vision_info = self._vision_describe(path, fmt, prompt)
        out = {
            "ok": True,
            "path": path,
            "format": fmt,
            "width": width,
            "height": height,
            "size": size,
            "brightness": brightness,
            "contrast": contrast,
            "colors": colors,
            "ocr_text": ocr_text,
            "description": description,
        }
        if description:
            out["vision"] = "configured"
            out["vision_model"] = vision_info
        elif vision_info == "not_configured":
            out["vision"] = "not_configured"
        else:
            out["vision"] = "error"
            out["vision_error"] = vision_info
        return out
