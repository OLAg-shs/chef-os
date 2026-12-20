#!/usr/bin/env python3
"""Generate the deterministic Chef OS desktop wallpaper (1280x800 PNG).

Charcoal / cream / pink "ink & clouds" poster art:
dark charcoal ground, giant cream moon with a leaping ink silhouette,
puffy cream clouds, dusty-pink katakana-style glyphs, tilted cream HAHA
letters, an equalizer bar graph, stars and pink scribbles.

Requires numpy on the host (the prebuilt PNG is committed, so normal ISO
builds do not run this script).
"""

import math
import struct
import sys
import zlib

import numpy as np

W, H = 1280, 800
SS = 2

INK = "#141416"
BG = "#1c1c1f"
BG_SOFT = "#232327"
CREAM = "#efe6cf"
CREAM_HI = "#f7f0de"
CREAM_SH = "#d5c9ad"
CREAM_DK = "#b9ad92"
PINK = "#c2678c"
PINK_DK = "#a34f71"
PINK_LT = "#d98cae"


def rgb(hex_color):
    h = hex_color.lstrip("#")
    return np.array([int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)], dtype=np.float32) / 255.0


class Canvas:
    def __init__(self, w=W, h=H, ss=SS):
        self.ss = ss
        self.w = w
        self.h = h
        self.W = w * ss
        self.H = h * ss
        self.a = np.empty((self.H, self.W, 3), dtype=np.float32)
        self.a[:] = rgb(BG)

    def _crop(self, x0, y0, x1, y1):
        x0 = max(0, int(math.floor(x0)))
        y0 = max(0, int(math.floor(y0)))
        x1 = min(self.W, int(math.ceil(x1)))
        y1 = min(self.H, int(math.ceil(y1)))
        if x1 <= x0 or y1 <= y0:
            return None
        return x0, y0, x1, y1

    def _blend(self, x0, y0, x1, y1, mask, color, alpha=1.0, clip=None):
        sub = self.a[y0:y1, x0:x1]
        if clip is not None:
            mask = mask & clip[y0:y1, x0:x1]
        col = rgb(color) if isinstance(color, str) else color
        if alpha >= 1.0:
            sub[mask] = col
        else:
            sub[mask] = sub[mask] * (1.0 - alpha) + col * alpha

    def circle(self, cx, cy, r, color, alpha=1.0, clip=None):
        s = self.ss
        cx, cy, r = cx * s, cy * s, r * s
        box = self._crop(cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2)
        if not box:
            return
        x0, y0, x1, y1 = box
        yy = np.arange(y0, y1, dtype=np.float32)[:, None] - cy
        xx = np.arange(x0, x1, dtype=np.float32)[None, :] - cx
        mask = (xx * xx + yy * yy) <= r * r
        self._blend(x0, y0, x1, y1, mask, color, alpha, clip)

    def ellipse(self, cx, cy, rx, ry, color, alpha=1.0, clip=None):
        s = self.ss
        cx, cy, rx, ry = cx * s, cy * s, rx * s, ry * s
        box = self._crop(cx - rx - 2, cy - ry - 2, cx + rx + 2, cy + ry + 2)
        if not box:
            return
        x0, y0, x1, y1 = box
        yy = (np.arange(y0, y1, dtype=np.float32)[:, None] - cy) / ry
        xx = (np.arange(x0, x1, dtype=np.float32)[None, :] - cx) / rx
        mask = (xx * xx + yy * yy) <= 1.0
        self._blend(x0, y0, x1, y1, mask, color, alpha, clip)

    def line(self, x0, y0, x1, y1, width, color, alpha=1.0, clip=None):
        s = self.ss
        x0, y0, x1, y1, width = x0 * s, y0 * s, x1 * s, y1 * s, width * s
        r = width / 2.0
        box = self._crop(min(x0, x1) - r - 2, min(y0, y1) - r - 2,
                         max(x0, x1) + r + 2, max(y0, y1) + r + 2)
        if not box:
            return
        bx0, by0, bx1, by1 = box
        sx = np.arange(bx0, bx1, dtype=np.float32)[None, :]
        sy = np.arange(by0, by1, dtype=np.float32)[:, None]
        dx, dy = x1 - x0, y1 - y0
        L2 = dx * dx + dy * dy
        if L2 <= 1e-6:
            mask = ((sx - x0) ** 2 + (sy - y0) ** 2) <= r * r
        else:
            t = np.clip(((sx - x0) * dx + (sy - y0) * dy) / L2, 0.0, 1.0)
            mask = ((sx - (x0 + t * dx)) ** 2 + (sy - (y0 + t * dy)) ** 2) <= r * r
        self._blend(bx0, by0, bx1, by1, mask, color, alpha, clip)

    def poly(self, pts, color, alpha=1.0, clip=None):
        s = self.ss
        p = [(x * s, y * s) for x, y in pts]
        xs = [q[0] for q in p]
        ys = [q[1] for q in p]
        box = self._crop(min(xs) - 2, min(ys) - 2, max(xs) + 2, max(ys) + 2)
        if not box:
            return
        x0, y0, x1, y1 = box
        X = np.arange(x0, x1, dtype=np.float32)[None, :]
        Y = np.arange(y0, y1, dtype=np.float32)[:, None]
        inside = np.zeros((y1 - y0, x1 - x0), dtype=bool)
        n = len(p)
        for i in range(n):
            ax, ay = p[i]
            bx, by = p[(i + 1) % n]
            if ay == by:
                continue
            cond = ((ay > Y) != (by > Y)) & (X < (bx - ax) * (Y - ay) / (by - ay) + ax)
            inside ^= cond
        self._blend(x0, y0, x1, y1, inside, color, alpha, clip)

    def rect(self, x0, y0, x1, y1, color, alpha=1.0, clip=None):
        self.poly([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], color, alpha, clip)

    def finish(self):
        a = self.a.reshape(self.h, self.ss, self.w, self.ss, 3).mean(axis=(1, 3))
        return np.clip(a * 255.0 + 0.5, 0, 255).astype(np.uint8)


