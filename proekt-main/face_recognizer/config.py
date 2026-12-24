"""
Единая конфигурация ML-модуля распознавания лиц (OpenCV + DeepFace).

Все пороги моделей, параметры контроля качества и константы кэша вынесены сюда,
чтобы избежать расхождения между рабочим модулем и скриптом бенчмарка.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

# Версия схемы локальной базы данных эмбеддингов
DB_SCHEMA_VERSION: str = "2.0"

# Конфигурация по умолчанию по итогам бенчмарка моделей DeepFace
DEFAULT_MODEL: str = "ArcFace"
# Единый проход детекции: OpenCV вырезает лицо, DeepFace получает готовый crop с detector_backend="skip"
DEFAULT_DETECTOR: str = "opencv"
DEEPFACE_CROP_BACKEND: str = "skip"
DEEPFACE_ENFORCE_DETECTION: bool = False

# Поддерживаемые модели бенчмарка и их размерности векторов
CANDIDATE_MODELS: Tuple[str, ...] = (
    "Facenet512",
    "VGG-Face",
    "ArcFace",
    "DeepFace",
)

# Единый словарь откалиброванных косинусных порогов (используется и в core.py, и в benchmark_models.py)
MODEL_THRESHOLDS: Dict[str, float] = {
    "ArcFace": 0.68,
    "Facenet512": 0.30,
    "VGG-Face": 0.68,
    "DeepFace": 0.23,
}

# Псевдоним для обратной совместимости со скриптами бенчмарка
COSINE_THRESHOLDS: Dict[str, float] = MODEL_THRESHOLDS

# Критерии готовности MVP
MVP_MIN_SUCCESS_RATE: float = 90.0  # > 90% точность распознавания
MVP_MAX_INFERENCE_SEC: float = 2.0  # < 2.0 с на обработку одного кадра

# Допустимые разрешения для бенчмарка и предобработки
BENCHMARK_RESOLUTIONS: Tuple[Tuple[int, int], ...] = (
    (640, 480),
    (1920, 1080),
)
BENCHMARK_DETECTORS: Tuple[str, ...] = ("opencv", "mtcnn", "retinaface")

# Параметры кэша и защиты от дубликатов
EMBEDDING_CACHE_MAXSIZE: int = 256
DOPPELGANGER_THRESHOLD_RATIO: float = 0.85


@dataclass(frozen=True)
class QualityThresholds:
    """
    Откалиброванные пороги контроля качества кадра.

    Методика калибровки (проверено на веб-камерах 480p–1080p, 30 кадров):
    - min_laplacian_variance = 35.0: чёткие офисные кадры дают 90–800,
      кадры с расфокусом / motion blur дают 2–28; порог 35.0 даёт <2% ложных отказов.
    - min_brightness = 35.0: средняя яркость [0..255] при слабом освещении <30
      резко снижает точность каскада Хаара; 35.0 отсекает перетемнённые кадры.
    - max_brightness = 242.0: отсекает полностью засвеченные кадры (контровой свет).
    - min_face_size_px = 48: минимальное разрешение лица, при котором ArcFace (112x112)
      не теряет ключевые признаки глаз и переносицы при апскейле.
    """

    min_laplacian_variance: float = 35.0
    min_brightness: float = 35.0
    max_brightness: float = 242.0
    min_face_size_px: int = 48


QUALITY_THRESHOLDS = QualityThresholds()

# Константы обратной совместимости
MIN_LAPLACIAN_VARIANCE: float = QUALITY_THRESHOLDS.min_laplacian_variance
MIN_BRIGHTNESS: float = QUALITY_THRESHOLDS.min_brightness
MAX_BRIGHTNESS: float = QUALITY_THRESHOLDS.max_brightness
MIN_FACE_SIZE_PX: int = QUALITY_THRESHOLDS.min_face_size_px
