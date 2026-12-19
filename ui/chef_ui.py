#!/usr/bin/python3
"""Chef OS desktop dashboard: system status, agent tasks, approvals, screenshot, goal chat."""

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

BG = "#0e1116"
PANEL = "#161b22"
PANEL_2 = "#1c2430"
BORDER = "#2a3441"
FG = "#e6edf3"
MUTED = "#7d899b"
ACCENT = "#58a6ff"
GREEN = "#3fb950"
YELLOW = "#d29922"
RED = "#f85149"
FONT = "DejaVu Sans"
MONO = "DejaVu Sans Mono"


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
        self._bg_lock = threading.Lock()

        root.title("Chef OS — Agent Console")
        root.configure(bg=BG)
        root.geometry("1040x680+40+36")
        root.minsize(900, 580)
        root.protocol("WM_DELETE_WINDOW", self._close)

        self._build()
        root.after(200, self._drain)
        self.poller = threading.Thread(target=self._poll_loop, name="chef-ui-poll", daemon=True)
        self.poller.start()

    # ---------- widgets ----------
    def _label(self, parent, text="", fg=FG, bg=BG, font=(FONT, 10), **kw):
        return tk.Label(parent, text=text, fg=fg, bg=bg, font=font, anchor="w", justify="left", **kw)

    def _panel(self, parent, title):
        outer = tk.Frame(parent, bg=BORDER, bd=0, highlightthickness=0)
        inner = tk.Frame(outer, bg=PANEL, bd=0)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        head = tk.Frame(inner, bg=PANEL)
        head.pack(fill="x", padx=10, pady=(8, 4))
        self._label(head, title, fg=ACCENT, bg=PANEL, font=(FONT, 9, "bold")).pack(side="left")
        return outer, inner, head

    def _build(self):
        # Header
        header = tk.Frame(self.root, bg=PANEL_2, height=54)
        header.pack(fill="x", side="top")
        header.pack_propagate(False)
        tk.Label(header, text="◈ CHEF OS", fg=FG, bg=PANEL_2, font=(FONT, 16, "bold")).pack(
            side="left", padx=16)
        self.header_sub = tk.Label(header, text="Linux Agentic Live", fg=MUTED, bg=PANEL_2,
                                   font=(FONT, 9))
        self.header_sub.pack(side="left", padx=4, pady=(6, 0))
        self.status_lbl = tk.Label(header, text="● CONNECTING", fg=YELLOW, bg=PANEL_2,
                                   font=(FONT, 10, "bold"))
        self.status_lbl.pack(side="right", padx=16)
        self.backend_lbl = tk.Label(header, text="backend: —", fg=MUTED, bg=PANEL_2,
                                    font=(MONO, 9))
        self.backend_lbl.pack(side="right", padx=8)

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=12, pady=10)
        body.grid_columnconfigure(0, weight=4, uniform="cols")
        body.grid_columnconfigure(1, weight=5, uniform="cols")
        body.grid_rowconfigure(0, weight=1)

        left = tk.Frame(body, bg=BG)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

        # Left: system stats
        sys_outer, sys_in, _ = self._panel(left, "SYSTEM")
        sys_outer.pack(fill="x", pady=(0, 8))
        self.cpu_lbl = self._label(sys_in, "CPU     —", bg=PANEL, font=(MONO, 10))
        self.cpu_lbl.pack(fill="x", padx=12, pady=1)
        self.mem_lbl = self._label(sys_in, "RAM     —", bg=PANEL, font=(MONO, 10))
        self.mem_lbl.pack(fill="x", padx=12, pady=1)
        self.up_lbl = self._label(sys_in, "UPTIME  —", bg=PANEL, font=(MONO, 10))
        self.up_lbl.pack(fill="x", padx=12, pady=1)
        self.load_lbl = self._label(sys_in, "LOAD    —", bg=PANEL, font=(MONO, 10))
        self.load_lbl.pack(fill="x", padx=12, pady=(1, 10))

        # Left: agent task
        task_outer, task_in, _ = self._panel(left, "AGENT TASK")
        task_outer.pack(fill="x", pady=(0, 8))
        self.goal_lbl = self._label(task_in, "No task running. Enter a goal below.", bg=PANEL,
                                    wraplength=380, font=(FONT, 10))
        self.goal_lbl.pack(fill="x", padx=12, pady=(0, 2))
        self.task_status_lbl = self._label(task_in, "idle", fg=MUTED, bg=PANEL, font=(MONO, 9))
        self.task_status_lbl.pack(fill="x", padx=12, pady=(0, 4))
        self.steps_txt = tk.Text(task_in, height=7, bg=PANEL_2, fg=FG, insertbackground=FG,
                                 relief="flat", font=(MONO, 8), wrap="word", bd=0,
                                 highlightthickness=0, padx=8, pady=6)
        self.steps_txt.pack(fill="x", padx=10, pady=(0, 10))
        self.steps_txt.configure(state="disabled")

        # Left: approvals
        self.appr_outer, self.appr_in, _ = self._panel(left, "PENDING APPROVALS")
        self.appr_outer.pack(fill="x", pady=(0, 8))
        self.appr_body = tk.Frame(self.appr_in, bg=PANEL)
        self.appr_body.pack(fill="x", padx=10, pady=(0, 8))
        self._render_approvals([])

        # Left: quick actions
        act_outer, act_in, _ = self._panel(left, "QUICK ACTIONS")
        act_outer.pack(fill="x")
        btns = tk.Frame(act_in, bg=PANEL)
        btns.pack(fill="x", padx=10, pady=(0, 10))
        for text, cmd in (
            ("Terminal", self._open_terminal),
            ("Capture", self._capture_now),
            ("Status", lambda: self._submit_goal("Report system status with CPU, memory and uptime.")),
            ("Screenshot", lambda: self._submit_goal("Take a screenshot of the screen.")),
        ):
            tk.Button(btns, text=text, command=cmd, bg=PANEL_2, fg=FG, activebackground=BORDER,
                      activeforeground=FG, relief="flat", bd=0, font=(FONT, 9),
                      padx=10, pady=4, highlightthickness=0).pack(side="left", padx=(0, 6))

        # Right: screenshot
        shot_outer, shot_in, shot_head = self._panel(right, "LAST SCREENSHOT")
        shot_outer.pack(fill="x", pady=(0, 8))
        self.shot_meta = self._label(shot_head, "", fg=MUTED, bg=PANEL, font=(MONO, 8))
        self.shot_meta.pack(side="right")
        self.shot_lbl = tk.Label(shot_in, text="capturing…", fg=MUTED, bg=BG,
                                 font=(FONT, 9), height=10)
        self.shot_lbl.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        # Right: goal input
        goal_outer, goal_in, _ = self._panel(right, "GOAL / CHAT")
        goal_outer.pack(fill="x", pady=(0, 8))
        row = tk.Frame(goal_in, bg=PANEL)
        row.pack(fill="x", padx=10, pady=(0, 4))
        self.goal_entry = tk.Entry(row, bg=PANEL_2, fg=FG, insertbackground=FG, relief="flat",
                                   font=(FONT, 10), highlightthickness=1,
                                   highlightbackground=BORDER, highlightcolor=ACCENT)
        self.goal_entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))
        self.goal_entry.bind("<Return>", lambda _e: self._submit_from_entry())
        tk.Button(row, text="Run", command=self._submit_from_entry, bg=ACCENT, fg="#0b1220",
                  activebackground="#79b8ff", activeforeground="#0b1220", relief="flat", bd=0,
                  font=(FONT, 10, "bold"), padx=16, pady=5, highlightthickness=0).pack(side="right")
        self._label(goal_in, 'Examples: "open terminal" · "take a screenshot" · "run df -h"',
                    fg=MUTED, bg=PANEL, font=(FONT, 8)).pack(fill="x", padx=12, pady=(0, 8))

        # Right: output log
        out_outer, out_in, out_head = self._panel(right, "OUTPUT")
        out_outer.pack(fill="both", expand=True)
        self.out_txt = tk.Text(out_in, height=8, bg=PANEL, fg=FG, insertbackground=FG,
                               relief="flat", font=(MONO, 9), wrap="word", bd=0,
                               highlightthickness=0, padx=10, pady=6)
        self.out_txt.pack(fill="both", expand=True, padx=2, pady=(0, 8))
        self.out_txt.tag_configure("goal", foreground=ACCENT)
        self.out_txt.tag_configure("err", foreground=RED)
        self.out_txt.tag_configure("ok", foreground=GREEN)
        self.out_txt.tag_configure("muted", foreground=MUTED)
        self.out_txt.configure(state="disabled")
        self._log("Chef OS ready. Agent console connected to " + BASE_URL, "muted")

    # ---------- helpers ----------
    def _log(self, text, tag=None):
        self.out_txt.configure(state="normal")
        stamp = time.strftime("%H:%M:%S")
        self.out_txt.insert("end", f"[{stamp}] {text}\n", tag or ())
        self.out_txt.see("end")
        self.out_txt.configure(state="disabled")

    def _http(self, method, path, body=None, timeout=6):
        headers = {"Authorization": "Bearer " + self.token}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(BASE_URL + path, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def _set_online(self, online, detail=""):
        if online == self._online:
            return
        self._online = online
        if online:
            self.status_lbl.configure(text="● AGENT ONLINE", fg=GREEN)
        else:
            self.status_lbl.configure(text="● AGENT OFFLINE", fg=RED)
        if detail:
            self._log(detail, "muted")

    # ---------- polling ----------
    def _poll_loop(self):
        while self.running:
            try:
                state = json.loads(self._http("GET", "/state", timeout=2).decode("utf-8"))
                self.q.put(("state", state))
                self._set_online_q(True)
            except Exception:  # noqa: BLE001
                self._set_online_q(False)
            now = time.time()
            if self.running and now - self.last_shot_ts > 4.0:
                self.last_shot_ts = now
                try:
                    png = self._http("GET", "/screenshot", timeout=4)
                    self.q.put(("shot", png))
                except Exception:  # noqa: BLE001
                    pass
            for _ in range(10):
                if not self.running:
                    break
                time.sleep(0.1)

    def _set_online_q(self, online):
        self.q.put(("online", online))

    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "state":
                    self._apply_state(payload)
                elif kind == "shot":
                    self._apply_shot(payload)
                elif kind == "online":
                    self._set_online(payload)
                elif kind == "log":
                    self._log(*payload)
                elif kind == "result":
                    text, ok = payload
                    self._log(text, "ok" if ok else "err")
        except queue.Empty:
            pass
        if self.running:
            self.root.after(150, self._drain)

    def _apply_state(self, state):
        sysinfo = state.get("system") or {}
        self.cpu_lbl.configure(text=f"CPU     {sysinfo.get('cpu_percent', 0):5.1f}%  ·  {sysinfo.get('process_count', 0)} processes")
        self.mem_lbl.configure(
            text=f"RAM     {sysinfo.get('mem_percent', 0):5.1f}%  ·  {sysinfo.get('mem_used_mb', 0):.0f}/{sysinfo.get('mem_total_mb', 0):.0f} MB")
        up = int(sysinfo.get("uptime_seconds", 0) or 0)
        self.up_lbl.configure(text=f"UPTIME  {up // 3600:02d}:{(up % 3600) // 60:02d}:{up % 60:02d}")
        self.load_lbl.configure(text="LOAD    " + "  ".join(str(x) for x in (sysinfo.get("loadavg") or [])[:3]))

        backend = state.get("backend") or {}
        self.backend_lbl.configure(text=f"backend: {backend.get('name', '—')} · {backend.get('model') or 'deterministic'}")

        task = state.get("last_task")
        if task:
            self.goal_lbl.configure(text=task.get("goal", ""))
            status = str(task.get("status", ""))
            color = {"completed": GREEN, "running": ACCENT, "awaiting_approval": YELLOW,
                     "failed": RED, "blocked": RED, "stopped": YELLOW}.get(status, MUTED)
            self.task_status_lbl.configure(
                text=f"{status}  ·  id {task.get('id', '')}  ·  {task.get('steps_count', 0)} steps", fg=color)
            lines = []
            for st in (task.get("steps") or [])[-8:]:
                res = st.get("result") or {}
                mark = "✓" if res.get("ok") else "✗"
                arg = ""
                if st.get("tool") == "run_shell":
                    arg = " " + str((st.get("args") or {}).get("cmd", ""))[:70]
                elif st.get("tool") == "input_keyboard":
                    arg = " " + str((st.get("args") or {}).get("text") or (st.get("args") or {}).get("keys") or "")[:40]
                elif st.get("tool") == "input_mouse":
                    a = st.get("args") or {}
                    arg = f" ({a.get('x')},{a.get('y')}) {a.get('action', 'move')}"
                lines.append(f"{mark} {st.get('tool')}{arg}")
            if status == "completed" and task.get("result"):
                lines.append("")
                lines.append(str(task["result"])[:600])
            elif status in ("failed", "blocked", "stopped") and task.get("result"):
                lines.append("")
                lines.append(str(task["result"])[:400])
            self.steps_txt.configure(state="normal")
            self.steps_txt.delete("1.0", "end")
            self.steps_txt.insert("end", "\n".join(lines) if lines else "(no steps yet)")
            self.steps_txt.configure(state="disabled")
        else:
            self.goal_lbl.configure(text="No task running. Enter a goal below.")
            self.task_status_lbl.configure(text="idle", fg=MUTED)
            self.steps_txt.configure(state="normal")
            self.steps_txt.delete("1.0", "end")
            self.steps_txt.configure(state="disabled")

        pending = state.get("pending_approvals") or []
        sig = json.dumps(pending, sort_keys=True)
        if sig != self._approval_sig:
            self._approval_sig = sig
            self._render_approvals(pending)

        shot = state.get("last_screenshot") or {}
        if shot.get("width"):
            self.shot_meta.configure(
                text=f"{shot.get('width')}x{shot.get('height')} · {shot.get('size', 0) // 1024} KB · "
                     f"{'non-blank' if shot.get('non_blank') else 'blank'}"[:48])

    def _render_approvals(self, pending):
        for child in self.appr_body.winfo_children():
            child.destroy()
        if not pending:
            self._label(self.appr_body, "None — safe actions run without approval.", fg=MUTED,
                        bg=PANEL, font=(FONT, 9)).pack(anchor="w")
            return
        for p in pending[:2]:
            box = tk.Frame(self.appr_body, bg=PANEL_2)
            box.pack(fill="x", pady=3)
            tool = p.get("tool", "?")
            args = json.dumps(p.get("args") or {})[:160]
            self._label(box, f"⚠ {tool}  {args}", fg=YELLOW, bg=PANEL_2,
                        font=(MONO, 8), wraplength=360).pack(anchor="w", padx=8, pady=(6, 0))
            self._label(box, p.get("reason", ""), fg=FG, bg=PANEL_2,
                        font=(FONT, 9)).pack(anchor="w", padx=8)
            btns = tk.Frame(box, bg=PANEL_2)
            btns.pack(anchor="w", padx=8, pady=6)
            aid = p.get("approval_id", "")
            tk.Button(btns, text="Approve", command=lambda a=aid: self._approve(a, True),
                      bg=GREEN, fg="#0b1220", relief="flat", bd=0, font=(FONT, 9, "bold"),
                      padx=12, pady=3, highlightthickness=0).pack(side="left", padx=(0, 6))
            tk.Button(btns, text="Reject", command=lambda a=aid: self._approve(a, False),
                      bg=PANEL, fg=RED, relief="flat", bd=0, font=(FONT, 9),
                      padx=12, pady=3, highlightthickness=0).pack(side="left")

    def _apply_shot(self, png):
        try:
            img = tk.PhotoImage(data=base64.b64encode(png).decode("ascii"))
            factor = max(1, (img.width() + 519) // 520)
            if factor > 1:
                img = img.subsample(factor)
            self._shot_img = img
            self.shot_lbl.configure(image=img, text="", height=0)
            self.shot_lbl.image = img
        except Exception as exc:  # noqa: BLE001
            self.shot_lbl.configure(text=f"screenshot preview failed: {exc}")

    # ---------- actions ----------
    def _submit_from_entry(self):
        goal = self.goal_entry.get().strip()
        if not goal:
            return
        self.goal_entry.delete(0, "end")
        self._submit_goal(goal)

    def _submit_goal(self, goal):
        self._log(f"> {goal}", "goal")

        def worker():
            try:
                data = json.loads(self._http("POST", "/goal", {"goal": goal}, timeout=60))
                task = data.get("task") or {}
                status = task.get("status", "unknown")
                result = task.get("result") or ""
                if status == "awaiting_approval":
                    self.q.put(("result", (f"approval required: {task.get('pending', {}).get('reason', '')}", True)))
                elif status == "completed":
                    self.q.put(("result", (f"completed: {result}", True)))
                else:
                    self.q.put(("result", (f"{status}: {result}", False)))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("result", (f"goal failed: {exc}", False)))

        threading.Thread(target=worker, daemon=True).start()

    def _approve(self, approval_id, approve):
        self._log(f"{'Approving' if approve else 'Rejecting'} {approval_id}", "muted")

        def worker():
            try:
                data = json.loads(self._http("POST", "/approve",
                                             {"approval_id": approval_id, "approve": approve}, timeout=60))
                task = data.get("task") or {}
                self.q.put(("result", (f"{'approved' if approve else 'rejected'}: {task.get('status')} "
                                       f"{task.get('result') or ''}", bool(data.get("ok")))))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("result", (f"approval failed: {exc}", False)))

        threading.Thread(target=worker, daemon=True).start()

    def _capture_now(self):
        self.last_shot_ts = 0.0

    def _open_terminal(self):
        try:
            subprocess.Popen(
                ["xterm", "-bg", "#0d1117", "-fg", "#e6edf3", "-fa", "DejaVu Sans Mono",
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
