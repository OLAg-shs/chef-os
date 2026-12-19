#!/usr/bin/env python3
"""Generate the deterministic Chef OS desktop wallpaper (1280x800 PNG, stdlib only)."""

import math
import struct
import sys
import zlib

W, H = 1280, 800


def clamp(v):
    return 0 if v < 0 else 255 if v > 255 else int(v)


def render():
    rows = []
    for y in range(H):
        v = y / (H - 1)
        row = bytearray()
        row.append(0)  # PNG filter: none
        for x in range(W):
            u = x / (W - 1)
            # Base vertical navy gradient
            r = 8.0 + 10.0 * (1.0 - v)
            g = 12.0 + 18.0 * (1.0 - v)
            b = 26.0 + 34.0 * (1.0 - v)
            # Aurora glass glow, top right
            dx, dy = u - 0.78, v - 0.20
            d = math.sqrt(dx * dx + dy * dy)
            if d < 0.62:
                k = (1.0 - d / 0.62) ** 2.2
                r += 46.0 * k
                g += 96.0 * k
                b += 176.0 * k
            # Teal glow, bottom left
            dx, dy = u - 0.12, v - 0.86
            d2 = math.sqrt(dx * dx + dy * dy)
            if d2 < 0.52:
                k = (1.0 - d2 / 0.52) ** 2.0
                r += 16.0 * k
                g += 120.0 * k
                b += 128.0 * k
            # Violet haze, center
            dx, dy = u - 0.50, v - 0.52
            d3 = math.sqrt(dx * dx + dy * dy)
            if d3 < 0.68:
                k = (1.0 - d3 / 0.68) ** 2.0
                r += 84.0 * k
                g += 52.0 * k
                b += 150.0 * k
            # Thin luminous orbit ring around top-right glow
            if 0.412 < d < 0.420:
                k = 0.55 - abs(d - 0.416) * 60.0
                if k > 0:
                    r += 70.0 * k
                    g += 115.0 * k
                    b += 180.0 * k
            # Dot grid
            gx, gy = x % 40, y % 40
            if gx == 0 and gy == 0:
                r += 20
                g += 28
                b += 42
            # Vignette
            vx, vy = u - 0.5, v - 0.5
            vig = max(0.0, 1.0 - (vx * vx + vy * vy) * 0.95)
            r *= 0.55 + 0.45 * vig
            g *= 0.55 + 0.45 * vig
            b *= 0.55 + 0.45 * vig
            row.extend((clamp(r), clamp(g), clamp(b)))
        rows.append(bytes(row))
    return b"".join(rows)


def write_png(path):
    raw = render()
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "chef-os-wallpaper.png"
    write_png(out)
    print(f"[wallpaper] wrote {out} ({W}x{H})")
