"""
Генератор иконки Cerberus (`cerberus.ico`): три wireframe-головы, синий неон.
Чистый Python, без библиотек. Формат ICO с вложенным PNG 64x64.
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _head_outline(px: float, py: float, cx: float, cy: float, scale: float) -> bool:
    """Упрощённый контур морды: овал + уши + линия глаз."""
    nx = (px - cx) / scale
    ny = (py - cy) / scale
    ear_l = abs((nx + 0.38) ** 2 / 0.08 + (ny + 0.72) ** 2 / 0.22 - 1.0) < 0.18 and ny < -0.35
    ear_r = abs((nx - 0.38) ** 2 / 0.08 + (ny + 0.72) ** 2 / 0.22 - 1.0) < 0.18 and ny < -0.35
    skull = abs(nx * nx / 0.42 + ny * ny / 0.55 - 1.0) < 0.11 and ny > -0.55
    snout = abs(nx * nx / 0.16 + (ny - 0.42) ** 2 / 0.12 - 1.0) < 0.16
    eye = abs(ny + 0.05) < 0.035 and abs(nx) < 0.34
    brow = abs(ny + 0.22) < 0.03 and abs(nx) < 0.40
    return ear_l or ear_r or skull or snout or eye or brow


def _render_cerberus_rgba(size: int = 64) -> bytes:
    rows = bytearray()
    heads = ((0.30, 0.56, 0.20), (0.50, 0.46, 0.24), (0.70, 0.56, 0.20))
    for y in range(size):
        rows.append(0)
        for x in range(size):
            dx = max(0.0, abs(x + 0.5 - size / 2) - (size / 2 - size * 0.22))
            dy = max(0.0, abs(y + 0.5 - size / 2) - (size / 2 - size * 0.22))
            if dx * dx + dy * dy > (size * 0.22) ** 2:
                rows.extend((0, 0, 0, 0))
                continue
            t = y / max(1, size - 1)
            r = int(4 * (1 - t) + 8 * t)
            g = int(16 * (1 - t) + 36 * t)
            b = int(48 * (1 - t) + 92 * t)
            a = 255
            hit = False
            for hx, hy, sc in heads:
                if _head_outline(x + 0.5, y + 0.5, size * hx, size * hy, size * sc):
                    hit = True
                    break
            # неоновая горизонталь сканера
            if abs(y - int(size * 0.58)) <= 1 and int(size * 0.16) < x < int(size * 0.84):
                hit = True
            # уголки рамки
            m = int(size * 0.12)
            arm = int(size * 0.14)
            thick = max(1, int(size * 0.035))
            corner = (
                (m <= x < m + arm and m <= y < m + thick)
                or (m <= x < m + thick and m <= y < m + arm)
                or (size - m - arm <= x < size - m and m <= y < m + thick)
                or (size - m - thick <= x < size - m and m <= y < m + arm)
                or (m <= x < m + arm and size - m - thick <= y < size - m)
                or (m <= x < m + thick and size - m - arm <= y < size - m)
                or (size - m - arm <= x < size - m and size - m - thick <= y < size - m)
                or (size - m - thick <= x < size - m and size - m - arm <= y < size - m)
            )
            if hit or corner:
                r, g, b, a = 120, 220, 255, 255
            rows.extend((r, g, b, a))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n"
    png += _png_chunk(b"IHDR", ihdr)
    png += _png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
    png += _png_chunk(b"IEND", b"")
    return png


def generate_ico(output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    png_data = _render_cerberus_rgba(64)
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", 64, 64, 0, 0, 1, 32, len(png_data), 6 + 16)
    output_path.write_bytes(header + entry + png_data)
    png_path = output_path.with_suffix(".png")
    png_path.write_bytes(png_data)


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "assets" / "cerberus.ico"
    generate_ico(target)
    print(f"OK: иконка создана -> {target}")
