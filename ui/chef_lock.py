#!/usr/bin/python3
"""Chef OS lock screen — charcoal/cream/pink full-screen clock overlay (Tkinter).

Start it with Super+L or from the desktop Session menu. Any key press or
mouse click returns to the desktop. The live session auto-logs in as root
without a password, so this screen is a visual privacy cover for the
desktop, not an authentication prompt.
"""

import os
import random
import sys
import time

import tkinter as tk
import tkinter.font as tkfont

# Chef OS charcoal / cream / pink palette
BG_DEEP = "#111113"
MOON = "#19191d"
MOON_EDGE = "#26262c"
PANEL = "#1f1f23"
BORDER = "#4a4a52"
FG = "#efe6cf"
MUTED = "#b9a9a4"
DIM = "#827c80"
ACCENT = "#d58aa8"
PINK = "#c2678c"

PID_FILE = os.environ.get("CHEF_LOCK_PID_FILE", "/run/chef/chef-lock.pid")
IGNORE_INPUT_SECONDS = 0.35


def _other_instance_running():
    try:
        with open(PID_FILE, "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return False
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _write_pid():
    try:
        with open(PID_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()) + "\n")
    except OSError:
        pass


def _remove_pid():
    try:
        with open(PID_FILE, "r", encoding="utf-8") as fh:
            if fh.read().strip() != str(os.getpid()):
                return
        os.unlink(PID_FILE)
    except OSError:
        pass


def _pick_font(root, wanted, fallback):
    try:
        families = set(tkfont.families(root))
    except tk.TclError:
        return fallback
    for name in wanted:
        if name in families:
            return name
    return fallback


