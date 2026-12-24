"""
Детектор лиц и работа с изображениями (`modules/recognition/detector.py`).
Поддерживает HD 720p/1080p, кириллические пути Windows и быстрый вывод BMP для C++ GDI+.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path
from typing import Any, List, Optional, Tuple

CV2_OK = False
NP_OK = False

try:
    import numpy as np  # type: ignore

    NP_OK = True
except Exception:
    np = None  # type: ignore

try:
    import cv2  # type: ignore

    CV2_OK = True
except Exception:
    cv2 = None  # type: ignore


def refresh_cv_runtime() -> Tuple[bool, bool]:
    """Повторно импортирует OpenCV и NumPy после горячей установки из интерфейса."""
    global cv2, np, CV2_OK, NP_OK
    try:
        import numpy as _np  # type: ignore

        np = _np
        NP_OK = True
    except Exception:
        NP_OK = False
    try:
        import cv2 as _cv2  # type: ignore

        cv2 = _cv2
        CV2_OK = True
    except Exception:
        CV2_OK = False
    return CV2_OK, NP_OK


def save_bgr_unicode(path: Path, bgr_img: Any, quality: int = 92) -> bool:
    """Сохраняет изображение OpenCV без проблем с русскими путями Windows."""
    if not CV2_OK or bgr_img is None or bgr_img.size == 0:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        ext = path.suffix.lower() or ".jpg"
        params = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)] if ext in (".jpg", ".jpeg") else []
        ok, buf = cv2.imencode(ext, bgr_img, params)
        if not ok:
            return False
        path.write_bytes(buf.tobytes())
        return True
    except Exception:
        return False


def read_bgr_unicode(path: str) -> Any:
    """Читает изображение с поддержкой кириллицы в пути."""
    if not CV2_OK or not NP_OK or not path or not Path(path).exists():
        return None
    try:
        raw = np.fromfile(path, dtype=np.uint8)
        if raw.size == 0:
            return None
        return cv2.imdecode(raw, cv2.IMREAD_COLOR)
    except Exception:
        return None


def make_portrait_crop(frame: Any, box: Optional[Tuple[int, int, int, int]]) -> Any:
    """Вырезает квадратный портрет вокруг лица (с запасом 35% под голову и плечи)."""
    if frame is None or frame.size == 0:
        return frame
    fh, fw = frame.shape[:2]
    if box is None:
        side = min(fw, fh)
        x0 = (fw - side) // 2
        y0 = (fh - side) // 2
        return frame[y0 : y0 + side, x0 : x0 + side].copy()

    x, y, w, h = box
    cx = x + w * 0.5
    cy = y + h * 0.48
    side = max(w, h) * 1.65
    x1 = max(0, int(round(cx - side * 0.5)))
    y1 = max(0, int(round(cy - side * 0.5)))
    x2 = min(fw, int(round(cx + side * 0.5)))
    y2 = min(fh, int(round(cy + side * 0.5)))
    if x2 - x1 < 24 or y2 - y1 < 24:
        return frame.copy()
    return frame[y1:y2, x1:x2].copy()


def write_bgr_to_bmp(bgr_frame: Any, out_path: Path) -> bool:
    """Сохраняет BGR-кадр в 24-битный несжатый BMP для моментальной отрисовки в C++ GDI+."""
    if not NP_OK or bgr_frame is None:
        return False
    h, w = bgr_frame.shape[:2]
    if w <= 0 or h <= 0:
        return False

    row_bytes = w * 3
    pad = (4 - (row_bytes % 4)) % 4
    stride = row_bytes + pad
    pixel_data_size = stride * h
    file_size = 54 + pixel_data_size

    flipped = np.ascontiguousarray(bgr_frame[::-1, :, :3], dtype=np.uint8)
    if pad:
        pad_col = np.zeros((h, pad), dtype=np.uint8)
        raw_pixels = np.hstack([flipped.reshape(h, row_bytes), pad_col]).tobytes()
    else:
        raw_pixels = flipped.tobytes()

    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    dib_header = struct.pack(
        "<IIIHHIIIIII",
        40,
        w,
        h,
        1,
        24,
        0,
        pixel_data_size,
        2835,
        2835,
        0,
        0,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".tmp")
    with open(tmp_path, "wb") as f:
        f.write(file_header)
        f.write(dib_header)
        f.write(raw_pixels)
    os.replace(tmp_path, out_path)
    return True


class FaceDetectorHelper:
    """Каскадный детектор лиц OpenCV (основной + alt2 fallback + авто-масштабирование HD)."""

    def __init__(self) -> None:
        self.cascades: List[Any] = []
        self.reload()

    def reload(self) -> None:
        self.cascades = []
        if not CV2_OK:
            return
        base = Path(cv2.data.haarcascades)
        for fname in (
            "haarcascade_frontalface_default.xml",
            "haarcascade_frontalface_alt2.xml",
        ):
            p = base / fname
            if p.exists():
                c = cv2.CascadeClassifier(str(p))
                if not c.empty():
                    self.cascades.append(c)

    def detect(self, bgr_img: Any, sensitive: bool = False) -> List[Tuple[int, int, int, int]]:
        if not CV2_OK or bgr_img is None or bgr_img.size == 0 or not self.cascades:
            return []
        fh, fw = bgr_img.shape[:2]
        scale = 1.0
        work = bgr_img
        if fw > 720:
            scale = 640.0 / float(fw)
            work = cv2.resize(bgr_img, (640, max(1, int(round(fh * scale)))), interpolation=cv2.INTER_AREA)

        gray = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY)
        gray = cv2.equalizeHist(gray)
        min_nb = 3 if sensitive else 4
        min_sz = (44, 44) if sensitive else (56, 56)
        inv = 1.0 / scale
        for casc in self.cascades:
            found = casc.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=min_nb, minSize=min_sz)
            if len(found) > 0:
                boxes = [
                    (
                        max(0, int(round(x * inv))),
                        max(0, int(round(y * inv))),
                        min(fw, int(round(w * inv))),
                        min(fh, int(round(h * inv))),
                    )
                    for (x, y, w, h) in found
                ]
                boxes.sort(key=lambda b: b[2] * b[3], reverse=True)
                return boxes
        return []
