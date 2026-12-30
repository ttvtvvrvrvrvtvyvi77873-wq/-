"""
Детектор лиц и работа с изображениями (`modules/recognition/detector.py`).
Поддерживает HD 720p/1080p, кириллические пути Windows и быстрый вывод BMP для C++ GDI+.

Стабильность потока камеры (v6.0):
- Безопасная запись BMP: прямая перезапись файла + atomic replace с запасным вариантом,
  всё обёрнуто в try/except — поток _loop больше не падает от PermissionError [WinError 5],
  когда C++ лаунчер держит frame_1.bmp открытым через GDI+.
- Нормализация света: CLAHE перед детекцией + фильтр пересвета кадра.
- Liveness detection: защита от фото-спуфинга по размеру лица + blink detection (MediaPipe).
"""

from __future__ import annotations

import os
import shutil
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
    """Сохраняет BGR-кадр в 24-битный несжатый BMP для моментальной отрисовки в C++ GDI+.

    Безопасная стратегия записи (v6.0, фикс PermissionError [WinError 5]):
      1. Сначала пробуем atomic-вариант: tmp-файл + os.replace (атомарно на одном томе).
      2. Если C++ лаунчер держит out_path открытым (os.replace/shutil.copyfile падает
         с PermissionError), переписываем содержимое файла НАПРЯМУЮ через open("r+b") —
         это разрешено даже когда файл открыт другим процессом на чтение.
      3. Если не удалось и прямое перезаписывание — молча пропускаем кадр (вернём False),
         поток камеры продолжает работать; следующий ping-pong слот освободится сам.
    Ни одно исключение не покидает функцию — поток _loop не умирает.
    """
    if not NP_OK or bgr_frame is None:
        return False
    try:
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
        payload = file_header + dib_header + raw_pixels

        out_path.parent.mkdir(parents=True, exist_ok=True)

        # --- Вариант 1: atomic tmp + replace ---
        try:
            tmp_path = out_path.with_suffix(".tmp")
            with open(tmp_path, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, out_path)
            return True
        except (PermissionError, OSError):
            # Windows: os.replace не может перезаписать файл, открытый другим
            # процессом (GDI+ в Cerberus.exe). Переходим к прямому режиму.
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

        # --- Вариант 2: прямая перезапись того же файла (разрешена при shared-read) ---
        try:
            with open(out_path, "r+b") as f:
                f.seek(0)
                f.write(payload)
                f.truncate()
                f.flush()
            return True
        except (PermissionError, OSError):
            pass

        # --- Вариант 3: cv2.imwrite напрямую (свой файловый путь, без replace) ---
        if CV2_OK:
            try:
                ok, buf = cv2.imencode(".bmp", bgr_frame[:, :, :3])
                if ok:
                    with open(out_path, "wb") as f:
                        f.write(buf.tobytes())
                    return True
            except Exception:
                pass

        # Все варианты заняты — кадр просто пропущен, поток жив.
        time.sleep(0.01)
        return False
    except Exception:
        # Функция НИКОГДА не бросает наружу: поток камеры не должен падать.
        return False


class FaceDetectorHelper:
    """Каскадный детектор лиц OpenCV (основной + alt2 fallback + авто-масштабирование HD).

    v6.0: CLAHE-нормализация света перед детекцией + фильтр пересвета кадра.
    """

    # Если больше этой доли пикселей ярче 240 — кадр засвечен (блик/пересвет), брак.
    OVEREXPOSED_RATIO = 0.85
    OVEREXPOSED_LUMA = 240

    def __init__(self) -> None:
        self.cascades: List[Any] = []
        self._clahe: Any = None
        self.reload()

    def reload(self) -> None:
        self.cascades = []
        self._clahe = None
        if not CV2_OK:
            return
        self._clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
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

    def is_overexposed(self, bgr_img: Any) -> bool:
        """True, если кадр пересвечен: >85% пикселей ярче 240 (блик от лампы/солнца)."""
        if not CV2_OK or not NP_OK or bgr_img is None or getattr(bgr_img, "size", 0) == 0:
            return False
        try:
            gray = cv2.cvtColor(bgr_img, cv2.COLOR_BGR2GRAY) if bgr_img.ndim == 3 else bgr_img
            ratio = float(np.count_nonzero(gray > self.OVEREXPOSED_LUMA)) / float(gray.size)
            return ratio > self.OVEREXPOSED_RATIO
        except Exception:
            return False

    def detect(self, bgr_img: Any, sensitive: bool = False) -> List[Tuple[int, int, int, int]]:
        if not CV2_OK or bgr_img is None or bgr_img.size == 0 or not self.cascades:
            return []
        # Фильтр пересвета: засвеченный кадр не участвует в детекции (брак).
        if self.is_overexposed(bgr_img):
            return []
        fh, fw = bgr_img.shape[:2]
        scale = 1.0
        work = bgr_img
        if fw > 720:
            scale = 640.0 / float(fw)
            work = cv2.resize(bgr_img, (640, max(1, int(round(fh * scale)))), interpolation=cv2.INTER_AREA)

        gray = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY)
        # Нормализация локального контраста/освещения (CLAHE вместо глобального equalizeHist).
        if self._clahe is not None:
            gray = self._clahe.apply(gray)
        else:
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


