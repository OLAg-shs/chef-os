#!/usr/bin/python3
"""Chef OS Command Center — riced dark Tkinter dashboard for chef-agentd."""

import base64
import json
import os
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.request

import tkinter as tk

BASE_URL = os.environ.get("CHEF_AGENT_URL", "http://127.0.0.1:8787").rstrip("/")
TOKEN_FILE = os.environ.get("CHEF_AGENT_TOKEN_FILE", "/run/chef/agent.token")

# Tokyo-night inspired palette
BG = "#0a0e17"
BG_DEEP = "#070a11"
PANEL = "#121827"
PANEL_2 = "#182135"
PANEL_3 = "#1f2b43"
BORDER = "#27344f"
BORDER_HI = "#3b4d73"
FG = "#e8eefc"
MUTED = "#8493b0"
DIM = "#5c6b88"
ACCENT = "#7aa2f7"
CYAN = "#2dd4bf"
PURPLE = "#bb9af7"
GREEN = "#9ece6a"
YELLOW = "#e0af68"
ORANGE = "#ff9e64"
RED = "#f7768e"
FONT = "DejaVu Sans"
MONO = "DejaVu Sans Mono"

BUILD_GOAL = (
    "Continue building Chef OS: inspect kernel, memory and disk, write the next OS build plan "
    "in /root/chef-workspace/os-build/PLAN.md, verify it, and take a screenshot."
)


def read_token():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return os.environ.get("CHEF_AGENT_TOKEN", "")