def rot(pts, cx, cy, deg, scale=1.0):
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    out = []
    for x, y in pts:
        x, y = x * scale, y * scale
        out.append((cx + x * c - y * s, cy + x * s + y * c))
    return out


def stroke_pts(cv, segs, cx, cy, deg, scale, width, color, clip=None):
    """Draw thick strokes from local (-1..1-ish) segments transformed to canvas."""
    for seg in segs:
        (ax, ay), (bx, by) = seg
        a = rot([(ax, ay)], cx, cy, deg, scale)[0]
        b = rot([(bx, by)], cx, cy, deg, scale)[0]
        cv.line(a[0], a[1], b[0], b[1], width, color, clip=clip)
        r = width / 2.0
        cv.circle(a[0], a[1], r, color, clip=clip)
        cv.circle(b[0], b[1], r, color, clip=clip)


def cloud(cv, puffs, base, outline=5):
    bx, by, brx, bry = base
    for cx, cy, r in puffs:
        cv.circle(cx, cy, r + outline, INK)
    cv.ellipse(bx, by, brx + outline, bry + outline, INK)
    for cx, cy, r in puffs:
        cv.circle(cx, cy, r, CREAM)
    cv.ellipse(bx, by, brx, bry, CREAM)
    # soft cream shadow band along the bottom of the cloud
    for cx, cy, r in puffs:
        cv.circle(cx + r * 0.10, cy + r * 0.28, r * 0.72, CREAM_SH)
    cv.ellipse(bx, by + bry * 0.35, brx * 0.96, bry * 0.55, CREAM_SH)
    for cx, cy, r in puffs:
        cv.circle(cx, cy, r * 0.92, CREAM)
    cv.ellipse(bx, by, brx * 0.96, bry * 0.9, CREAM)
    # a few ink halftone dots inside the lower puff
    for i in range(6):
        t = (i + 0.5) / 6.0
        cv.circle(bx - brx * 0.7 + brx * 1.4 * t, by + bry * 0.45, 1.6, CREAM_DK)


def four_star(cv, cx, cy, r, color, alpha=1.0):
    pts = []
    for i in range(8):
        ang = -math.pi / 2 + i * math.pi / 4
        rad = r if i % 2 == 0 else r * 0.28
        pts.append((cx + math.cos(ang) * rad, cy + math.sin(ang) * rad))
    cv.poly(pts, color, alpha)


def squiggle(cv, x0, y0, length, amp, cycles, width, color, deg=0):
    pts = []
    n = 40
    for i in range(n + 1):
        t = i / n
        pts.append((t * length, math.sin(t * cycles * 2 * math.pi) * amp))
    p = rot(pts, x0, y0, deg)
    for i in range(n):
        cv.line(p[i][0], p[i][1], p[i + 1][0], p[i + 1][1], width, color)
        cv.circle(p[i][0], p[i][1], width / 2.0, color)