# ---------------------------------------------------------------------------
# Liveness detection (v6.0) — защита от фото-спуфинга
# ---------------------------------------------------------------------------

MEDIAPIPE_OK = False
_MP_FACE_MESH = None
_mp_lock = __import__("threading").Lock()
_mp_process_lock = __import__("threading").Lock()

try:  # pragma: no cover - опциональная зависимость
    import mediapipe as _mp  # type: ignore

    if hasattr(_mp, "face_mesh"):
        MEDIAPIPE_OK = True
        _MP_FACE_MESH = _mp.solutions.face_mesh
except Exception:
    MEDIAPIPE_OK = False
    _MP_FACE_MESH = None

_eye_state: Dict[int, List[float]] = {}
_face_mesh_singleton: Any = None


def _get_face_mesh() -> Any:
    """Ленивый синглтон MediaPipe FaceMesh (без переинициализации на каждый кадр)."""
    global _face_mesh_singleton
    if not MEDIAPIPE_OK or _MP_FACE_MESH is None:
        return None
    with _mp_lock:
        if _face_mesh_singleton is None:
            try:
                _face_mesh_singleton = _MP_FACE_MESH(
                    max_num_faces=1, refine_landmarks=True, min_detection_confidence=0.5
                )
            except Exception:
                return None
        return _face_mesh_singleton


def face_size_spoof_ratio(box: Tuple[int, int, int, int], frame_shape: Tuple[int, ...]) -> float:
    """Доля площади лица в кадре. Живой человек у камеры: ~0.09–0.25 (30–50% ширины).
    Фото/экран телефона, поднесённый к камере: лицо занимает 70–90%+ ширины (>~0.5 площади)."""
    _, _, w, h = box
    fh, fw = frame_shape[:2]
    if fw <= 0 or fh <= 0:
        return 0.0
    return (w * h) / float(fw * fh)


def check_face_size_liveness(box: Tuple[int, int, int, int], frame_shape: Tuple[int, ...]) -> bool:
    """True, если размер лица правдоподобен для живого человека (не распечатка в упор)."""
    ratio = face_size_spoof_ratio(box, frame_shape)
    return 0.01 <= ratio <= 0.50


def blink_detected(frame_bgr: Any, face_id: int = 0) -> Optional[bool]:
    """Моргание через MediaPipe FaceMesh (EAR левого глаза). None — MediaPipe недоступен.

    Возвращает True ровно один раз после полного цикла «открыт -> закрыт -> открыт».
    """
    if not MEDIAPIPE_OK or _MP_FACE_MESH is None or not CV2_OK or frame_bgr is None:
        return None
    mesh = _get_face_mesh()
    if mesh is None:
        return None
    try:
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        with _mp_process_lock:
            res = mesh.process(rgb)
        state = _eye_state.setdefault(face_id, [0.0, 0.0])  # [was_closed, prev_open]
        if not res.multi_face_landmarks:
            state[0] = 0.0
            return False
        lm = res.multi_face_landmarks[0].landmark
        # Индексы контура левого глаза (refine_landmarks): 33,160,158,133,153,144
        pts = [lm[i] for i in (33, 160, 158, 133, 153, 144)]
        v1 = ((pts[1].x - pts[2].x) ** 2 + (pts[1].y - pts[2].y) ** 2) ** 0.5
        v2 = ((pts[4].x - pts[5].x) ** 2 + (pts[4].y - pts[5].y) ** 2) ** 0.5
        horiz = ((pts[0].x - pts[3].x) ** 2 + (pts[0].y - pts[3].y) ** 2) ** 0.5
        ear = (v1 + v2) / (2.0 * max(horiz, 1e-6))
        closed = ear < 0.21
        blinked = False
        if closed:
            state[0] = 1.0
        elif state[0] == 1.0:
            # глаз снова открылся после закрытия => зафиксировано моргание
            state[0] = 0.0
            blinked = True
        return blinked
    except Exception:
        return None


def liveness_check(
    frame_bgr: Any,
    box: Tuple[int, int, int, int],
    face_id: int = 0,
    require_blink: bool = False,
) -> Dict[str, Any]:
    """Комплексная проверка живости: размер лица + (опционально) моргание MediaPipe."""
    size_ok = check_face_size_liveness(box, frame_bgr.shape[:2])
    blink = blink_detected(frame_bgr, face_id=face_id)
    spoof_by_size = face_size_spoof_ratio(box, frame_bgr.shape[:2]) > 0.50
    alive = size_ok and (blink is not False if require_blink else True)
    return {
        "alive": bool(alive),
        "size_ok": bool(size_ok),
        "spoof_by_size": bool(spoof_by_size),
        "blink": blink,
        "mediapipe": MEDIAPIPE_OK,
    }
