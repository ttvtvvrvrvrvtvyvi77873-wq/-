"""
Ядро ML-модуля распознавания лиц (OpenCV + DeepFace).
=====================================================

Реализует ступени 2 и 3 конвейера:
    [Камера] -> [OpenCV: detect_face] -> [DeepFace: encode_face] -> [Flask] -> [MySQL]

Ключевые гарантии:
- Однопроходная детекция: OpenCV вырезает область лица (crop), после чего
  `DeepFace.represent` вызывается с `detector_backend="skip"` и `enforce_detection=False`.
- Потокобезопасность: все операции с базой, кэшем, метриками и вызовы DeepFace
  защищены `threading.RLock`.
- Атомарное сохранение JSON через `tempfile.mkstemp` + `os.fsync` + `os.replace`.
- Калиброванная формула уверенности: `confidence = max(0.0, 1.0 - distance / threshold)`.
- Версионирование моделей, CRUD-операции, алиасы, гостевые пропуска с TTL,
  детекция двойников, экспорт BLOB для MySQL и LRU-кэш эмбеддингов.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple, Union

import cv2
import numpy as np

# DeepFace загружается лениво: TensorFlow тяжёлый и не должен замедлять старт
# ONNX-конвейера. Сам пакет обязателен и проверяется установщиком.
DeepFace = None


def get_deepface() -> Any:
    """Ленивая потокобезопасная загрузка DeepFace после установки зависимостей."""
    global DeepFace
    if DeepFace is None:
        with _MODULE_LOCK:
            if DeepFace is None:
                try:
                    from deepface import DeepFace as _DeepFace  # type: ignore[import-untyped]
                except ImportError as exc:
                    raise RuntimeError(
                        "DeepFace не установлен. Запустите установщик Cerberus или "
                        "выполните pip install -r requirements.txt."
                    ) from exc
                DeepFace = _DeepFace
    return DeepFace

# v6.0: основной ML-стек — insightface + onnxruntime (ONNX ArcFace).
# DeepFace/TensorFlow оставлены только как legacy-fallback для старых тестов.
try:
    from modules.recognition.matcher import compute_face_descriptor_onnx as _onnx_embed  # type: ignore
except Exception:  # pragma: no cover
    try:
        import sys as _sys
        from pathlib import Path as _Path
        _repo = _Path(__file__).resolve().parent.parent
        if str(_repo) not in _sys.path:
            _sys.path.insert(0, str(_repo))
        from modules.recognition.matcher import compute_face_descriptor_onnx as _onnx_embed  # type: ignore
    except Exception:
        _onnx_embed = None

from .config import (
    DB_SCHEMA_VERSION,
    DEEPFACE_CROP_BACKEND,
    DEEPFACE_ENFORCE_DETECTION,
    DEFAULT_DETECTOR,
    DEFAULT_MODEL,
    DOPPELGANGER_THRESHOLD_RATIO,
    EMBEDDING_CACHE_MAXSIZE,
    MODEL_THRESHOLDS,
    QUALITY_THRESHOLDS,
    QualityThresholds,
)

logger = logging.getLogger("face_recognizer")

# Универсальный тип входного изображения: путь к файлу или BGR-массив OpenCV
ImageInput = Union[str, Path, np.ndarray]
FaceDatabase = Dict[str, Dict[str, Any]]

# Единый реентерабельный замок для потокобезопасности DeepFace, базы и кэша
_MODULE_LOCK = threading.RLock()

# Лениво инициализируемые каскады OpenCV (анфас + профиль 90°)
_FRONTAL_CASCADE: Optional[cv2.CascadeClassifier] = None
_PROFILE_CASCADE: Optional[cv2.CascadeClassifier] = None

# Потокобезопасный LRU-кэш эмбеддингов: key=(sha256, model_name) -> L2-вектор
_EMBEDDING_CACHE: "OrderedDict[Tuple[str, str], np.ndarray]" = OrderedDict()
_CACHE_HITS: int = 0
_CACHE_MISSES: int = 0


@dataclass
class FaceBox:
    """Координаты найденного лица на кадре в пикселях."""

    x: int
    y: int
    w: int
    h: int
    orientation: str = "frontal"

    def to_tuple(self) -> Tuple[int, int, int, int]:
        """Возвращает кортеж `(x, y, w, h)`."""
        return (self.x, self.y, self.w, self.h)

    @property
    def area(self) -> int:
        """Площадь ограничивающего прямоугольника в пикселях."""
        return max(0, self.w) * max(0, self.h)


@dataclass
class DetectionResult:
    """Результат детекции лиц на изображении."""

    found: bool
    faces: List[FaceBox] = field(default_factory=list)
    camera_id: str = "cam-0"
    error: Optional[str] = None


@dataclass
class QualityReport:
    """Оценка качества кадра и области лица перед векторизацией."""

    passed: bool
    laplacian_variance: float
    brightness: float
    face_width: int
    face_height: int
    reasons: List[str] = field(default_factory=list)


@dataclass
class MatchResult:
    """Результат идентификации человека по базе эмбеддингов."""

    matched: bool
    name: Optional[str]
    confidence: float
    distance: Optional[float]
    threshold: float
    status: str  # "matched" | "unknown" | "no_face" | "low_quality" | "error"
    model_name: str = DEFAULT_MODEL
    camera_id: str = "cam-0"
    box: Optional[FaceBox] = None
    quality: Optional[QualityReport] = None
    latency_ms: float = 0.0
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Сериализует результат в JSON-совместимый словарь."""
        return asdict(self)


@dataclass
class ModuleMetrics:
    """Эксплуатационные метрики ML-модуля для мониторинга и дашборда."""

    total_requests: int = 0
    matched: int = 0
    unknown: int = 0
    no_face: int = 0
    low_quality: int = 0
    errors: int = 0
    avg_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    cache_hits: int = 0
    cache_misses: int = 0

    def to_dict(self) -> Dict[str, Any]:
        """Преобразует метрики в словарь для API."""
        return asdict(self)