def draw():
    cv = Canvas()

    # --- charcoal ground with soft center glow and subtle vertical banding ---
    yy = np.linspace(0, 1, cv.H, dtype=np.float32)[:, None]
    xx = np.linspace(0, 1, cv.W, dtype=np.float32)[None, :]
    d = np.sqrt((xx - 0.5) ** 2 + (yy - 0.48) ** 2)
    glow = np.clip(1.0 - d / 0.62, 0, 1) ** 1.6
    base = rgb(BG)[None, None, :] + (rgb(BG_SOFT) - rgb(BG))[None, None, :] * glow[:, :, None]
    cv.a[:] = base

    # faint dotted halftone in the corners
    for gy in range(20, cv.H, 26):
        for gx in range(20, cv.W, 26):
            if ((gx // 26) + (gy // 26)) % 2 == 0:
                cv.a[gy:gy + 2, gx:gx + 2] += 0.012

    # --- sparse tiny background stars/dots ---
    rng = np.random.RandomState(7)
    for _ in range(90):
        sx = float(rng.uniform(10, W - 10))
        sy = float(rng.uniform(10, H - 10))
        sr = float(rng.uniform(0.8, 2.0))
        cv.circle(sx, sy, sr, CREAM if rng.rand() < 0.75 else PINK, alpha=float(rng.uniform(0.35, 0.8)))

    # --- cream moon with craters ---
    MX, MY, MR = 640, 336, 188
    cv.circle(MX, MY, MR, CREAM)
    # inner shadow crescent edge
    for cx, cy, cr in [(700, 290, 34), (612, 410, 26), (750, 380, 20), (590, 260, 16),
                       (690, 440, 14), (548, 330, 22), (700, 210, 13)]:
        cv.circle(cx, cy, cr, CREAM_SH)
    cv.circle(MX, MY, MR, CREAM, alpha=0.35)
    cv.circle(MX - 26, MY - 38, 92, CREAM_HI, alpha=0.55)

    # leaping ink silhouette clipped inside the moon
    moon_mask = None
    s = cv.ss
    y0, y1 = (MY - MR) * s, (MY + MR) * s
    x0, x1 = (MX - MR) * s, (MX + MR) * s
    moon_mask_small = None
    # build a full-size clip mask once
    moon_mask = np.zeros((cv.H, cv.W), dtype=bool)
    Y = np.arange(y0, y1, dtype=np.float32)[:, None] - MY * s
    X = np.arange(x0, x1, dtype=np.float32)[None, :] - MX * s
    moon_mask[y0:y1, x0:x1] = (X * X + Y * Y) <= (MR * s) ** 2

    cv.line(602, 360, 664, 316, 44, INK, clip=moon_mask)
    cv.circle(682, 292, 26, INK, clip=moon_mask)
    # hat brim (pink accent outside the moon, like the reference hat)
    cv.line(672, 268, 716, 250, 12, PINK_DK, clip=moon_mask)
    cv.line(678, 284, 708, 236, 22, PINK_DK, clip=moon_mask)
    # arms
    cv.line(656, 320, 722, 296, 18, INK, clip=moon_mask)
    cv.line(722, 296, 750, 322, 14, INK, clip=moon_mask)
    cv.line(608, 362, 556, 384, 18, INK, clip=moon_mask)
    cv.line(556, 384, 524, 356, 14, INK, clip=moon_mask)
    # legs
    cv.line(664, 330, 730, 356, 22, INK, clip=moon_mask)
    cv.line(730, 356, 706, 420, 18, INK, clip=moon_mask)
    cv.line(706, 420, 668, 438, 14, INK, clip=moon_mask)
    cv.line(600, 374, 562, 336, 22, INK, clip=moon_mask)
    cv.line(562, 336, 502, 360, 18, INK, clip=moon_mask)
    cv.line(502, 360, 486, 404, 14, INK, clip=moon_mask)
    # motion dashes behind the figure
    cv.line(470, 320, 520, 300, 10, INK, clip=moon_mask)
    cv.line(462, 356, 506, 342, 8, INK, clip=moon_mask)

    # --- equalizer bars, bottom-left ---
    heights = [42, 76, 58, 105, 82, 132, 64, 150, 108, 172, 124, 192,
               148, 212, 176, 226, 156, 238, 128, 198, 144, 166, 94, 112, 68]
    bx = 18
    for i, hgt in enumerate(heights):
        col = CREAM_DK if i % 3 == 2 else (PINK if i % 3 == 1 else CREAM)
        cv.rect(bx, H - hgt, bx + 9, H, col)
        if i % 3 == 0:
            cv.circle(bx + 4.5, H - hgt, 4.5, CREAM)
        bx += 15
        if bx > 380:
            break

    # --- big tilted cream HAHA letters, left side ---
    H_SEGS = [((-0.42, -0.85), (-0.42, 0.85)), ((0.42, -0.85), (0.42, 0.85)),
              ((-0.42, 0.0), (0.42, 0.0))]
    A_SEGS = [((-0.48, 0.85), (0.0, -0.85)), ((0.0, -0.85), (0.48, 0.85)),
              ((-0.28, 0.22), (0.28, 0.22))]
    letters = [(H_SEGS, 132, 338), (A_SEGS, 236, 320), (H_SEGS, 338, 306), (A_SEGS, 440, 292)]
    for segs, lx, ly in letters:
        stroke_pts(cv, segs, lx, ly, -13, 86, 21, CREAM)
    # smaller second echo row
    for segs, lx, ly in [(H_SEGS, 420, 430), (A_SEGS, 498, 416)]:
        stroke_pts(cv, segs, lx, ly, -13, 46, 12, CREAM_SH)

    # --- pink katakana-style glyphs, right side ---
    G1 = [((0, -0.85), (0, 0.85)), ((-0.55, -0.32), (0.55, -0.32)),
          ((-0.6, 0.18), (0.6, 0.18)), ((-0.62, -0.5), (0.62, 0.45))]
    G2 = [((-0.48, -0.78), (0.34, 0.62)), ((0.05, -0.86), (0.6, -0.62))]
    G3 = [((-0.62, -0.72), (0.62, -0.72)), ((-0.58, -0.22), (0.58, -0.22)),
          ((0.08, -0.22), (0.02, 0.86))]
    G4 = [((0, -0.85), (0, 0.85)), ((0.05, 0.1), (0.6, -0.2))]
    for segs, gx, gy, gs, col in [
        (G1, 958, 470, 108, PINK),
        (G2, 1062, 430, 98, PINK_LT),
        (G3, 1138, 536, 112, PINK),
        (G4, 1210, 408, 104, PINK_DK),
        (G2, 878, 610, 66, PINK_LT),
        (G4, 1236, 640, 78, PINK),
    ]:
        stroke_pts(cv, segs, gx, gy, -12, gs, max(9, gs * 0.2), col)

    # --- pink scribbles and cream arcs ---
    squiggle(cv, 46, 596, 210, 16, 2.5, 6, PINK, deg=-24)
    squiggle(cv, 86, 690, 180, 12, 2.0, 5, PINK_LT, deg=-18)
    squiggle(cv, 930, 300, 150, 10, 1.5, 5, PINK, deg=8)
    squiggle(cv, 320, 610, 130, 9, 1.5, 5, PINK_LT, deg=-12)
    cv.line(560, 120, 660, 96, 3, CREAM_SH, alpha=0.7)
    cv.line(760, 132, 850, 150, 3, CREAM_SH, alpha=0.6)

    # --- puffy cream clouds (drawn after background motifs) ---
    cloud(cv,
          [(40, 70, 96), (150, 48, 82), (252, 82, 76), (332, 112, 52),
           (92, 148, 84), (196, 138, 94), (-16, 150, 78)],
          (130, 158, 262, 78), outline=6)
    cloud(cv,
          [(1042, 96, 86), (1146, 52, 96), (1248, 84, 88), (1306, 160, 86),
           (1104, 158, 74), (1014, 148, 58), (1210, 162, 78)],
          (1150, 160, 196, 70), outline=6)
    cloud(cv,
          [(1118, 636, 62), (1206, 610, 70), (1284, 652, 66), (1062, 676, 46)],
          (1190, 672, 140, 46), outline=5)
    cloud(cv,
          [(486, 700, 40), (544, 682, 46), (600, 708, 40)],
          (544, 722, 92, 30), outline=4)

    # --- sparkles in front ---
    for sx, sy, sr, col in [
        (482, 214, 11, CREAM), (916, 148, 8, CREAM), (1030, 330, 7, CREAM),
        (742, 584, 9, CREAM), (352, 508, 8, CREAM), (520, 470, 7, PINK_LT),
        (866, 676, 7, CREAM), (300, 246, 6, PINK_LT), (1224, 320, 8, CREAM),
        (86, 426, 7, CREAM), (676, 128, 6, CREAM),
    ]:
        four_star(cv, sx, sy, sr, col)

    return cv.finish()


def write_png(path, arr):
    h, w, _ = arr.shape
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        raw.extend(arr[y].tobytes())

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as fh:
        fh.write(png)


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "chef-wallpaper.png"
    write_png(out, draw())
    print(f"wrote {out} ({W}x{H})")


if __name__ == "__main__":
    main()
