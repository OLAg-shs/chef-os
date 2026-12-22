#!/usr/bin/python3
"""Chef OS Command Center — charcoal/cream/pink Tkinter dashboard for chef-agentd."""

import base64
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import tkinter as tk

BASE_URL = os.environ.get("CHEF_AGENT_URL", "http://127.0.0.1:8787").rstrip("/")
TOKEN_FILE = os.environ.get("CHEF_AGENT_TOKEN_FILE", "/run/chef/agent.token")

# Chef OS charcoal / cream / pink palette
BG = "#17171a"
BG_DEEP = "#111113"
PANEL = "#1f1f23"
PANEL_2 = "#28282d"
PANEL_3 = "#34343a"
BORDER = "#3a3a41"
BORDER_HI = "#c2678c"
FG = "#efe6cf"
MUTED = "#b9a9a4"
DIM = "#827c80"
ACCENT = "#d58aa8"
CYAN = "#b9c9c6"
PURPLE = "#d98cae"
GREEN = "#a9c9a1"
YELLOW = "#e3c98a"
ORANGE = "#d9a878"
RED = "#e07a8c"
PINK = "#d58aa8"
INK = "#141416"
CREAM = "#efe6cf"
PINK_DK = "#c2678c"
FONT = "DejaVu Sans"
MONO = "JetBrainsMono Nerd Font"
PLACEHOLDER = "Ask anything, or tell me what to do…"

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
        root.geometry("1220x704+30+62")
        root.minsize(1040, 620)
        root.protocol("WM_DELETE_WINDOW", self._close)
        self._dock_ids = _find_dock_windows()
        for wid in self._dock_ids:
            _xdo("windowunmap", wid)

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
        self._label(brand, "Agentic Linux · Ink & Rose", fg=MUTED, bg=BG_DEEP,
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
        self._button(inner, "Run", self._submit_from_entry, bg=PINK_DK, fg=CREAM,
                     hover=ACCENT, font=(FONT, 9, "bold"), padx=16, pady=7).pack(side="right")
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
            self.auto_btn.configure(text="AUTOPILOT  ON", bg="#3b3224", fg=YELLOW)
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
            box = tk.Frame(self.appr_body, bg=PANEL_2, highlightbackground="#5c4a36",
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
                         bg=GREEN, fg=INK, hover="#c2dbba",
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
                ["xterm", "-title", "Chef Terminal", "-bg", "#17171a", "-fg", "#efe6cf",
                 "-fa", "JetBrainsMono Nerd Font", "-fs", "10", "-b", "8", "-bw", "1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self._log("opened terminal window", "muted")
        except Exception as exc:  # noqa: BLE001
            self._log(f"terminal failed: {exc}", "err")

    def _close(self):
        self.running = False
        for wid in getattr(self, "_dock_ids", []):
            _xdo("windowmap", wid)
            _xdo("windowraise", wid)
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def _api_json(method, path, body=None, timeout=10):
    headers = {}
    token = read_token()
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE_URL + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            raise RuntimeError(f"HTTP {exc.code}")


class ChefDock:
    """Floating charcoal/cream/pink AI omnibar that sits above the desktop."""

    WIDTH = 760

    def __init__(self, root):
        self.root = root
        self.root.title("Chef OS · AI")
        # Openbox manages this borderless dock (applications rule): clicking it
        # focuses it normally, and it never grabs focus on startup.
        self.root.configure(bg="#c2678c")
        try:
            self.root.attributes("-topmost", True)
            self.root.attributes("-alpha", 0.96)
        except tk.TclError:
            pass
        self.q = queue.Queue()
        self.running = True
        self.busy = False
        self._placeholder = False
        self._build()
        self._layout()
        self._show_placeholder()
        self._start_health()
        self._drain()

    def _label(self, parent, text="", fg=MUTED, bg="#1f1f23", font=(MONO, 9), **kw):
        return tk.Label(parent, text=text, fg=fg, bg=bg, font=font, **kw)

    def _button(self, parent, text, command, bg=PANEL_2, fg=FG, hover=PANEL_3,
                font=(MONO, 8, "bold"), padx=10, pady=5):
        b = tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                      activebackground=hover, activeforeground=FG, relief="flat", bd=0,
                      font=font, padx=padx, pady=pady, highlightthickness=0,
                      cursor="hand2", takefocus=0)
        return b

    def _build(self):
        shell = tk.Frame(self.root, bg="#c2678c")
        shell.pack(fill="both", expand=True)
        inner = tk.Frame(shell, bg="#1f1f23")
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        self.inner = inner

        row = tk.Frame(inner, bg="#1f1f23", height=56)
        row.pack(fill="x")
        row.pack_propagate(False)

        orb = tk.Canvas(row, width=38, height=38, bg="#1f1f23", highlightthickness=0, bd=0)
        orb.pack(side="left", padx=(12, 8), pady=9)
        orb.create_oval(2, 2, 36, 36, fill="#28282d", outline="#d58aa8", width=1)
        orb.create_oval(7, 7, 31, 31, fill="#3a2f38", outline="#d98cae")
        orb.create_oval(11, 11, 27, 27, fill="#c2678c", outline="")
        orb.create_text(19, 19, text="✦", fill="#efe6cf", font=(MONO, 13, "bold"))
        orb.bind("<Button-1>", lambda _e: self._open_center())

        brand = tk.Frame(row, bg="#1f1f23")
        brand.pack(side="left", padx=(0, 10))
        self._label(brand, "CHEF AI", fg=CREAM, bg="#1f1f23",
                    font=(MONO, 10, "bold")).pack(anchor="w")
        self._label(brand, "local · root", fg=DIM, bg="#1f1f23",
                    font=(MONO, 7)).pack(anchor="w")

        tk.Frame(row, bg="#3a3a41", width=1, height=26).pack(side="left", padx=(0, 10), pady=15)

        self.entry = tk.Entry(row, bg="#1f1f23", fg=CREAM, insertbackground="#d58aa8",
                              relief="flat", bd=0, highlightthickness=0, font=(MONO, 10),
                              selectbackground="#c2678c", selectforeground="#efe6cf")
        self.entry.pack(side="left", fill="x", expand=True, padx=(0, 8), pady=13)
        self.entry.bind("<Return>", lambda _e: self._submit())
        self.entry.bind("<KP_Enter>", lambda _e: self._submit())
        self.entry.bind("<KeyPress>", self._on_key, add="+")
        self.entry.bind("<Button-1>", self._on_click, add="+")
        self.entry.bind("<FocusOut>", self._on_focus_out)
        self.root.bind("<Button-1>", self._on_dock_click, add="+")
        self.root.bind("<FocusIn>", self._on_focus_in, add="+")

        self.dot = self._label(row, "●", fg=YELLOW, bg="#1f1f23", font=(MONO, 9))
        self.dot.pack(side="left", padx=(0, 4))
        self.mode_lbl = self._label(row, "connecting", fg=DIM, bg="#1f1f23", font=(MONO, 8))
        self.mode_lbl.pack(side="left", padx=(0, 8))

        self.center_btn = self._button(row, "Center", self._open_center, bg="#28282d",
                                       fg=MUTED, hover="#34343a", padx=9, pady=5)
        self.center_btn.pack(side="right", padx=(4, 10), pady=12)
        self.send_btn = self._button(row, "Send →", self._submit, bg="#c2678c",
                                     fg=CREAM, hover="#d58aa8", padx=12, pady=5)
        self.send_btn.pack(side="right", padx=(0, 4), pady=12)

        self.panel = tk.Frame(inner, bg="#17171a")
        tk.Frame(self.panel, bg="#3a3a41", height=1).pack(fill="x")
        head = tk.Frame(self.panel, bg="#17171a")
        head.pack(fill="x", padx=14, pady=(9, 2))
        self.resp_status = self._label(head, "THINKING", fg=ACCENT, bg="#17171a",
                                       font=(MONO, 8, "bold"))
        self.resp_status.pack(side="left")
        self.resp_meta = self._label(head, "", fg=DIM, bg="#17171a", font=(MONO, 8))
        self.resp_meta.pack(side="left", padx=(8, 0))
        closer = self._label(head, "✕", fg=DIM, bg="#17171a", font=(MONO, 9), cursor="hand2")
        closer.pack(side="right")
        closer.bind("<Button-1>", lambda _e: self._collapse())

        body = tk.Frame(self.panel, bg="#17171a")
        body.pack(fill="both", expand=True, padx=(12, 6), pady=(4, 2))
        self.resp_txt = tk.Text(body, height=6, bg="#17171a", fg=CREAM, insertbackground=FG,
                                font=(MONO, 9), wrap="word", relief="flat", bd=0,
                                highlightthickness=0, padx=4, pady=2, spacing1=1, spacing3=2,
                                selectbackground="#c2678c", selectforeground="#efe6cf")
        self.resp_txt.pack(side="left", fill="both", expand=True)
        scroll = tk.Scrollbar(body, command=self.resp_txt.yview, orient="vertical", width=8,
                              bg="#28282d", troughcolor="#17171a", activebackground="#c2678c",
                              relief="flat", bd=0, highlightthickness=0)
        scroll.pack(side="right", fill="y")
        self.resp_txt.configure(yscrollcommand=scroll.set, state="disabled")

        foot = tk.Frame(self.panel, bg="#17171a")
        foot.pack(fill="x", padx=14, pady=(0, 9))
        self.resp_foot = self._label(foot, "", fg=DIM, bg="#17171a", font=(MONO, 7))
        self.resp_foot.pack(side="left")
        self._button(foot, "Open Command Center →", self._open_center, bg="#28282d",
                     fg=MUTED, hover="#34343a", font=(MONO, 7, "bold"),
                     padx=8, pady=3).pack(side="right")
        self._approval_id = None
        self.appr_frame = tk.Frame(foot, bg="#17171a")
        self._button(self.appr_frame, "Approve ✓", lambda: self._respond_approval(True),
                     bg="#2d4a33", fg=CREAM, hover="#3a6042", font=(MONO, 7, "bold"),
                     padx=8, pady=3).pack(side="left", padx=(0, 4))
        self._button(self.appr_frame, "Reject ✕", lambda: self._respond_approval(False),
                     bg="#4a2d33", fg=CREAM, hover="#603a42", font=(MONO, 7, "bold"),
                     padx=8, pady=3).pack(side="left")

    # ---------- placeholder / focus ----------
    def _show_placeholder(self):
        if not self.entry.get():
            self.entry.insert(0, PLACEHOLDER)
            self.entry.configure(fg=MUTED)
            self._placeholder = True

    def _clear_placeholder(self):
        if self._placeholder:
            self.entry.delete(0, "end")
            self.entry.configure(fg=FG)
            self._placeholder = False

    def _on_key(self, _event):
        if self._placeholder:
            self._clear_placeholder()

    def _on_click(self, _event):
        if self._placeholder:
            self._clear_placeholder()

    def _on_focus_out(self, _event):
        self.root.after(80, self._maybe_placeholder)

    def _maybe_placeholder(self):
        try:
            if not self.entry.get().strip():
                self.entry.delete(0, "end")
                self._show_placeholder()
        except tk.TclError:
            pass

    def _on_dock_click(self, _event=None):
        self._clear_placeholder()
        try:
            self.entry.focus_set()
        except tk.TclError:
            pass

    def _on_focus_in(self, event):
        if event.widget is self.entry:
            return
        try:
            self.entry.focus_set()
        except tk.TclError:
            pass

    # ---------- layout ----------
    def _layout(self):
        self.root.update_idletasks()
        w = self.WIDTH
        h = max(58, self.root.winfo_reqheight())
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(8, sh - h - 24)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _show_panel(self):
        if not self.panel.winfo_ismapped():
            self.panel.pack(fill="x")
        self._layout()

    def _collapse(self):
        if self.panel.winfo_ismapped():
            self.panel.pack_forget()
            self._layout()

    # ---------- actions ----------
    def _submit(self):
        if self.busy:
            return
        goal = self.entry.get().strip()
        if not goal or self._placeholder or goal == PLACEHOLDER:
            return
        self.busy = True
        self._approval_id = None
        try:
            self.appr_frame.pack_forget()
        except (AttributeError, tk.TclError):
            pass
        self.send_btn.configure(text="…", state="disabled")
        self._set_panel("THINKING", "local model", "Working on it…", ACCENT, "0 steps")
        self._show_panel()
        threading.Thread(target=self._goal_worker, args=(goal,), daemon=True).start()

    def _goal_worker(self, goal):
        try:
            data = _api_json("POST", "/goal", {"goal": goal}, timeout=300)
            self.q.put(("result", data))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("result", {"ok": False, "error": str(exc)}))

    def _set_panel(self, status, meta, text, color, foot=""):
        self.resp_status.configure(text=status, fg=color)
        self.resp_meta.configure(text=meta)
        self.resp_foot.configure(text=foot)
        self.resp_txt.configure(state="normal")
        self.resp_txt.delete("1.0", "end")
        self.resp_txt.insert("1.0", text)
        self.resp_txt.configure(state="disabled")

    def _show_result(self, data):
        self.busy = False
        self.send_btn.configure(text="Send →", state="normal")
        task = (data.get("task") or {}) if isinstance(data, dict) else {}
        if not task:
            err = (data or {}).get("error") or "request failed"
            self._set_panel("FAILED", "agent", str(err), RED, "no task")
            self._show_panel()
            return
        status = str(task.get("status") or "failed")
        result = str(task.get("result") or "").strip()
        steps = task.get("steps") or []
        tools = []
        for st in steps[-4:]:
            name = str(st.get("tool") or "?")
            ok = bool((st.get("result") or {}).get("ok"))
            tools.append(name + ("" if ok else " ✗"))
        meta = f"{len(steps)} step" + ("" if len(steps) == 1 else "s")
        if tools:
            meta += " · " + ", ".join(tools)
        pending = task.get("pending") or {}
        self._approval_id = pending.get("approval_id") if status == "awaiting_approval" else None
        if status == "completed":
            label, color = "DONE", GREEN
        elif status == "awaiting_approval":
            label, color = "APPROVAL NEEDED", YELLOW
            if pending:
                reason = str(pending.get("reason") or "needs approval")
                args = json.dumps(pending.get("args") or {})
                result = (f"Approve this action?\n{pending.get('tool')} {args}\nReason: {reason}\n"
                          "Use Approve or Reject below.")
            elif not result:
                result = "This action needs your approval. Open Command Center to approve or reject it."
        elif status == "blocked":
            label, color = "BLOCKED", RED
        elif status == "stopped":
            label, color = "STOPPED", ORANGE
        else:
            label, color = status.upper(), RED
        if not result:
            result = "(no output)"
        self._set_panel(label, meta, result[:4000], color, meta)
        try:
            if self._approval_id:
                if not self.appr_frame.winfo_ismapped():
                    self.appr_frame.pack(side="right", padx=(0, 6))
            else:
                self.appr_frame.pack_forget()
        except tk.TclError:
            pass
        self._show_panel()
        self.entry.delete(0, "end")
        self._placeholder = False
        self._show_placeholder()

    def _respond_approval(self, approve):
        aid = self._approval_id
        if not aid or self.busy:
            return
        self.busy = True
        self._approval_id = None
        try:
            self.appr_frame.pack_forget()
        except tk.TclError:
            pass
        self.send_btn.configure(text="…", state="disabled")
        self.resp_status.configure(text="APPROVING" if approve else "REJECTING", fg=ACCENT)
        self.resp_meta.configure(text=str(aid))

        def worker():
            try:
                data = _api_json("POST", "/approve",
                                 {"approval_id": aid, "approve": approve}, timeout=300)
                self.q.put(("result", data))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("result", {"ok": False, "error": str(exc)}))

        threading.Thread(target=worker, daemon=True).start()

    def _open_center(self):
        cmd = (["/usr/local/bin/chef-ui", "--center"]
               if os.path.exists("/usr/local/bin/chef-ui")
               else [sys.executable, os.path.abspath(__file__), "--center"])
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except Exception:  # noqa: BLE001
            pass

    # ---------- health / queue ----------
    def _apply_health(self, info):
        ok = bool(info.get("ok"))
        mode = str(info.get("mode") or "offline")
        if ok and mode == "local":
            self.dot.configure(fg=GREEN)
            self.mode_lbl.configure(text="local", fg=MUTED)
        elif ok:
            self.dot.configure(fg=YELLOW)
            self.mode_lbl.configure(text=mode, fg=MUTED)
        else:
            self.dot.configure(fg=RED)
            self.mode_lbl.configure(text="offline", fg=RED)

    def _apply_progress(self, info):
        if not self.busy:
            return
        if str(info.get("status") or "") != "running":
            return
        steps = int(info.get("steps") or 0)
        mode = str(info.get("backend") or "local")
        meta = f"{mode} · {steps} step" + ("" if steps == 1 else "s")
        try:
            self.resp_meta.configure(text=meta)
            self.resp_foot.configure(text=meta)
        except tk.TclError:
            pass

    def _start_health(self):
        def worker():
            while self.running:
                try:
                    h = _api_json("GET", "/health", timeout=2)
                    b = h.get("backend") or {}
                    self.q.put(("health", {
                        "ok": bool(h.get("ok")),
                        "mode": b.get("mode") or "offline",
                    }))
                except Exception:  # noqa: BLE001
                    self.q.put(("health", {"ok": False}))
                if self.busy:
                    try:
                        st = _api_json("GET", "/state", timeout=2)
                        tasks = st.get("active_tasks") or []
                        task = tasks[0] if tasks else (st.get("last_task") or {})
                        self.q.put(("progress", {
                            "status": task.get("status") or "",
                            "steps": len(task.get("steps") or []),
                            "backend": (st.get("backend") or {}).get("mode") or "offline",
                        }))
                    except Exception:  # noqa: BLE001
                        pass
                for _ in range(5):
                    if not self.running:
                        break
                    time.sleep(0.2)
        threading.Thread(target=worker, name="chef-dock-health", daemon=True).start()

    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "result":
                    self._show_result(payload)
                elif kind == "health":
                    self._apply_health(payload)
                elif kind == "progress":
                    self._apply_progress(payload)
        except queue.Empty:
            pass
        if self.running:
            try:
                self.root.after(120, self._drain)
            except tk.TclError:
                pass


def _xdo(*args):
    try:
        subprocess.run(["xdotool", *[str(a) for a in args]], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    except Exception:  # noqa: BLE001
        pass


def _find_dock_windows():
    try:
        return subprocess.run(["xdotool", "search", "--class", "ChefAI"], capture_output=True,
                              text=True, timeout=2).stdout.split()
    except Exception:  # noqa: BLE001
        return []


def _focus_dock():
    for query in (["search", "--class", "ChefAI"], ["search", "--name", "Chef OS"]):
        try:
            out = subprocess.run(["xdotool", *query], capture_output=True, text=True,
                                 timeout=3).stdout.split()
        except Exception:  # noqa: BLE001
            out = []
        if out:
            subprocess.run(["xdotool", "windowraise", out[0]], check=False)
            subprocess.run(["xdotool", "windowfocus", out[0]], check=False)
            return 0
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception:  # noqa: BLE001
        pass
    return 0


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "--focus":
        return _focus_dock()
    if mode == "--center":
        root = tk.Tk(className="ChefCenter")
        ChefUI(root)
        root.mainloop()
        return 0
    root = tk.Tk(className="ChefAI")
    ChefDock(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
