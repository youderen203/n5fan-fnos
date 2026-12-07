#!/usr/bin/env python3
"""Generate crisp fnOS-style 256x256 and 64x64 RGBA PNG icons for n5fan (pure stdlib)."""
from __future__ import annotations

import math
import os
import struct
import zlib


def write_png_rgba(path: str, w: int, h: int, pixels: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = bytearray()
    stride = w * 4
    for y in range(h):
        raw.append(0)
        raw.extend(pixels[y * stride : (y + 1) * stride])

    def chunk(ctype: bytes, data: bytes) -> bytes:
        c = ctype + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
    with open(path, "wb") as fh:
        fh.write(png)


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def sample_pixel(u: float, v: float) -> tuple[float, float, float, float]:
    """fnOS native squircle icon: royal fnOS blue gradient + crisp white turbine fan."""
    bx, by, rad = 0.56, 0.56, 0.36
    qx = abs(u) - bx
    qy = abs(v) - by
    sdf_box = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - rad
    if sdf_box > 0.015:
        return (0.0, 0.0, 0.0, 0.0)

    box_alpha = clamp((0.008 - sdf_box) / 0.018)

    # Vibrant fnOS blue diagonal gradient (#3B9EFF -> #2073F9 -> #1251CC)
    gt = clamp((u * 0.45 + v * 0.65 + 1.0) * 0.5)
    r = lerp(58.0, 18.0, gt)
    g = lerp(164.0, 82.0, gt)
    b = lerp(255.0, 214.0, gt)

    # Soft top highlight sheen (fnOS icon gloss)
    sheen = clamp(1.0 - math.hypot(u * 0.8, (v + 0.65) * 1.1) * 0.9) ** 2
    r = lerp(r, 150.0, sheen * 0.32)
    g = lerp(g, 215.0, sheen * 0.32)
    b = lerp(b, 255.0, sheen * 0.32)

    dist = math.hypot(u, v)

    # Translucent frosted inner housing ring
    ring_d = abs(dist - 0.62)
    if ring_d < 0.055:
        ra = clamp((0.042 - ring_d) / 0.016)
        r = lerp(r, 255.0, ra * 0.35)
        g = lerp(g, 255.0, ra * 0.35)
        b = lerp(b, 255.0, ra * 0.35)

    # Subtle recessed chamber behind blades
    if dist < 0.585:
        ca = clamp((0.585 - dist) / 0.02)
        r = lerp(r, 12.0, ca * 0.22)
        g = lerp(g, 52.0, ca * 0.22)
        b = lerp(b, 145.0, ca * 0.22)

    # 7 crisp white-ice swept turbine blades
    if 0.16 < dist < 0.555:
        ang = math.atan2(v, u)
        swept = ang + 1.12 * dist
        n_blades = 7
        sector = (swept * n_blades / (2.0 * math.pi)) % 1.0
        taper = 0.52 - 0.08 * ((dist - 0.35) / 0.22) ** 2
        if sector < taper:
            radial_fade = clamp((dist - 0.17) / 0.028) * clamp((0.545 - dist) / 0.024)
            e_lead = clamp(sector / 0.07)
            e_trail = clamp((taper - sector) / 0.07)
            ba = radial_fade * min(e_lead, e_trail)
            shade = lerp(0.84, 1.0, clamp(sector / taper))
            br = 236.0 * shade
            bg = 247.0 * shade
            bb = 255.0 * shade
            r = lerp(r, br, ba * 0.96)
            g = lerp(g, bg, ba * 0.96)
            b = lerp(b, bb, ba * 0.96)

    # Crisp white hub + fnOS blue ring + mint active indicator dot
    if dist < 0.205:
        ha = clamp((0.195 - dist) / 0.016)
        r = lerp(r, 248.0, ha)
        g = lerp(g, 252.0, ha)
        b = lerp(b, 255.0, ha)

        hring = abs(dist - 0.135)
        if hring < 0.024:
            ra = clamp((0.015 - hring) / 0.012)
            r = lerp(r, 32.0, ra * 0.85)
            g = lerp(g, 115.0, ra * 0.85)
            b = lerp(b, 249.0, ra * 0.85)

        if dist < 0.068:
            da = clamp((0.058 - dist) / 0.014)
            r = lerp(r, 16.0, da)
            g = lerp(g, 185.0, da)
            b = lerp(b, 129.0, da)

    return (clamp(r, 0, 255), clamp(g, 0, 255), clamp(b, 0, 255), box_alpha * 255.0)


def render(size: int, aa: int = 3) -> bytes:
    buf = bytearray(size * size * 4)
    inv_aa2 = 1.0 / (aa * aa)
    idx = 0
    for y in range(size):
        for x in range(size):
            sr = sg = sb = sa = 0.0
            for sy in range(aa):
                v = ((y + (sy + 0.5) / aa) / size) * 2.0 - 1.0
                for sx in range(aa):
                    u = ((x + (sx + 0.5) / aa) / size) * 2.0 - 1.0
                    r, g, b, a = sample_pixel(u, v)
                    af = a / 255.0
                    sr += r * af
                    sg += g * af
                    sb += b * af
                    sa += a
            sa *= inv_aa2
            if sa > 0.5:
                af = sa / 255.0
                buf[idx] = int(clamp((sr * inv_aa2) / af, 0, 255))
                buf[idx + 1] = int(clamp((sg * inv_aa2) / af, 0, 255))
                buf[idx + 2] = int(clamp((sb * inv_aa2) / af, 0, 255))
                buf[idx + 3] = int(clamp(sa, 0, 255))
            idx += 4
    return bytes(buf)


def main() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proj = os.path.join(root, "n5fan")
    px256 = render(256, aa=2)
    px64 = render(64, aa=3)
    write_png_rgba(os.path.join(proj, "ICON_256.PNG"), 256, 256, px256)
    write_png_rgba(os.path.join(proj, "ICON.PNG"), 64, 64, px64)
    write_png_rgba(os.path.join(proj, "app", "ui", "images", "icon_256.png"), 256, 256, px256)
    write_png_rgba(os.path.join(proj, "app", "ui", "images", "icon_64.png"), 64, 64, px64)
    print("Generated fnOS-style icons.")


if __name__ == "__main__":
    main()