class ChefUI:
    def __init__(self, root):
        self.root = root
        self.token = read_token()
        self.q = queue.Queue()
        self.running = True
        self.last_shot_ts = 0.0
        self._shot_img = None
        self._approval_sig = None
        self._online = None
        self._autopilot = False
        self._autopilot_busy = False
        self._health = {}
        self._system = {}
        self._bars = []

        root.title("Chef OS · Command Center")
        root.configure(bg=BG)
        root.geometry("1220x720+24+18")
        root.minsize(1040, 640)
        root.protocol("WM_DELETE_WINDOW", self._close)

        self._build()
        self._tick()
        self.poller = threading.Thread(target=self._poll_loop, name="chef-ui-poll", daemon=True)
        self.poller.start()
        root.after(120, self._drain)

    # ---------- small helpers ----------
    def _label(self, parent, text="", fg=FG, bg=BG, font=(FONT, 10), **kw):
        kw.setdefault("justify", "left")
        return tk.Label(parent, text=text, fg=fg, bg=bg, font=font, anchor="w", **kw)

    def _button(self, parent, text, command, bg=PANEL_2, fg=FG, hover=PANEL_3,
                font=(FONT, 9), padx=12, pady=5, **kw):
        b = tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                      activebackground=hover, activeforeground=FG, relief="flat", bd=0,
                      font=font, padx=padx, pady=pady, highlightthickness=0,
                      cursor="hand2", **kw)
        return b

    def _card(self, parent, title, accent=ACCENT, right_text=None):
        outer = tk.Frame(parent, bg=PANEL, highlightbackground=BORDER,
                         highlightthickness=1, bd=0)
        head = tk.Frame(outer, bg=PANEL)
        head.pack(fill="x", padx=14, pady=(10, 6))
        tk.Frame(head, bg=accent, width=3, height=13).pack(side="left", padx=(0, 8))
        self._label(head, title, fg=FG, bg=PANEL, font=(FONT, 9, "bold")).pack(side="left")
        right = None
        if right_text is not None:
            right = self._label(head, right_text, fg=MUTED, bg=PANEL, font=(MONO, 8))
            right.pack(side="right")
        body = tk.Frame(outer, bg=PANEL)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        return outer, body, right

    def _make_bar(self, parent, color):
        c = tk.Canvas(parent, height=6, bg=PANEL_2, highlightthickness=0, bd=0)
        state = {"pct": 0.0, "color": color}

        def redraw(_event=None):
            c.delete("all")
            w = max(20, c.winfo_width())
            c.create_rectangle(0, 0, w, 6, fill=PANEL_2, width=0)
            pct = max(0.0, min(100.0, state["pct"])) / 100.0
            if pct > 0:
                c.create_rectangle(0, 0, max(3, int(w * pct)), 6, fill=state["color"], width=0)

        c.bind("<Configure>", redraw)
        self._bars.append((state, redraw))
        return c, state, redraw

    def _set_bar(self, state, redraw, pct):
        state["pct"] = pct
        redraw()

    # ---------- layout ----------
    def _build(self):
        # Top bar
        top = tk.Frame(self.root, bg=BG_DEEP, height=58,
                       highlightbackground=BORDER, highlightthickness=0)
        top.pack(fill="x", side="top")
        top.pack_propagate(False)

        mark = tk.Canvas(top, width=30, height=30, bg=BG_DEEP, highlightthickness=0)
        mark.pack(side="left", padx=(18, 10), pady=14)
        mark.create_oval(2, 2, 28, 28, fill=PANEL_2, outline=ACCENT, width=2)
        mark.create_oval(9, 9, 21, 21, fill=ACCENT, outline="")
        mark.create_oval(12, 12, 18, 18, fill=BG_DEEP, outline="")

        brand = tk.Frame(top, bg=BG_DEEP)
        brand.pack(side="left", pady=10)
        self._label(brand, "CHEF OS", fg=FG, bg=BG_DEEP, font=(FONT, 14, "bold")).pack(anchor="w")
        self._label(brand, "Agentic Linux · Command Center", fg=MUTED, bg=BG_DEEP,
                    font=(FONT, 8)).pack(anchor="w")

        self.clock_lbl = self._label(top, time.strftime("%H:%M"), fg=FG, bg=BG_DEEP,
                                     font=(MONO, 15, "bold"))
        self.clock_lbl.pack(side="right", padx=(10, 18), pady=14)
        self.status_lbl = self._label(top, "● CONNECTING", fg=YELLOW, bg=BG_DEEP,
                                      font=(FONT, 9, "bold"))
        self.status_lbl.pack(side="right", padx=10, pady=18)

        chips = tk.Frame(top, bg=BG_DEEP)
        chips.pack(side="right", padx=8, pady=16)
        self.model_chip = self._label(chips, "● MODEL …", fg=MUTED, bg=PANEL, font=(MONO, 8))
        self.model_chip.pack(side="left", padx=3)
        self.kernel_chip = self._label(chips, "Linux …", fg=CYAN, bg=PANEL, font=(MONO, 8))
        self.kernel_chip.pack(side="left", padx=3)
        self.root_chip = self._label(chips, "root …", fg=GREEN, bg=PANEL, font=(MONO, 8))
        self.root_chip.pack(side="left", padx=3)

        root_body = tk.Frame(self.root, bg=BG)
        root_body.pack(fill="both", expand=True)

        # Sidebar
        side = tk.Frame(root_body, bg=BG_DEEP, width=200)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)

        def side_title(text, top_pad=14):
            self._label(side, text, fg=DIM, bg=BG_DEEP, font=(FONT, 8, "bold")).pack(
                fill="x", padx=16, pady=(top_pad, 6))

        side_title("DESKTOP", 16)
        for text, cmd, hint in (
            ("▸  Open Terminal", self._open_terminal, "xterm"),
            ("▸  Capture Screen", self._capture_now, "refresh preview"),
        ):
            row = tk.Frame(side, bg=BG_DEEP)
            row.pack(fill="x", padx=10, pady=2)
            self._button(row, text, cmd, bg=BG_DEEP, fg=FG, hover=PANEL_2,
                         anchor="w", padx=8, pady=7).pack(side="left", fill="x", expand=True)

        side_title("QUICK GOALS")
        self._quick_buttons = {}
        for label, text in (
            ("System status", "Report system status with CPU, memory, kernel and uptime."),
            ("Build / continue OS", BUILD_GOAL),
            ("Take screenshot", "Take a screenshot of the screen."),
            ("Open a terminal", "Open a terminal window."),
        ):
            b = self._button(side, "  " + label, lambda t=text: self._submit_goal(t),
                             bg=BG_DEEP, fg=MUTED, hover=PANEL_2, anchor="w",
                             font=(FONT, 9), padx=8, pady=6)
            b.pack(fill="x", padx=10, pady=1)
            self._quick_buttons[label] = b

        side_title("AGENT MODE")
        self.auto_box = tk.Frame(side, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        self.auto_box.pack(fill="x", padx=12, pady=(0, 8))
        self.auto_btn = self._button(self.auto_box, "AUTOPILOT  OFF", self._toggle_autopilot,
                                     bg=PANEL_2, fg=MUTED, hover=PANEL_3, font=(FONT, 8, "bold"),
                                     padx=8, pady=6)
        self.auto_btn.pack(fill="x", padx=6, pady=(6, 3))
        self.auto_hint = self._label(self.auto_box, "confirm actions need approval", fg=DIM,
                                     bg=PANEL, font=(FONT, 7), wraplength=166)
        self.auto_hint.pack(fill="x", padx=8, pady=(0, 6))

        self.side_root = self._label(side, "● root session · uid 0\nLinux kernel live",
                                     fg=DIM, bg=BG_DEEP, font=(MONO, 7), justify="left")
        self.side_root.pack(side="bottom", fill="x", padx=16, pady=12)
        self._label(side, "CHEF OS  1.0-alpha", fg=DIM, bg=BG_DEEP,
                    font=(MONO, 7)).pack(side="bottom", anchor="w", padx=16)

        # Main workspace
        body = tk.Frame(root_body, bg=BG)
        body.pack(side="left", fill="both", expand=True, padx=12, pady=10)
        body.grid_columnconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=0)
        body.grid_rowconfigure(0, weight=1)

        left = tk.Frame(body, bg=BG)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        right = tk.Frame(body, bg=BG, width=356)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_propagate(False)

        # Left: agent task
        task_outer, task_in, self.task_head_right = self._card(left, "AGENT TASK", ACCENT, "idle")
        task_outer.pack(fill="x", pady=(0, 10))
        top_task = tk.Frame(task_in, bg=PANEL)
        top_task.pack(fill="x", pady=(0, 6))
        self.status_pill = self._label(top_task, "IDLE", fg=MUTED, bg=PANEL_2,
                                       font=(MONO, 8, "bold"), padx=8, pady=2)
        self.status_pill.pack(side="left", padx=(0, 8))
        self.goal_lbl = self._label(top_task, "No task yet. Ask the agent anything below.",
                                    fg=FG, bg=PANEL, font=(FONT, 10), wraplength=560)
        self.goal_lbl.pack(side="left", fill="x", expand=True)
        self.steps_txt = tk.Text(task_in, height=8, bg=PANEL_2, fg=FG, insertbackground=FG,
                                 relief="flat", font=(MONO, 9), wrap="word", bd=0,
                                 highlightthickness=1, highlightbackground=BORDER,
                                 padx=10, pady=8, spacing1=1, spacing3=1)
        self.steps_txt.pack(fill="x")
        self.steps_txt.tag_configure("tool", foreground=ACCENT)
        self.steps_txt.tag_configure("ok", foreground=GREEN)
        self.steps_txt.tag_configure("err", foreground=RED)
        self.steps_txt.tag_configure("muted", foreground=MUTED)
        self.steps_txt.tag_configure("result", foreground=CYAN)
        self.steps_txt.configure(state="disabled")

        # Left: activity log
        log_outer, log_in, _ = self._card(left, "ACTIVITY", CYAN)
        log_outer.pack(fill="both", expand=True, pady=(0, 10))
        self.out_txt = tk.Text(log_in, height=7, bg=PANEL, fg=FG, insertbackground=FG,
                               relief="flat", font=(MONO, 8), wrap="word", bd=0,
                               highlightthickness=0, padx=2, pady=2, spacing1=1)
        self.out_txt.pack(fill="both", expand=True)
        self.out_txt.tag_configure("goal", foreground=ACCENT)
        self.out_txt.tag_configure("err", foreground=RED)
        self.out_txt.tag_configure("ok", foreground=GREEN)
        self.out_txt.tag_configure("warn", foreground=YELLOW)
        self.out_txt.tag_configure("muted", foreground=MUTED)
        self.out_txt.tag_configure("time", foreground=DIM)
        self.out_txt.configure(state="disabled")

        # Left: composer
        composer = tk.Frame(left, bg=PANEL, highlightbackground=BORDER_HI, highlightthickness=1)
        composer.pack(fill="x")
        inner = tk.Frame(composer, bg=PANEL)
        inner.pack(fill="x", padx=10, pady=8)
        self._label(inner, "›", fg=CYAN, bg=PANEL, font=(MONO, 13, "bold")).pack(
            side="left", padx=(2, 6))
        self.goal_entry = tk.Entry(inner, bg=PANEL_2, fg=FG, insertbackground=ACCENT,
                                   relief="flat", font=(FONT, 10), highlightthickness=1,
                                   highlightbackground=BORDER, highlightcolor=ACCENT)
        self.goal_entry.pack(side="left", fill="x", expand=True, ipady=7, padx=(0, 8))
        self.goal_entry.bind("<Return>", lambda _e: self._submit_from_entry())
        self._button(inner, "Run", self._submit_from_entry, bg=ACCENT, fg="#0a0e17",
                     hover="#9ab8ff", font=(FONT, 9, "bold"), padx=16, pady=7).pack(side="right")
        self._button(inner, "Continue", self._continue_from_entry, bg=PANEL_2, fg=CYAN,
                     hover=PANEL_3, font=(FONT, 9, "bold"), padx=12, pady=7).pack(
                         side="right", padx=(0, 6))
        self._label(composer, 'Enter sends a goal · "Continue" resumes the last task · '
                              '"Build / continue OS" asks the agent to keep building',
                    fg=DIM, bg=PANEL, font=(FONT, 7)).pack(fill="x", padx=14, pady=(0, 6))

        # Right: system
        sys_outer, sys_in, _ = self._card(right, "SYSTEM", GREEN, "live")
        sys_outer.pack(fill="x", pady=(0, 10))
        up_row = tk.Frame(sys_in, bg=PANEL)
        up_row.pack(fill="x", pady=(0, 6))
        self.up_lbl = self._label(up_row, "00:00:00", fg=FG, bg=PANEL, font=(MONO, 18, "bold"))
        self.up_lbl.pack(side="left")
        self._label(up_row, "  uptime", fg=DIM, bg=PANEL, font=(FONT, 8)).pack(
            side="left", pady=(8, 0))
        self.load_lbl = self._label(up_row, "load —", fg=MUTED, bg=PANEL, font=(MONO, 8))
        self.load_lbl.pack(side="right", pady=(8, 0))

        cpu_head = tk.Frame(sys_in, bg=PANEL)
        cpu_head.pack(fill="x")
        self._label(cpu_head, "CPU", fg=MUTED, bg=PANEL, font=(FONT, 8, "bold")).pack(side="left")
        self.cpu_lbl = self._label(cpu_head, "—", fg=FG, bg=PANEL, font=(MONO, 8))
        self.cpu_lbl.pack(side="right")
        self.cpu_bar, self._cpu_state, self._cpu_redraw = self._make_bar(sys_in, ACCENT)
        self.cpu_bar.pack(fill="x", pady=(3, 8))

        mem_head = tk.Frame(sys_in, bg=PANEL)
        mem_head.pack(fill="x")
        self._label(mem_head, "MEMORY", fg=MUTED, bg=PANEL, font=(FONT, 8, "bold")).pack(side="left")
        self.mem_lbl = self._label(mem_head, "—", fg=FG, bg=PANEL, font=(MONO, 8))
        self.mem_lbl.pack(side="right")
        self.mem_bar, self._mem_state, self._mem_redraw = self._make_bar(sys_in, CYAN)
        self.mem_bar.pack(fill="x", pady=(3, 8))

        self.sys_foot = self._label(sys_in, "kernel — · processes —", fg=DIM, bg=PANEL,
                                    font=(MONO, 8), wraplength=326)
        self.sys_foot.pack(fill="x")

        # Right: approvals
        appr_outer, appr_in, self.appr_head_right = self._card(right, "APPROVALS", YELLOW, "0")
        appr_outer.pack(fill="x", pady=(0, 10))
        self.appr_body = tk.Frame(appr_in, bg=PANEL)
        self.appr_body.pack(fill="x")
        self._render_approvals([])

        # Right: screenshot preview
        shot_outer, shot_in, self.shot_meta = self._card(right, "SCREEN PREVIEW", PURPLE, "waiting")
        shot_outer.pack(fill="both", expand=True)
        self.shot_lbl = tk.Label(shot_in, text="capturing…", fg=DIM, bg=PANEL_2,
                                 font=(FONT, 9), height=8, bd=0)
        self.shot_lbl.pack(fill="both", expand=True)

        self._log("Chef OS Command Center online · connected to " + BASE_URL, "muted")
        self._log("Agent runs as root with full kernel, memory, I/O and display access. "
                  "Risky actions wait for approval unless Autopilot is on.", "muted")

    # ---------- log / clock ----------
    def _log(self, text, tag=None):
        try:
            self.out_txt.configure(state="normal")
            self.out_txt.insert("end", time.strftime("%H:%M:%S ") , "time")
            self.out_txt.insert("end", str(text).rstrip() + "\n", tag or ())
            self.out_txt.see("end")
            self.out_txt.configure(state="disabled")
        except tk.TclError:
            pass

    def _tick(self):
        if not self.running:
            return
        try:
            self.clock_lbl.configure(text=time.strftime("%H:%M"))
        except tk.TclError:
            return
        self.root.after(1000, self._tick)

    # ---------- HTTP ----------
    def _http(self, method, path, body=None, timeout=8):
        headers = {"Authorization": "Bearer " + self.token}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(BASE_URL + path, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    # ---------- polling ----------
    def _poll_loop(self):
        while self.running:
            try:
                if not self._health:
                    health = json.loads(self._http("GET", "/health", timeout=2).decode("utf-8"))
                    self.q.put(("health", health))
                state = json.loads(self._http("GET", "/state", timeout=2).decode("utf-8"))
                self.q.put(("state", state))
                self.q.put(("online", True))
            except Exception:  # noqa: BLE001
                self.q.put(("online", False))
            now = time.time()
            if self.running and now - self.last_shot_ts > 5.0:
                self.last_shot_ts = now
                try:
                    png = self._http("GET", "/screenshot", timeout=6)
                    self.q.put(("shot", png))
                except Exception:  # noqa: BLE001
                    pass
            for _ in range(15):
                if not self.running:
                    break
                time.sleep(0.1)

    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "state":
                    self._apply_state(payload)
                elif kind == "health":
                    self._apply_health(payload)
                elif kind == "shot":
                    self._apply_shot(payload)
                elif kind == "online":
                    self._set_online(payload)
                elif kind == "log":
                    self._log(*payload)
                elif kind == "result":
                    text, level = payload
                    tag = {"ok": "ok", "err": "err", "warn": "warn"}.get(level, None)
                    self._log(text, tag)
                elif kind == "autopilot":
                    self._apply_autopilot(payload)
        except queue.Empty:
            pass
        if self.running:
            self.root.after(120, self._drain)

    def _set_online(self, online):
        if online == self._online:
            return
        self._online = online
        if online:
            self.status_lbl.configure(text="● AGENT ONLINE", fg=GREEN)
        else:
            self.status_lbl.configure(text="● AGENT OFFLINE", fg=RED)

    def _apply_health(self, health):
        self._health = health or {}
        kernel = self._health.get("kernel") or "Linux"
        arch = self._health.get("arch") or "x86_64"
        uid = self._health.get("uid", 0)
        self.kernel_chip.configure(text=f"Linux {kernel} {arch}")
        self.root_chip.configure(text=f"root uid {uid}")
        self.side_root.configure(text=f"● {self._health.get('user', 'root')} session · uid {uid}\n"
                                      f"Linux {kernel} {arch}")
        self._apply_backend(self._health.get("backend") or {})
        self.auto_hint.configure(text="confirm actions auto-approved" if self._autopilot
                                 else "confirm actions need approval")

    def _apply_backend(self, backend):
        mode = str((backend or {}).get("mode") or "offline").lower()
        error = bool((backend or {}).get("last_error"))
        if mode == "local" and backend.get("ready", True) and not error:
            text, fg = "● MODEL READY", GREEN
        elif mode in ("external", "relay") and backend.get("ready", True) and not error:
            text, fg = "● EXTERNAL RELAY", YELLOW
        else:
            text, fg = "● OFFLINE RULES", ORANGE
        try:
            self.model_chip.configure(text=text, fg=fg)
        except tk.TclError:
            pass

    def _apply_autopilot(self, enabled):
        self._autopilot = bool(enabled)
        self._autopilot_busy = False
        if self._autopilot:
            self.auto_btn.configure(text="AUTOPILOT  ON", bg="#3b2f1d", fg=YELLOW)
            self.auto_hint.configure(text="confirm actions auto-approved")
        else:
            self.auto_btn.configure(text="AUTOPILOT  OFF", bg=PANEL_2, fg=MUTED)
            self.auto_hint.configure(text="confirm actions need approval")

    def _apply_state(self, state):
        sysinfo = state.get("system") or self._system
        self._system = sysinfo
        cpu = float(sysinfo.get("cpu_percent", 0) or 0)
        mem = float(sysinfo.get("mem_percent", 0) or 0)
        self.cpu_lbl.configure(text=f"{cpu:4.1f}%")
        self._set_bar(self._cpu_state, self._cpu_redraw, cpu)
        self.mem_lbl.configure(text=f"{mem:4.1f}% · {sysinfo.get('mem_used_mb', 0):.0f}/"
                                     f"{sysinfo.get('mem_total_mb', 0):.0f} MB")
        self._set_bar(self._mem_state, self._mem_redraw, mem)
        up = int(sysinfo.get("uptime_seconds", 0) or 0)
        self.up_lbl.configure(text=f"{up // 3600:02d}:{(up % 3600) // 60:02d}:{up % 60:02d}")
        loads = sysinfo.get("loadavg") or []
        self.load_lbl.configure(text="load " + " ".join(str(x) for x in loads[:3]))
        kernel = self._health.get("kernel") or "Linux"
        self.sys_foot.configure(
            text=f"kernel {kernel} · {sysinfo.get('process_count', 0)} processes · "
                 f"{sysinfo.get('mem_total_mb', 0):.0f} MB RAM")
        if state.get("autopilot") is not None and not self._autopilot_busy:
            if bool(state.get("autopilot")) != self._autopilot:
                self._apply_autopilot(bool(state.get("autopilot")))
        backend = state.get("backend") or {}
        self._apply_backend(backend)
        self.task_head_right.configure(
            text=f"{backend.get('name', 'auto')}:{backend.get('model') or 'auto'}")

        task = state.get("last_task")
        if task:
            self.goal_lbl.configure(text=task.get("goal", ""))
            status = str(task.get("status", ""))
            colors = {"completed": GREEN, "running": ACCENT, "awaiting_approval": YELLOW,
                      "failed": RED, "blocked": RED, "stopped": ORANGE}
            self.status_pill.configure(text=status.upper().replace("_", " "),
                                       fg=colors.get(status, MUTED))
            self.task_head_right.configure(
                text=f"{task.get('id', '')} · {task.get('steps_count', 0)} steps")
            self._render_steps(task)
        else:
            self.goal_lbl.configure(text="No task yet. Ask the agent anything below.")
            self.status_pill.configure(text="IDLE", fg=MUTED)
            self._render_steps(None)

        pending = state.get("pending_approvals") or []
        self.appr_head_right.configure(text=str(len(pending)))
        sig = json.dumps(pending, sort_keys=True)
        if sig != self._approval_sig:
            self._approval_sig = sig
            self._render_approvals(pending)

        shot = state.get("last_screenshot") or {}
        if shot.get("width"):
            self.shot_meta.configure(
                text=f"{shot.get('width')}×{shot.get('height')} · {shot.get('size', 0) // 1024} KB · "
                     f"{'non-blank' if shot.get('non_blank') else 'blank'}")

    def _render_steps(self, task):
        self.steps_txt.configure(state="normal")
        self.steps_txt.delete("1.0", "end")
        if not task:
            self.steps_txt.insert("end", "Waiting for a goal…\n", "muted")
            self.steps_txt.configure(state="disabled")
            return
        steps = task.get("steps") or []
        if not steps:
            self.steps_txt.insert("end", "Thinking / planning…\n", "muted")
        for i, st in enumerate(steps, 1):
            res = st.get("result") or {}
            mark = "✓" if res.get("ok") else "✗"
            tag = "ok" if res.get("ok") else "err"
            self.steps_txt.insert("end", f"{i:02d}  ", "muted")
            self.steps_txt.insert("end", f"{mark} ", tag)
            self.steps_txt.insert("end", str(st.get("tool", "?")), "tool")
            args = st.get("args") or {}
            if st.get("tool") == "run_shell":
                self.steps_txt.insert("end", "  " + str(args.get("cmd", ""))[:86] + "\n", "muted")
            elif st.get("tool") == "input_keyboard":
                self.steps_txt.insert("end", "  " + str(args.get("text") or args.get("keys") or "")[:70] + "\n", "muted")
            elif st.get("tool") == "file_ops":
                self.steps_txt.insert("end", f"  {args.get('action', '')} {args.get('path', '')}"[:96] + "\n", "muted")
            elif st.get("tool") == "input_mouse":
                self.steps_txt.insert("end", f"  ({args.get('x')},{args.get('y')}) {args.get('action', 'move')}\n", "muted")
            else:
                self.steps_txt.insert("end", "\n")
            if not res.get("ok") and res.get("error"):
                self.steps_txt.insert("end", "      error: " + str(res["error"])[:160] + "\n", "err")
            elif res.get("stdout"):
                first = str(res["stdout"]).strip().splitlines()[0] if str(res["stdout"]).strip() else ""
                if first:
                    self.steps_txt.insert("end", "      " + first[:150] + "\n", "muted")
        status = str(task.get("status", ""))
        if status == "completed" and task.get("result"):
            self.steps_txt.insert("end", "\n")
            self.steps_txt.insert("end", "RESULT  ", "ok")
            self.steps_txt.insert("end", str(task["result"])[:900] + "\n", "result")
        elif status in ("failed", "blocked", "stopped") and task.get("result"):
            self.steps_txt.insert("end", "\n")
            self.steps_txt.insert("end", f"{status.upper()}  ", "err")
            self.steps_txt.insert("end", str(task["result"])[:600] + "\n", "err")
        self.steps_txt.configure(state="disabled")
        self.steps_txt.see("end")

    def _render_approvals(self, pending):
        for child in self.appr_body.winfo_children():
            child.destroy()
        if not pending:
            self._label(self.appr_body, "No pending approvals", fg=DIM, bg=PANEL,
                        font=(FONT, 9)).pack(anchor="w")
            return
        for p in pending[:2]:
            box = tk.Frame(self.appr_body, bg=PANEL_2, highlightbackground="#5c4a26",
                           highlightthickness=1)
            box.pack(fill="x", pady=3)
            tool = p.get("tool", "?")
            args = json.dumps(p.get("args") or {})[:150]
            self._label(box, f"⚠ {tool}  {args}", fg=YELLOW, bg=PANEL_2,
                        font=(MONO, 8), wraplength=310).pack(anchor="w", padx=8, pady=(6, 0))
            self._label(box, str(p.get("reason", ""))[:120], fg=FG, bg=PANEL_2,
                        font=(FONT, 8), wraplength=310).pack(anchor="w", padx=8)
            btns = tk.Frame(box, bg=PANEL_2)
            btns.pack(anchor="w", padx=8, pady=6)
            aid = p.get("approval_id", "")
            self._button(btns, "Approve", lambda a=aid: self._approve(a, True),
                         bg=GREEN, fg="#0a0e17", hover="#b7e087",
                         font=(FONT, 8, "bold"), padx=12, pady=3).pack(side="left", padx=(0, 6))
            self._button(btns, "Reject", lambda a=aid: self._approve(a, False),
                         bg=PANEL, fg=RED, hover=PANEL_3, font=(FONT, 8),
                         padx=12, pady=3).pack(side="left")

    def _apply_shot(self, png):
        try:
            img = tk.PhotoImage(data=base64.b64encode(png).decode("ascii"))
            factor = max(1, (img.width() + 319) // 320)
            if factor > 1:
                img = img.subsample(factor)
            self._shot_img = img
            self.shot_lbl.configure(image=img, text="", height=0)
            self.shot_lbl.image = img
        except Exception as exc:  # noqa: BLE001
            self.shot_lbl.configure(text=f"preview unavailable: {exc}", height=8)

    # ---------- actions ----------
    def _submit_from_entry(self):
        goal = self.goal_entry.get().strip()
        if not goal:
            return
        self.goal_entry.delete(0, "end")
        self._submit_goal(goal)

    def _continue_from_entry(self):
        extra = self.goal_entry.get().strip()
        if extra:
            self.goal_entry.delete(0, "end")
        self._continue_goal(extra)

    def _post_task(self, path, body, label):
        def worker():
            try:
                data = json.loads(self._http("POST", path, body, timeout=300))
                task = data.get("task") or {}
                status = task.get("status", "unknown")
                result = task.get("result") or ""
                if status == "awaiting_approval":
                    reason = (task.get("pending") or {}).get("reason", "")
                    self.q.put(("result", (f"approval required: {reason}", "warn")))
                elif status == "completed":
                    self.q.put(("result", (f"completed: {str(result)[:500]}", "ok")))
                elif status == "stopped":
                    self.q.put(("result", (f"stopped: {str(result)[:300]}", "warn")))
                else:
                    self.q.put(("result", (f"{status}: {str(result)[:300]}", "err")))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("result", (f"{label} failed: {exc}", "err")))

        threading.Thread(target=worker, daemon=True).start()

    def _submit_goal(self, goal):
        self.status_pill.configure(text="RUNNING", fg=ACCENT)
        self.goal_lbl.configure(text=goal)
        self.steps_txt.configure(state="normal")
        self.steps_txt.delete("1.0", "end")
        self.steps_txt.insert("end", "Queued — planning next action…\n", "muted")
        self.steps_txt.configure(state="disabled")
        self._log(f"you > {goal}", "goal")
        self._post_task("/goal", {"goal": goal}, "goal")

    def _continue_goal(self, extra=""):
        prompt = extra or "Keep building and improving Chef OS."
        self._log(f"you > continue: {prompt}", "goal")
        body = {"goal": extra} if extra else {}
        self._post_task("/continue", body, "continue")

    def _approve(self, approval_id, approve):
        self._log(f"{'Approving' if approve else 'Rejecting'} {approval_id}", "muted")

        def worker():
            try:
                data = json.loads(self._http("POST", "/approve",
                                             {"approval_id": approval_id, "approve": approve},
                                             timeout=300))
                task = data.get("task") or {}
                level = "ok" if approve else "warn"
                self.q.put(("result", (f"{'approved' if approve else 'rejected'}: "
                                       f"{task.get('status', '?')} {str(task.get('result') or '')[:300]}", level)))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("result", (f"approval failed: {exc}", "err")))

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_autopilot(self):
        if self._autopilot_busy:
            return
        want = not self._autopilot
        self._autopilot_busy = True
        self.auto_btn.configure(text="AUTOPILOT  …")

        def worker():
            try:
                data = json.loads(self._http("POST", "/autopilot", {"enabled": want}, timeout=5))
                self.q.put(("autopilot", bool(data.get("autopilot"))))
                self.q.put(("result", (f"autopilot {'enabled' if data.get('autopilot') else 'disabled'}", "warn" if data.get("autopilot") else "ok")))
            except Exception as exc:  # noqa: BLE001
                self._autopilot_busy = False
                self.q.put(("result", (f"autopilot failed: {exc}", "err")))

        threading.Thread(target=worker, daemon=True).start()

    def _capture_now(self):
        self._log("refreshing screenshot…", "muted")
        self.last_shot_ts = 0.0

    def _open_terminal(self):
        try:
            subprocess.Popen(
                ["xterm", "-bg", "#0a0e17", "-fg", "#e8eefc", "-fa", "DejaVu Sans Mono",
                 "-fs", "10", "-title", "Chef Terminal"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self._log("opened terminal window", "muted")
        except Exception as exc:  # noqa: BLE001
            self._log(f"terminal failed: {exc}", "err")

    def _close(self):
        self.running = False
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main():
    root = tk.Tk()
    ChefUI(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
