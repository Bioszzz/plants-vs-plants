# -*- coding: utf-8 -*-
"""生成桌面壳图标：desktop/icon.ico（资源管理器/任务栏） + desktop/src/icon_rgba.bin（128x128 窗口图标）。

纯标准库画图（不依赖 PIL）：深绿圆角底 + 两片嫩叶 + 茎，和游戏网页的绿色主题一致。
用法：python desktop/make_icon.py   （改完图标设计后重跑一次即可）
"""
import math
import os
import struct

HERE = os.path.dirname(os.path.abspath(__file__))

GREEN = (94, 194, 122, 255)
LEAF = (94, 194, 122, 255)
STEM = (207, 232, 214, 255)
INNER = (31, 42, 36, 255)
OUTER = (0, 0, 0, 0)


def in_rrect(x, y, cx, cy, hw, hh, r):
    dx = max(0.0, abs(x - cx) - (hw - r))
    dy = max(0.0, abs(y - cy) - (hh - r))
    return dx * dx + dy * dy <= r * r


def in_ellipse_rot(x, y, cx, cy, rx, ry, ang):
    a = math.radians(ang)
    c, s = math.cos(a), math.sin(a)
    u, v = x - cx, y - cy
    ux = u * c + v * s
    uy = -u * s + v * c
    return (ux / rx) ** 2 + (uy / ry) ** 2 <= 1.0


def color_at(x, y):
    if not in_rrect(x, y, 64, 64, 60, 60, 26):
        return OUTER
    if not in_rrect(x, y, 64, 64, 54, 54, 21):
        return GREEN
    if in_ellipse_rot(x, y, 46, 52, 25, 12, -38):
        return LEAF
    if in_ellipse_rot(x, y, 82, 52, 25, 12, 38):
        return LEAF
    if in_rrect(x, y, 64, 78, 4.5, 24, 4):
        return STEM
    return INNER


def render(size, ss=4):
    """返回 size×size 的 [(r,g,b,a)]（行优先，自上而下），4x4 超采样抗锯齿。"""
    out = []
    n = ss * ss
    scale = 128.0 / size
    for py in range(size):
        for px in range(size):
            ar = ag = ab = aa = 0
            for sy in range(ss):
                for sx in range(ss):
                    x = (px + (sx + 0.5) / ss) * scale
                    y = (py + (sy + 0.5) / ss) * scale
                    r, g, b, a = color_at(x, y)
                    ar += r * a
                    ag += g * a
                    ab += b * a
                    aa += a
            if aa:
                out.append((int(round(ar / aa)), int(round(ag / aa)), int(round(ab / aa)), int(round(aa / n))))
            else:
                out.append((0, 0, 0, 0))
    return out


def ico_entry(size, rgba):
    # BMP(DIB) 体：BITMAPINFOHEADER(40) + 32bpp BGRA 自下而上 + 1bpp AND 掩码
    pixels = bytearray()
    for y in range(size - 1, -1, -1):
        for x in range(size):
            r, g, b, a = rgba[y * size + x]
            pixels += bytes((b, g, r, a))
    row_bytes = ((size + 31) // 32) * 4
    mask = bytes(row_bytes * size)
    hdr = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    return hdr + bytes(pixels) + mask


def main():
    sizes = [16, 32, 48, 64, 128]
    blobs = [ico_entry(s, render(s)) for s in sizes]
    out = bytearray(struct.pack("<HHH", 0, 1, len(sizes)))
    offset = 6 + 16 * len(sizes)
    for s, blob in zip(sizes, blobs):
        out += struct.pack("<BBBBHHII", s, s, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
    for blob in blobs:
        out += blob
    ico = os.path.join(HERE, "icon.ico")
    with open(ico, "wb") as f:
        f.write(out)

    big = render(128)
    raw = bytearray()
    for r, g, b, a in big:
        raw += bytes((r, g, b, a))
    os.makedirs(os.path.join(HERE, "src"), exist_ok=True)
    binp = os.path.join(HERE, "src", "icon_rgba.bin")
    with open(binp, "wb") as f:
        f.write(raw)
    print("写入 %s  %d 字节" % (ico, len(out)))
    print("写入 %s  %d 字节" % (binp, len(raw)))


if __name__ == "__main__":
    main()