class ChefLock:
    def __init__(self, root):
        self.root = root
        self.started = time.time()
        self._unlocked = False
        self._clock_id = None
        self._date_id = None
        self._shown_minute = None

        root.title("Chef OS · Lock Screen")
        root.configure(bg=BG_DEEP)
        # Borderless override-redirect window sized to the whole screen: it
        # covers panels and windows even before a window manager reacts to
        # the fullscreen hint, and it also works under a bare X server.
        try:
            root.overrideredirect(True)
        except tk.TclError:
            pass
        sw = max(320, root.winfo_screenwidth())
        sh = max(240, root.winfo_screenheight())
        root.geometry(f"{sw}x{sh}+0+0")

        try:
            root.configure(cursor="none")
        except tk.TclError:
            pass

        self.mono = _pick_font(
            root, ("JetBrainsMono Nerd Font", "DejaVu Sans Mono", "Liberation Mono"),
            "TkFixedFont")
        self.sans = _pick_font(
            root, ("DejaVu Sans", "Liberation Sans", "Noto Sans"), "TkDefaultFont")

        self.canvas = tk.Canvas(root, bg=BG_DEEP, highlightthickness=0, bd=0,
                                takefocus=1)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self._draw)

        root.bind("<KeyPress>", self._maybe_unlock)
        root.bind("<ButtonPress>", self._maybe_unlock)
        root.bind("<Motion>", self._maybe_unlock)
        root.protocol("WM_DELETE_WINDOW", self._unlock)
        root.after(120, self._focus)
        self._tick()

    # ---------- drawing ----------
    def _draw(self, _event=None):
        c = self.canvas
        w = max(320, c.winfo_width())
        h = max(240, c.winfo_height())
        c.delete("all")

        c.create_rectangle(0, 0, w, h, fill=BG_DEEP, width=0)

        # Faint star field, deterministic so the screen does not flicker.
        rng = random.Random(11)
        for _ in range(80):
            x = rng.randrange(0, w)
            y = rng.randrange(0, h)
            r = rng.choice((1, 1, 1, 2))
            color = rng.choice(("#2b2b31", "#33333a", "#3a2f38", "#2b2b31"))
            c.create_oval(x - r, y - r, x + r, y + r, fill=color, outline="")

        # Charcoal moon disc behind the clock.
        cx = w // 2
        cy = int(h * 0.40)
        radius = int(min(w, h) * 0.235)
        c.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                      fill=MOON, outline=MOON_EDGE, width=2)
        inner = int(radius * 0.92)
        c.create_oval(cx - inner, cy - inner, cx + inner, cy + inner,
                      fill="", outline="#1f1f24", width=1)

        # Brand, top left.
        bx, by = 44, 44
        c.create_oval(bx, by, bx + 26, by + 26, fill=PANEL, outline=ACCENT, width=2)
        c.create_oval(bx + 7, by + 7, bx + 19, by + 19, fill=PINK, outline="")
        c.create_oval(bx + 10, by + 10, bx + 16, by + 16, fill=BG_DEEP, outline="")
        c.create_text(bx + 36, by + 5, text="CHEF OS", anchor="w", fill=FG,
                      font=(self.sans, -15, "bold"))
        c.create_text(bx + 36, by + 22, text="Agentic Linux · Ink & Rose", anchor="w",
                      fill=MUTED, font=(self.sans, -10))

        # Lock badge, top right.
        pad = 12
        badge_font = (self.mono, -11, "bold")
        badge_text = "●  LOCKED"
        tw = 110
        x2 = w - 44
        x1 = x2 - tw
        c.create_rectangle(x1, by, x2, by + 28, fill=PANEL, outline=BORDER, width=1)
        c.create_rectangle(x1, by, x1 + 3, by + 28, fill=PINK, width=0)
        c.create_text(x1 + pad + 4, by + 14, text=badge_text, anchor="w", fill=ACCENT,
                      font=badge_font)

        # Accent bar, clock and date in the middle.
        bar_w = max(36, int(w * 0.032))
        c.create_rectangle(cx - bar_w // 2, cy - int(h * 0.145),
                           cx + bar_w // 2, cy - int(h * 0.145) + 3,
                           fill=PINK, width=0)
        self._clock_id = c.create_text(cx, cy - int(h * 0.015), text="", anchor="center",
                                       fill=FG, font=(self.mono, -max(54, int(h * 0.17)), "bold"))
        self._date_id = c.create_text(cx, cy + int(h * 0.115), text="", anchor="center",
                                      fill=ACCENT, font=(self.sans, -max(13, int(h * 0.022))))

        # Footer hints.
        c.create_text(cx, h - max(56, int(h * 0.062)),
                      text="Press Enter, Esc or click anywhere to unlock",
                      anchor="center", fill=MUTED,
                      font=(self.sans, -max(10, int(h * 0.014))))
        c.create_text(cx, h - max(30, int(h * 0.032)),
                      text="Super+A  Chef AI   ·   Super+C  Command Center   ·   Super+R  Menu",
                      anchor="center", fill=DIM,
                      font=(self.mono, -max(9, int(h * 0.011))))

        self._shown_minute = None
        self._update_text()

    def _update_text(self):
        now = time.localtime()
        minute = (now.tm_year, now.tm_mon, now.tm_mday, now.tm_hour, now.tm_min)
        if minute == self._shown_minute:
            return
        self._shown_minute = minute
        try:
            if self._clock_id is not None:
                self.canvas.itemconfigure(self._clock_id, text=time.strftime("%H:%M", now))
            if self._date_id is not None:
                self.canvas.itemconfigure(self._date_id,
                                          text=time.strftime("%A · %d %B %Y", now))
        except tk.TclError:
            pass

    def _tick(self):
        if self._unlocked:
            return
        self._update_text()
        try:
            self.root.after(250, self._tick)
        except tk.TclError:
            pass

    # ---------- focus / input ----------
    def _focus(self):
        if self._unlocked:
            return
        try:
            self.canvas.focus_set()
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            pass

    def _maybe_unlock(self, _event=None):
        # Let the screen settle before it accepts the unlock input.
        if time.time() - self.started < IGNORE_INPUT_SECONDS:
            return
        self._unlock()

    def _unlock(self):
        if self._unlocked:
            return
        self._unlocked = True
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main():
    if _other_instance_running():
        print("chef-lock: already running", file=sys.stderr)
        return 0
    _write_pid()
    try:
        root = tk.Tk(className="ChefLock")
        ChefLock(root)
        root.mainloop()
    except tk.TclError as exc:
        print(f"chef-lock: cannot open display: {exc}", file=sys.stderr)
        return 1
    finally:
        _remove_pid()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