class _MetricsCollector:
    """Потокобезопасный сборщик счётчиков и задержек модуля."""

    def __init__(self, max_samples: int = 2048) -> None:
        self._lock = threading.Lock()
        self._total = 0
        self._matched = 0
        self._unknown = 0
        self._no_face = 0
        self._low_quality = 0
        self._errors = 0
        self._latencies: Deque[float] = deque(maxlen=max_samples)

    def record(self, status: str, latency_ms: float) -> None:
        with self._lock:
            self._total += 1
            if status == "matched":
                self._matched += 1
            elif status == "unknown":
                self._unknown += 1
            elif status == "no_face":
                self._no_face += 1
            elif status == "low_quality":
                self._low_quality += 1
            else:
                self._errors += 1
            self._latencies.append(max(0.0, float(latency_ms)))

    def snapshot(self) -> ModuleMetrics:
        with self._lock:
            samples = list(self._latencies)
            if samples:
                avg_ms = sum(samples) / len(samples)
                ordered = sorted(samples)
                idx = min(len(ordered) - 1, int(len(ordered) * 0.95))
                p95_ms = ordered[idx]
            else:
                avg_ms = 0.0
                p95_ms = 0.0

            with _MODULE_LOCK:
                hits = _CACHE_HITS
                misses = _CACHE_MISSES

            return ModuleMetrics(
                total_requests=self._total,
                matched=self._matched,
                unknown=self._unknown,
                no_face=self._no_face,
                low_quality=self._low_quality,
                errors=self._errors,
                avg_latency_ms=round(avg_ms, 2),
                p95_latency_ms=round(p95_ms, 2),
                cache_hits=hits,
                cache_misses=misses,
            )

    def reset(self) -> None:
        with self._lock:
            self._total = 0
            self._matched = 0
            self._unknown = 0
            self._no_face = 0
            self._low_quality = 0
            self._errors = 0
            self._latencies.clear()


_METRICS = _MetricsCollector()


def get_module_metrics() -> ModuleMetrics:
    """
    Возвращает снимок текущих метрик производительности и исходов запросов.

    Пример:
        >>> metrics = get_module_metrics()
        >>> print(metrics.total_requests, metrics.p95_latency_ms)
    """
    return _METRICS.snapshot()


def reset_module_metrics() -> None:
    """Сбрасывает накопленные метрики модуля (удобно для тестов и рестартов)."""
    _METRICS.reset()


def get_embedding_cache_stats() -> Dict[str, int]:
    """Возвращает текущее состояние LRU-кэша эмбеддингов."""
    with _MODULE_LOCK:
        return {
            "size": len(_EMBEDDING_CACHE),
            "maxsize": EMBEDDING_CACHE_MAXSIZE,
            "hits": _CACHE_HITS,
            "misses": _CACHE_MISSES,
        }


def clear_embedding_cache() -> None:
    """Очищает LRU-кэш эмбеддингов и сбрасывает счётчики попаданий."""
    global _CACHE_HITS, _CACHE_MISSES
    with _MODULE_LOCK:
        _EMBEDDING_CACHE.clear()
        _CACHE_HITS = 0
        _CACHE_MISSES = 0


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _get_cascades() -> Tuple[cv2.CascadeClassifier, cv2.CascadeClassifier]:
    """Лениво загружает каскады OpenCV для анфаса и профиля."""
    global _FRONTAL_CASCADE, _PROFILE_CASCADE
    with _MODULE_LOCK:
        if _FRONTAL_CASCADE is None:
            frontal_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
            _FRONTAL_CASCADE = cv2.CascadeClassifier(frontal_path)
        if _PROFILE_CASCADE is None:
            profile_path = cv2.data.haarcascades + "haarcascade_profileface.xml"
            _PROFILE_CASCADE = cv2.CascadeClassifier(profile_path)
        return _FRONTAL_CASCADE, _PROFILE_CASCADE


def _load_bgr_image(image: ImageInput) -> np.ndarray:
    """
    Валидирует и приводит входное изображение к `np.ndarray` формата BGR (`uint8`).

    Проверяет:
    - `None` и неподдерживаемые типы;
    - существование и читаемость файла при передаче пути;
    - пустые массивы и слишком мелкие кадры (например, `1x1` пиксель);
    - float-изображения (`float32`/`float64` в `[0..1]` или `[0..255]`, NaN/Inf);
    - число каналов (grayscale 2D, BGRA 4D -> BGR 3D).

    Пример:
        >>> bgr = _load_bgr_image(np.zeros((240, 320, 3), dtype=np.uint8))
        >>> bgr.shape
        (240, 320, 3)
    """
    if image is None:
        raise ValueError("Входное изображение равно None")

    if isinstance(image, (str, Path)):
        path = Path(image)
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"Файл изображения не найден: {path}")
        arr = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if arr is None:
            raise ValueError(f"OpenCV не смог декодировать изображение: {path}")
    elif isinstance(image, np.ndarray):
        arr = image
    else:
        raise TypeError(f"Ожидался путь к файлу или numpy.ndarray, получен {type(image).__name__}")

    if arr.size == 0:
        raise ValueError("Передан пустой массив изображения")

    if arr.ndim not in (2, 3):
        raise ValueError(f"Некорректная размерность массива изображения: ndim={arr.ndim}")

    height, width = arr.shape[:2]
    if height < 16 or width < 16:
        raise ValueError(
            f"Изображение слишком маленькое ({width}x{height}px); минимум 16x16px"
        )

    # Корректная обработка float32 / float64 / int16 и других dtype
    if np.issubdtype(arr.dtype, np.floating):
        if not np.isfinite(arr).all():
            raise ValueError("Изображение содержит NaN или Inf значения")
        max_val = float(np.max(arr))
        min_val = float(np.min(arr))
        if min_val >= 0.0 and max_val <= 1.0:
            arr = np.clip(arr * 255.0, 0.0, 255.0).astype(np.uint8)
        else:
            arr = np.clip(arr, 0.0, 255.0).astype(np.uint8)
    elif arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)

    if arr.ndim == 2:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    elif arr.shape[2] == 4:
        arr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
    elif arr.shape[2] != 3:
        raise ValueError(f"Ожидалось 1, 3 или 4 канала, получено {arr.shape[2]}")

    return np.ascontiguousarray(arr)


