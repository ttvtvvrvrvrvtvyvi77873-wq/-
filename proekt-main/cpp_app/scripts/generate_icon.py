"""
Генератор фирменной иконки `faceaccess.ico` (чистый Python, БЕЗ библиотек).
===========================================================================
Рисует аккуратную синюю иконку FaceID (скруглённый квадрат + белая рамка сканера лица)
в стандартном формате Windows ICO (PNG-сжатый 32-bit RGBA 64x64).
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _render_faceid_rgba(size: int = 64) -> bytes:
    rows = bytearray()
    cx, cy = size / 2.0, size / 2.0
    radius = size * 0.22

    for y in range(size):
        rows.append(0)  # PNG filter type 0
        for x in range(size):
            # Проверка скруглённого квадрата
            dx = max(0.0, abs(x + 0.5 - cx) - (cx - radius))
            dy = max(0.0, abs(y + 0.5 - cy) - (cy - radius))
            inside_card = (dx * dx + dy * dy) <= (radius * radius)
            if not inside_card:
                rows.extend((0, 0, 0, 0))
                continue

            # Градиент синего фона (#2563eb -> #1d4ed8)
            t = y / max(1, size - 1)
            r = int(37 * (1 - t) + 29 * t)
            g = int(99 * (1 - t) + 78 * t)
            b = int(235 * (1 - t) + 216 * t)
            a = 255

            # Белые уголки сканера FaceID
            m = int(size * 0.19)
            arm = int(size * 0.16)
            thick = max(2, int(size * 0.065))

            in_corner = (
                # Верх-лево
                (m <= x < m + arm and m <= y < m + thick)
                or (m <= x < m + thick and m <= y < m + arm)
                # Верх-право
                or (size - m - arm <= x < size - m and m <= y < m + thick)
                or (size - m - thick <= x < size - m and m <= y < m + arm)
                # Низ-лево
                or (m <= x < m + arm and size - m - thick <= y < size - m)
                or (m <= x < m + thick and size - m - arm <= y < size - m)
                # Низ-право
                or (size - m - arm <= x < size - m and size - m - thick <= y < size - m)
                or (size - m - thick <= x < size - m and size - m - arm <= y < size - m)
            )

            # Глаза и улыбка внутри рамки FaceID
            eye_y = int(size * 0.41)
            eye_r = max(2, int(size * 0.05))
            left_eye = (x - int(size * 0.39)) ** 2 + (y - eye_y) ** 2 <= eye_r ** 2
            right_eye = (x - int(size * 0.61)) ** 2 + (y - eye_y) ** 2 <= eye_r ** 2

            sx = (x - cx) / (size * 0.16)
            sy = (y - size * 0.56) / (size * 0.09)
            smile = (-1.0 <= sx <= 1.0) and (0.0 <= sy <= 1.2) and (abs(sx * sx + sy * sy - 1.0) < 0.38)

            if in_corner or left_eye or right_eye or smile:
                r, g, b, a = 255, 255, 255, 255

            rows.extend((r, g, b, a))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n"
    png += _png_chunk(b"IHDR", ihdr)
    png += _png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
    png += _png_chunk(b"IEND", b"")
    return png


def generate_ico(output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    png_data = _render_faceid_rgba(64)
    # ICO header (6 bytes) + 1 directory entry (16 bytes) + PNG payload
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", 64, 64, 0, 0, 1, 32, len(png_data), 6 + 16)
    output_path.write_bytes(header + entry + png_data)


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "assets" / "faceaccess.ico"
    generate_ico(target)
    print(f"OK: иконка создана -> {target}")