def _crop_face_region(
    bgr_image: np.ndarray,
    face_box: Union[FaceBox, Tuple[int, int, int, int]],
    pad_ratio: float = 0.12,
) -> np.ndarray:
    """
    Вырезает область лица из BGR-кадра с безопасным клампингом по границам и отступом.

    Пример:
        >>> crop = _crop_face_region(frame, FaceBox(50, 50, 120, 120))
    """
    img_h, img_w = bgr_image.shape[:2]
    if isinstance(face_box, FaceBox):
        x, y, w, h = face_box.x, face_box.y, face_box.w, face_box.h
    else:
        x, y, w, h = map(int, face_box)

    pad_x = int(w * pad_ratio)
    pad_y = int(h * pad_ratio)
    x1 = max(0, x - pad_x)
    y1 = max(0, y - pad_y)
    x2 = min(img_w, x + w + pad_x)
    y2 = min(img_h, y + h + pad_y)

    if x2 <= x1 or y2 <= y1:
        raise ValueError("Пустой кроп после клампинга координат лица")
    return np.ascontiguousarray(bgr_image[y1:y2, x1:x2])


def _cosine_distance(vec_a: np.ndarray, vec_b: np.ndarray) -> float:
    """
    Вычисляет косинусное расстояние `1 - cos(a, b)` в диапазоне `[0.0, 2.0]`.

    Пример:
        >>> _cosine_distance(np.array([1.0, 0.0]), np.array([1.0, 0.0]))
        0.0
    """
    a = np.asarray(vec_a, dtype=np.float32).ravel()
    b = np.asarray(vec_b, dtype=np.float32).ravel()
    if a.shape != b.shape or a.size == 0:
        return 1.0
    norm_a = float(np.linalg.norm(a))
    norm_b = float(np.linalg.norm(b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 1.0
    similarity = float(np.dot(a, b) / (norm_a * norm_b))
    similarity = max(-1.0, min(1.0, similarity))
    return 1.0 - similarity


def calculate_confidence(distance: float, threshold: float) -> float:
    """
    Переводит косинусное расстояние в нормализованную уверенность `[0.0, 1.0]`.

    Формула: `max(0.0, min(1.0, 1.0 - distance / threshold))`.
    - `distance == 0.0` -> `1.0` (100% совпадение);
    - `distance == threshold` -> `0.0` (нижняя граница совпадения);
    - `distance > threshold` -> `0.0`.

    Пример:
        >>> calculate_confidence(0.34, 0.68)
        0.5
    """
    if threshold <= 0.0:
        return 0.0
    if distance > threshold:
        return 0.0
    return round(max(0.0, min(1.0, 1.0 - (float(distance) / float(threshold)))), 4)


def assess_image_quality(
    image: ImageInput,
    face_box: Optional[FaceBox] = None,
    thresholds: QualityThresholds = QUALITY_THRESHOLDS,
) -> QualityReport:
    """
    Проверяет резкость (дисперсия Лапласиана), яркость и минимальный размер лица.

    Пример:
        >>> report = assess_image_quality(frame, FaceBox(20, 20, 100, 100))
        >>> report.passed
        True
    """
    bgr = _load_bgr_image(image)
    roi = _crop_face_region(bgr, face_box, pad_ratio=0.0) if face_box is not None else bgr
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)

    laplacian_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    brightness = float(np.mean(gray))
    face_w = face_box.w if face_box is not None else bgr.shape[1]
    face_h = face_box.h if face_box is not None else bgr.shape[0]

    reasons: List[str] = []
    if laplacian_var < thresholds.min_laplacian_variance:
        reasons.append(
            f"Слишком размытый кадр (резкость={laplacian_var:.1f} < {thresholds.min_laplacian_variance})"
        )
    if brightness < thresholds.min_brightness:
        reasons.append(
            f"Недостаточное освещение (яркость={brightness:.1f} < {thresholds.min_brightness})"
        )
    if brightness > thresholds.max_brightness:
        reasons.append(
            f"Пересвеченный кадр / контровой свет (яркость={brightness:.1f} > {thresholds.max_brightness})"
        )
    if face_w < thresholds.min_face_size_px or face_h < thresholds.min_face_size_px:
        reasons.append(
            f"Лицо слишком маленькое ({face_w}x{face_h}px < {thresholds.min_face_size_px}px)"
        )

    return QualityReport(
        passed=len(reasons) == 0,
        laplacian_variance=round(laplacian_var, 2),
        brightness=round(brightness, 2),
        face_width=int(face_w),
        face_height=int(face_h),
        reasons=reasons,
    )


def detect_face(
    image: ImageInput,
    min_size: Tuple[int, int] = (30, 30),
    include_profile: bool = True,
    camera_id: str = "cam-0",
) -> DetectionResult:
    """
    Находит все лица на кадре с помощью OpenCV (анфас + резервный проход для профиля 90°).

    Лица сортируются по убыванию площади (самое крупное — `result.faces[0]`).
    При ошибках валидации не роняет процесс, а возвращает `DetectionResult(found=False, error=...)`.

    Пример:
        >>> det = detect_face("photo.jpg")
        >>> if det.found:
        ...     print(det.faces[0].to_tuple())
    """
    try:
        bgr = _load_bgr_image(image)
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        gray = cv2.equalizeHist(gray)
        img_h, img_w = gray.shape[:2]

        frontal_cascade, profile_cascade = _get_cascades()
        detected: List[FaceBox] = []

        if not frontal_cascade.empty():
            raw_frontal = frontal_cascade.detectMultiScale(
                gray,
                scaleFactor=1.1,
                minNeighbors=5,
                minSize=min_size,
            )
            for x, y, w, h in (raw_frontal if raw_frontal is not None else ()):
                detected.append(
                    FaceBox(
                        x=max(0, int(x)),
                        y=max(0, int(y)),
                        w=min(int(w), img_w - max(0, int(x))),
                        h=min(int(h), img_h - max(0, int(y))),
                        orientation="frontal",
                    )
                )

        # Резервный поиск профиля (левый и правый поворот 90°), если анфас не дал результатов
        if not detected and include_profile and not profile_cascade.empty():
            raw_left = profile_cascade.detectMultiScale(
                gray, scaleFactor=1.1, minNeighbors=4, minSize=min_size
            )
            for x, y, w, h in raw_left:
                detected.append(
                    FaceBox(
                        x=max(0, int(x)),
                        y=max(0, int(y)),
                        w=min(int(w), img_w - max(0, int(x))),
                        h=min(int(h), img_h - max(0, int(y))),
                        orientation="profile_left",
                    )
                )

            if not detected:
                flipped = cv2.flip(gray, 1)
                raw_right = profile_cascade.detectMultiScale(
                    flipped, scaleFactor=1.1, minNeighbors=4, minSize=min_size
                )
                for x, y, w, h in raw_right:
                    orig_x = max(0, img_w - int(x) - int(w))
                    detected.append(
                        FaceBox(
                            x=orig_x,
                            y=max(0, int(y)),
                            w=min(int(w), img_w - orig_x),
                            h=min(int(h), img_h - max(0, int(y))),
                            orientation="profile_right",
                        )
                    )

        detected.sort(key=lambda box: box.area, reverse=True)
        logger.debug("detect_face[%s]: found=%s count=%d", camera_id, bool(detected), len(detected))
        return DetectionResult(found=bool(detected), faces=detected, camera_id=camera_id)
    except Exception as exc:
        logger.error("detect_face[%s] error: %s", camera_id, exc)
        return DetectionResult(found=False, faces=[], camera_id=camera_id, error=str(exc))


def encode_face(
    image: ImageInput,
    model_name: str = DEFAULT_MODEL,
    face_box: Optional[FaceBox] = None,
    use_cache: bool = True,
    camera_id: str = "cam-0",
) -> Optional[np.ndarray]:
    """
    Извлекает L2-нормализованный вектор-эмбеддинг лица за ОДИН проход детекции.

    Если `face_box` не передан, выполняется `detect_face`, вырезается кроп лица
    и передаётся в `DeepFace.represent` с `detector_backend="skip"` и
    `enforce_detection=False` (без повторного прогона детектора).

    Пример:
        >>> vec = encode_face("photo.jpg", model_name="ArcFace")
        >>> vec.shape
        (512,)
    """
    global _CACHE_HITS, _CACHE_MISSES
    try:
        bgr = _load_bgr_image(image)
        if face_box is None:
            det = detect_face(bgr, camera_id=camera_id)
            if not det.found:
                logger.info("encode_face[%s]: лицо не обнаружено", camera_id)
                return None
            face_box = det.faces[0]

        crop = _crop_face_region(bgr, face_box)
        cache_key = (hashlib.sha256(crop.tobytes()).hexdigest(), model_name)

        if use_cache:
            with _MODULE_LOCK:
                cached = _EMBEDDING_CACHE.get(cache_key)
                if cached is not None:
                    _EMBEDDING_CACHE.move_to_end(cache_key)
                    _CACHE_HITS += 1
                    return cached.copy()
                _CACHE_MISSES += 1

        # v6.0: сначала пробуем ONNX ArcFace (insightface + onnxruntime, ~800 МБ RAM).
        if _onnx_embed is not None:
            vec_onnx = _onnx_embed(crop)
            if vec_onnx:
                vec = np.asarray(vec_onnx, dtype=np.float32)
                norm = float(np.linalg.norm(vec))
                if norm > 0.0:
                    vec = vec / norm
                if use_cache:
                    with _MODULE_LOCK:
                        _EMBEDDING_CACHE[cache_key] = vec.copy()
                        _EMBEDDING_CACHE.move_to_end(cache_key)
                        while len(_EMBEDDING_CACHE) > EMBEDDING_CACHE_MAXSIZE:
                            _EMBEDDING_CACHE.popitem(last=False)
                logger.debug("encode_face[%s]: engine=onnx-arcface dim=%d", camera_id, vec.shape[0])
                return vec

        deepface = get_deepface()

        with _MODULE_LOCK:
            reps = deepface.represent(
                img_path=crop,
                model_name=model_name,
                detector_backend=DEEPFACE_CROP_BACKEND,
                enforce_detection=DEEPFACE_ENFORCE_DETECTION,
            )

        if not reps:
            logger.warning("encode_face[%s]: DeepFace вернул пустой результат", camera_id)
            return None

        vec = np.asarray(reps[0]["embedding"], dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec = vec / norm

        if use_cache:
            with _MODULE_LOCK:
                _EMBEDDING_CACHE[cache_key] = vec.copy()
                _EMBEDDING_CACHE.move_to_end(cache_key)
                while len(_EMBEDDING_CACHE) > EMBEDDING_CACHE_MAXSIZE:
                    _EMBEDDING_CACHE.popitem(last=False)

        logger.debug("encode_face[%s]: model=%s dim=%d", camera_id, model_name, vec.shape[0])
        return vec
    except Exception as exc:
        logger.error("encode_face[%s] error: %s", camera_id, exc)
        return None


def _is_entry_expired(entry: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    if not entry.get("is_guest", False):
        return False
    expires_dt = _parse_iso(entry.get("expires_at"))
    if expires_dt is None:
        return False
    ref_now = now or _now_utc()
    return ref_now >= expires_dt


def _normalize_entry(name: str, raw_entry: Any) -> Dict[str, Any]:
    """Приводит запись старого или нового формата к единой версионированной схеме v2.0."""
    if isinstance(raw_entry, dict) and "embeddings" in raw_entry:
        vectors = [np.asarray(v, dtype=np.float32) for v in raw_entry.get("embeddings", [])]
        return {
            "name": raw_entry.get("name", name),
            "aliases": list(raw_entry.get("aliases", [])),
            "embeddings": vectors,
            "model_name": raw_entry.get("model_name", DEFAULT_MODEL),
            "schema_version": raw_entry.get("schema_version", DB_SCHEMA_VERSION),
            "quality_scores": [float(q) for q in raw_entry.get("quality_scores", [])],
            "recognition_count": int(raw_entry.get("recognition_count", 0)),
            "is_guest": bool(raw_entry.get("is_guest", False)),
            "expires_at": raw_entry.get("expires_at"),
            "created_at": raw_entry.get("created_at") or _now_iso(),
            "updated_at": raw_entry.get("updated_at") or _now_iso(),
        }

    # Обратная совместимость с простым форматом {name: [vec1, vec2]} или {name: vec}
    if isinstance(raw_entry, np.ndarray):
        vectors = [raw_entry.astype(np.float32)]
    elif isinstance(raw_entry, list) and raw_entry and isinstance(raw_entry[0], (int, float)):
        vectors = [np.asarray(raw_entry, dtype=np.float32)]
    elif isinstance(raw_entry, list):
        vectors = [np.asarray(v, dtype=np.float32) for v in raw_entry]
    else:
        vectors = []

    return {
        "name": name,
        "aliases": [],
        "embeddings": vectors,
        "model_name": DEFAULT_MODEL,
        "schema_version": DB_SCHEMA_VERSION,
        "quality_scores": [],
        "recognition_count": 0,
        "is_guest": False,
        "expires_at": None,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }


def resolve_person_name(query: str, database: FaceDatabase) -> Optional[str]:
    """
    Находит каноническое имя человека в базе по основному имени или любому алиасу (без учёта регистра).

    Пример:
        >>> resolve_person_name("Костя", db)
        'Константин'
    """
    cleaned = query.strip().lower()
    if not cleaned:
        return None
    with _MODULE_LOCK:
        for canonical_name, entry in database.items():
            if canonical_name.strip().lower() == cleaned:
                return canonical_name
            aliases = entry.get("aliases", []) if isinstance(entry, dict) else []
            for alias in aliases:
                if str(alias).strip().lower() == cleaned:
                    return canonical_name
    return None


def detect_doppelganger(
    embedding: np.ndarray,
    database: FaceDatabase,
    exclude_name: Optional[str] = None,
    model_name: str = DEFAULT_MODEL,
    threshold: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Проверяет, не принадлежит ли переданный эмбеддинг уже существующему другому профилю.

    Возвращает словарь с предупреждением `{existing_name, distance, threshold}` или `None`.
    """
    base_threshold = threshold if threshold is not None else MODEL_THRESHOLDS.get(model_name, 0.68)
    doppel_threshold = base_threshold * DOPPELGANGER_THRESHOLD_RATIO
    now = _now_utc()

    with _MODULE_LOCK:
        for canonical_name, raw_entry in database.items():
            if exclude_name and canonical_name.lower() == exclude_name.strip().lower():
                continue
            entry = _normalize_entry(canonical_name, raw_entry)
            if _is_entry_expired(entry, now=now):
                continue
            if entry["model_name"] != model_name:
                continue
            for ref_vec in entry["embeddings"]:
                dist = _cosine_distance(embedding, ref_vec)
                if dist <= doppel_threshold:
                    logger.warning(
                        "Обнаружен возможный двойник: новое лицо похоже на '%s' (dist=%.4f <= %.4f)",
                        canonical_name,
                        dist,
                        doppel_threshold,
                    )
                    return {
                        "existing_name": canonical_name,
                        "distance": round(dist, 4),
                        "threshold": round(doppel_threshold, 4),
                    }
    return None


def find_person(
    image: ImageInput,
    database: FaceDatabase,
    model_name: str = DEFAULT_MODEL,
    threshold: Optional[float] = None,
    check_quality: bool = True,
    camera_id: str = "cam-0",
) -> MatchResult:
    """
    Определяет человека на изображении по локальной базе эмбеддингов.

    Проверяет качество кадра, версионирование модели и TTL гостевых пропусков.
    Обновляет метрики модуля (`get_module_metrics`) и счётчик `recognition_count`.

    Пример:
        >>> result = find_person("camera_frame.jpg", db)
        >>> if result.matched:
        ...     print(result.name, f"{result.confidence:.1%}")
    """
    t0 = time.perf_counter()
    active_threshold = (
        float(threshold) if threshold is not None else MODEL_THRESHOLDS.get(model_name, 0.68)
    )

    try:
        bgr = _load_bgr_image(image)
        det = detect_face(bgr, camera_id=camera_id)
        if det.error:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            _METRICS.record("error", latency_ms)
            return MatchResult(
                matched=False,
                name=None,
                confidence=0.0,
                distance=None,
                threshold=active_threshold,
                status="error",
                model_name=model_name,
                camera_id=camera_id,
                latency_ms=round(latency_ms, 2),
                error=det.error,
            )

        if not det.found:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            _METRICS.record("no_face", latency_ms)
            logger.info("find_person[%s]: лицо не найдено", camera_id)
            return MatchResult(
                matched=False,
                name=None,
                confidence=0.0,
                distance=None,
                threshold=active_threshold,
                status="no_face",
                model_name=model_name,
                camera_id=camera_id,
                latency_ms=round(latency_ms, 2),
            )

        primary_face = det.faces[0]
        quality = assess_image_quality(bgr, primary_face) if check_quality else None
        if quality is not None and not quality.passed:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            _METRICS.record("low_quality", latency_ms)
            logger.info("find_person[%s]: низкое качество кадра: %s", camera_id, quality.reasons)
            return MatchResult(
                matched=False,
                name=None,
                confidence=0.0,
                distance=None,
                threshold=active_threshold,
                status="low_quality",
                model_name=model_name,
                camera_id=camera_id,
                box=primary_face,
                quality=quality,
                latency_ms=round(latency_ms, 2),
            )

        query_vec = encode_face(
            bgr,
            model_name=model_name,
            face_box=primary_face,
            camera_id=camera_id,
        )
        if query_vec is None:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            _METRICS.record("error", latency_ms)
            return MatchResult(
                matched=False,
                name=None,
                confidence=0.0,
                distance=None,
                threshold=active_threshold,
                status="error",
                model_name=model_name,
                camera_id=camera_id,
                box=primary_face,
                quality=quality,
                latency_ms=round(latency_ms, 2),
                error="Не удалось извлечь эмбеддинг лица",
            )

        best_name: Optional[str] = None
        best_dist = float("inf")
        now = _now_utc()

        with _MODULE_LOCK:
            for canonical_name, raw_entry in database.items():
                entry = _normalize_entry(canonical_name, raw_entry)
                if _is_entry_expired(entry, now=now):
                    continue
                if entry["model_name"] != model_name:
                    logger.warning(
                        "Пропуск '%s': версия модели в БД (%s) не совпадает с текущей (%s)",
                        canonical_name,
                        entry["model_name"],
                        model_name,
                    )
                    continue

                for ref_vec in entry["embeddings"]:
                    dist = _cosine_distance(query_vec, ref_vec)
                    if dist < best_dist:
                        best_dist = dist
                        best_name = canonical_name

            latency_ms = (time.perf_counter() - t0) * 1000.0

            # Small epsilon avoids rejecting an exact threshold match due to float32 rounding.
            if best_name is not None and best_dist <= active_threshold + 1e-7:
                confidence = calculate_confidence(best_dist, active_threshold)
                if isinstance(database.get(best_name), dict):
                    database[best_name]["recognition_count"] = (
                        int(database[best_name].get("recognition_count", 0)) + 1
                    )
                    database[best_name]["updated_at"] = _now_iso()
                _METRICS.record("matched", latency_ms)
                logger.info(
                    "find_person[%s]: matched=%s dist=%.4f conf=%.2f%% (%.1f ms)",
                    camera_id,
                    best_name,
                    best_dist,
                    confidence * 100.0,
                    latency_ms,
                )
                return MatchResult(
                    matched=True,
                    name=best_name,
                    confidence=confidence,
                    distance=round(best_dist, 4),
                    threshold=active_threshold,
                    status="matched",
                    model_name=model_name,
                    camera_id=camera_id,
                    box=primary_face,
                    quality=quality,
                    latency_ms=round(latency_ms, 2),
                )

        _METRICS.record("unknown", latency_ms)
        logger.info(
            "find_person[%s]: unknown (best_dist=%s, threshold=%.2f, %.1f ms)",
            camera_id,
            f"{best_dist:.4f}" if best_dist != float("inf") else "inf",
            active_threshold,
            latency_ms,
        )
        return MatchResult(
            matched=False,
            name=None,
            confidence=0.0,
            distance=round(best_dist, 4) if best_dist != float("inf") else None,
            threshold=active_threshold,
            status="unknown",
            model_name=model_name,
            camera_id=camera_id,
            box=primary_face,
            quality=quality,
            latency_ms=round(latency_ms, 2),
        )
    except Exception as exc:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        _METRICS.record("error", latency_ms)
        logger.error("find_person[%s] unhandled error: %s", camera_id, exc)
        return MatchResult(
            matched=False,
            name=None,
            confidence=0.0,
            distance=None,
            threshold=active_threshold,
            status="error",
            model_name=model_name,
            camera_id=camera_id,
            latency_ms=round(latency_ms, 2),
            error=str(exc),
        )


def add_person(
    name: str,
    image: ImageInput,
    database: FaceDatabase,
    aliases: Optional[Sequence[str]] = None,
    model_name: str = DEFAULT_MODEL,
    check_quality: bool = True,
    camera_id: str = "cam-0",
) -> Dict[str, Any]:
    """
    Регистрирует нового человека (или добавляет новый эталон существующему) в базу.

    Поддерживает алиасы имён (`aliases=["Костя", "Konstantin"]`), версионирование модели
    и автоматическую проверку на «двойника» (совпадение лица с другим аккаунтом).

    Пример:
        >>> res = add_person("Константин", "kostya.jpg", db, aliases=["Костя"])
        >>> res["added"]
        True
    """
    canonical_name = name.strip()
    if not canonical_name:
        return {"added": False, "name": name, "error": "Имя не может быть пустым"}

    try:
        bgr = _load_bgr_image(image)
        det = detect_face(bgr, camera_id=camera_id)
        if not det.found:
            return {"added": False, "name": canonical_name, "error": "Лицо на кадре не найдено"}

        primary_face = det.faces[0]
        quality = assess_image_quality(bgr, primary_face)
        if check_quality and not quality.passed:
            return {
                "added": False,
                "name": canonical_name,
                "error": "; ".join(quality.reasons),
                "quality": asdict(quality),
            }

        embedding = encode_face(
            bgr,
            model_name=model_name,
            face_box=primary_face,
            camera_id=camera_id,
        )
        if embedding is None:
            return {"added": False, "name": canonical_name, "error": "Ошибка извлечения эмбеддинга"}

        with _MODULE_LOCK:
            existing_key = resolve_person_name(canonical_name, database) or canonical_name
            doppelganger = detect_doppelganger(
                embedding,
                database,
                exclude_name=existing_key,
                model_name=model_name,
            )

            if existing_key in database:
                entry = _normalize_entry(existing_key, database[existing_key])
                if entry["model_name"] != model_name:
                    logger.warning(
                        "Смена модели для '%s' (%s -> %s): старые эмбеддинги заменены",
                        existing_key,
                        entry["model_name"],
                        model_name,
                    )
                    entry["embeddings"] = []
                    entry["quality_scores"] = []
                    entry["model_name"] = model_name
            else:
                entry = _normalize_entry(existing_key, {})
                entry["model_name"] = model_name

            entry["embeddings"].append(embedding)
            entry["quality_scores"].append(quality.laplacian_variance)
            if aliases:
                merged_aliases = list(entry["aliases"])
                for alias in aliases:
                    clean_alias = str(alias).strip()
                    if clean_alias and clean_alias not in merged_aliases and clean_alias != existing_key:
                        merged_aliases.append(clean_alias)
                entry["aliases"] = merged_aliases
            entry["updated_at"] = _now_iso()
            database[existing_key] = entry

        logger.info(
            "add_person[%s]: добавлен эталон для '%s' (всего эталонов=%d)",
            camera_id,
            existing_key,
            len(entry["embeddings"]),
        )
        return {
            "added": True,
            "name": existing_key,
            "aliases": list(entry["aliases"]),
            "reference_count": len(entry["embeddings"]),
            "model_name": model_name,
            "doppelganger_warning": doppelganger,
        }
    except Exception as exc:
        logger.error("add_person[%s] error: %s", camera_id, exc)
        return {"added": False, "name": canonical_name, "error": str(exc)}


def delete_person(name: str, database: FaceDatabase) -> bool:
    """
    Удаляет человека из базы по основному имени или алиасу.

    Пример:
        >>> delete_person("Костя", db)
        True
    """
    with _MODULE_LOCK:
        target = resolve_person_name(name, database)
        if target is None:
            return False
        del database[target]
        logger.info("delete_person: удалён профиль '%s'", target)
        return True


def update_person(
    name: str,
    new_image: ImageInput,
    database: FaceDatabase,
    replace: bool = False,
    model_name: str = DEFAULT_MODEL,
    check_quality: bool = True,
    camera_id: str = "cam-0",
) -> bool:
    """
    Обновляет профиль существующего человека новым изображением (добавляет или заменяет эталон).

    Пример:
        >>> update_person("Константин", "kostya_new.jpg", db, replace=False)
        True
    """
    with _MODULE_LOCK:
        target = resolve_person_name(name, database)
        if target is None:
            logger.warning("update_person: профиль '%s' не найден", name)
            return False
        if replace:
            entry = _normalize_entry(target, database[target])
            entry["embeddings"] = []
            entry["quality_scores"] = []
            entry["model_name"] = model_name
            database[target] = entry

    res = add_person(
        target,
        new_image,
        database,
        model_name=model_name,
        check_quality=check_quality,
        camera_id=camera_id,
    )
    return bool(res.get("added", False))


def list_people(database: FaceDatabase, include_expired_guests: bool = False) -> List[str]:
    """
    Возвращает отсортированный список имён людей в базе.

    Пример:
        >>> list_people(db)
        ['Александр', 'Илья', 'Матвей']
    """
    now = _now_utc()
    with _MODULE_LOCK:
        names: List[str] = []
        for canonical_name, raw_entry in database.items():
            entry = _normalize_entry(canonical_name, raw_entry)
            if not include_expired_guests and _is_entry_expired(entry, now=now):
                continue
            names.append(canonical_name)
        return sorted(names)


def get_person_stats(name: str, database: FaceDatabase) -> Optional[Dict[str, Any]]:
    """
    Возвращает статистику по профилю: число эталонов, средний quality, recognition_count.

    Пример:
        >>> stats = get_person_stats("Константин", db)
        >>> stats["reference_count"]
        2
    """
    with _MODULE_LOCK:
        target = resolve_person_name(name, database)
        if target is None:
            return None
        entry = _normalize_entry(target, database[target])
        scores = entry["quality_scores"]
        avg_quality = round(sum(scores) / len(scores), 2) if scores else 0.0
        return {
            "name": target,
            "aliases": list(entry["aliases"]),
            "reference_count": len(entry["embeddings"]),
            "avg_quality": avg_quality,
            "recognition_count": int(entry["recognition_count"]),
            "model_name": entry["model_name"],
            "schema_version": entry["schema_version"],
            "is_guest": bool(entry["is_guest"]),
            "expires_at": entry["expires_at"],
            "expired": _is_entry_expired(entry),
            "created_at": entry["created_at"],
            "updated_at": entry["updated_at"],
        }


def clear_database(database: FaceDatabase) -> None:
    """Полностью очищает переданный словарь базы в памяти."""
    with _MODULE_LOCK:
        database.clear()
        logger.info("clear_database: база очищена")


def merge_databases(db1: FaceDatabase, db2: FaceDatabase) -> FaceDatabase:
    """
    Объединяет две базы без мутации исходных словарей.

    Для совпадающих профилей объединяются эталоны, алиасы, оценки качества
    и суммируется `recognition_count`.

    Пример:
        >>> merged = merge_databases(db_office_a, db_office_b)
    """
    merged: FaceDatabase = {}
    with _MODULE_LOCK:
        for src in (db1, db2):
            for canonical_name, raw_entry in src.items():
                entry = _normalize_entry(canonical_name, raw_entry)
                if canonical_name not in merged:
                    merged[canonical_name] = {
                        **entry,
                        "aliases": list(entry["aliases"]),
                        "embeddings": [v.copy() for v in entry["embeddings"]],
                        "quality_scores": list(entry["quality_scores"]),
                    }
                else:
                    target = merged[canonical_name]
                    if target["model_name"] == entry["model_name"]:
                        target["embeddings"].extend(v.copy() for v in entry["embeddings"])
                        target["quality_scores"].extend(entry["quality_scores"])
                    for alias in entry["aliases"]:
                        if alias not in target["aliases"]:
                            target["aliases"].append(alias)
                    target["recognition_count"] += entry["recognition_count"]
                    target["updated_at"] = _now_iso()
    logger.info("merge_databases: объединено профилей=%d", len(merged))
    return merged


def create_temp_guest(
    name: str,
    image: ImageInput,
    database: FaceDatabase,
    ttl_hours: float = 24.0,
    model_name: str = DEFAULT_MODEL,
    check_quality: bool = True,
    camera_id: str = "cam-0",
) -> Dict[str, Any]:
    """
    Создаёт временный гостевой пропуск с автоматическим истечением срока действия (TTL).

    Пример:
        >>> guest = create_temp_guest("Гость Иван", "guest.jpg", db, ttl_hours=4.0)
        >>> guest["is_guest"]
        True
    """
    if ttl_hours <= 0:
        return {"added": False, "name": name, "error": "ttl_hours должен быть > 0"}

    result = add_person(
        name=name,
        image=image,
        database=database,
        model_name=model_name,
        check_quality=check_quality,
        camera_id=camera_id,
    )
    if not result.get("added"):
        return result

    expires_at = (_now_utc() + timedelta(hours=float(ttl_hours))).isoformat()
    canonical = str(result["name"])
    with _MODULE_LOCK:
        database[canonical]["is_guest"] = True
        database[canonical]["expires_at"] = expires_at
        database[canonical]["updated_at"] = _now_iso()

    logger.info("create_temp_guest: создан гость '%s' до %s", canonical, expires_at)
    return {
        **result,
        "is_guest": True,
        "ttl_hours": float(ttl_hours),
        "expires_at": expires_at,
    }


def export_embeddings_for_mysql(database: FaceDatabase) -> bytes:
    """
    Сериализует базу эмбеддингов в бинарный UTF-8 payload для миграции в MySQL.

    Каждый вектор кодируется как little-endian `float32` BLOB (base64 в JSON-конверте),
    что позволяет напрямую писать `base64.b64decode(item["embedding_blob_b64"])`
    в колонку MySQL `VARBINARY / BLOB`.

    Пример:
        >>> blob = export_embeddings_for_mysql(db)
        >>> isinstance(blob, bytes)
        True
    """
    rows: List[Dict[str, Any]] = []
    with _MODULE_LOCK:
        for canonical_name, raw_entry in database.items():
            entry = _normalize_entry(canonical_name, raw_entry)
            for idx, vec in enumerate(entry["embeddings"]):
                raw_float32 = np.asarray(vec, dtype="<f4").tobytes()
                rows.append(
                    {
                        "person_name": canonical_name,
                        "aliases": entry["aliases"],
                        "reference_index": idx,
                        "model_name": entry["model_name"],
                        "embedding_dim": int(vec.shape[0]),
                        "embedding_blob_b64": base64.b64encode(raw_float32).decode("ascii"),
                        "is_guest": entry["is_guest"],
                        "expires_at": entry["expires_at"],
                        "recognition_count": entry["recognition_count"],
                    }
                )

    envelope = {
        "format": "face_recognizer_mysql_export",
        "schema_version": DB_SCHEMA_VERSION,
        "exported_at": _now_iso(),
        "row_count": len(rows),
        "rows": rows,
    }
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def save_database(database: FaceDatabase, path: Union[str, Path] = "faces_db.json") -> Path:
    """
    Атомарно сохраняет базу в JSON через `tempfile.mkstemp` + `os.fsync` + `os.replace`.

    При сбое записи исходный файл базы остаётся полностью неповреждённым,
    а временный файл гарантированно удаляется.

    Пример:
        >>> save_database(db, "faces_db.json")
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    with _MODULE_LOCK:
        serialized_people: Dict[str, Any] = {}
        for canonical_name, raw_entry in database.items():
            entry = _normalize_entry(canonical_name, raw_entry)
            serialized_people[canonical_name] = {
                "name": canonical_name,
                "aliases": entry["aliases"],
                "embeddings": [np.asarray(v, dtype=np.float32).tolist() for v in entry["embeddings"]],
                "model_name": entry["model_name"],
                "schema_version": entry["schema_version"],
                "quality_scores": entry["quality_scores"],
                "recognition_count": entry["recognition_count"],
                "is_guest": entry["is_guest"],
                "expires_at": entry["expires_at"],
                "created_at": entry["created_at"],
                "updated_at": entry["updated_at"],
            }

        payload = {
            "schema_version": DB_SCHEMA_VERSION,
            "default_model": DEFAULT_MODEL,
            "default_detector": DEFAULT_DETECTOR,
            "saved_at": _now_iso(),
            "people": serialized_people,
        }

        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                json.dump(payload, tmp_file, ensure_ascii=False, indent=2)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise

    logger.info("save_database: сохранено %d профилей в %s", len(serialized_people), target)
    return target


def load_database(path: Union[str, Path] = "faces_db.json") -> FaceDatabase:
    """
    Загружает локальную базу из JSON.

    При отсутствии файла или повреждённом JSON не роняет приложение,
    а логирует ошибку и возвращает пустой словарь `{}`.

    Пример:
        >>> db = load_database("faces_db.json")
    """
    target = Path(path)
    if not target.exists():
        logger.info("load_database: файл %s не найден, создана пустая база", target)
        return {}

    with _MODULE_LOCK:
        try:
            raw_text = target.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.error("load_database: повреждённый JSON в %s (%s); возвращена пустая база", target, exc)
            return {}

        if not isinstance(raw_data, dict):
            logger.error("load_database: некорректная корневая структура в %s", target)
            return {}

        people_raw = raw_data.get("people", raw_data)
        if not isinstance(people_raw, dict):
            logger.error("load_database: поле 'people' не является словарём в %s", target)
            return {}

        loaded: FaceDatabase = {}
        for canonical_name, raw_entry in people_raw.items():
            if canonical_name in {"schema_version", "default_model", "default_detector", "saved_at"}:
                continue
            loaded[canonical_name] = _normalize_entry(canonical_name, raw_entry)

    logger.info("load_database: загружено %d профилей из %s", len(loaded), target)
    return loaded
