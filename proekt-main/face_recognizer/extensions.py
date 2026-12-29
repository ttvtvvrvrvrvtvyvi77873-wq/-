"""
Архитектурные расширения ML-модуля (Блок 5).
============================================

Опциональные функции и контракты интеграции, заложенные поверх ядра `core.py`
без изменения его внутреннего конвейера:
- 5.1  `analyze_emotion`       — анализ эмоций через DeepFace
- 5.2  `liveness_check`        — базовая проверка живости (моргание + текстура)
- 5.3  `greet`                 — локальное приветствие + опциональный TTS (`pyttsx3`)
- 5.4  `unknown_face_alert`    — алерт о неизвестном человеке в кадре
- 5.5  `on_recognized`         — сигнал для СКУД / турникета (`OPEN` / `DENY` / `ALERT`)
- 5.6  `count_faces_in_frame`  — подсчёт людей в кадре
- 5.7  `analyze_attire`        — опциональный хук проверки дресс-кода / формы
- 5.8  `detect_fall`           — базовый хук детекции падения по геометрии кадра
- 5.9  `get_first_seen_today`  — первое появление сотрудника за текущие сутки
- 5.10 `get_module_metrics`    — экспорт метрик (из `core.py`)
- 5.11 `generate_openapi_spec` — генерация OpenAPI 3.1.0 спецификации
- 5.12 `to_pwa_response`       — стабильный офлайн-контракт для PWA-фронтенда
- 5.13 `camera_id`             — сквозная поддержка нескольких камер
- 5.14 LRU-кэш эмбеддингов     — реализован в `core.py`
- 5.15 `log_event`             — потокобезопасный аудит-лог распознаваний
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

import cv2
import numpy as np

from .config import DB_SCHEMA_VERSION, DEFAULT_MODEL
from .core import (
    get_deepface,
    FaceDatabase,
    ImageInput,
    MatchResult,
    _crop_face_region,
    _load_bgr_image,
    assess_image_quality,
    detect_face,
    find_person,
)

logger = logging.getLogger("face_recognizer.extensions")

_AUDIT_LOCK = threading.Lock()
_EMOTION_LOCK = threading.Lock()
_AUDIT_LOG: List[Dict[str, Any]] = []
_EYE_CASCADE: Optional[cv2.CascadeClassifier] = None


class Signal(str, Enum):
    """Управляющий сигнал для контроллера турникета / СКУД."""

    OPEN = "OPEN"
    DENY = "DENY"
    ALERT = "ALERT"


@dataclass
class EmotionResult:
    """Результат анализа эмоций на лице."""

    dominant_emotion: str
    scores: Dict[str, float] = field(default_factory=dict)
    camera_id: str = "cam-0"
    available: bool = True
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class LivenessResult:
    """Результат проверки живости лица (защита от фото-спуфинга)."""

    is_live: bool
    score: float
    blink_detected: bool
    eyes_detected: int
    reason: str
    camera_id: str = "cam-0"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AlertResult:
    """Результат проверки кадра на присутствие неизвестного человека."""

    triggered: bool
    severity: str  # "none" | "warning" | "high"
    message: str
    camera_id: str = "cam-0"
    match: Optional[MatchResult] = None
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AuditEvent:
    """Запись аудит-лога распознаваний."""

    name: Optional[str]
    confidence: float
    timestamp: str
    camera_id: str
    emotion: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _get_eye_cascade() -> cv2.CascadeClassifier:
    global _EYE_CASCADE
    if _EYE_CASCADE is None:
        _EYE_CASCADE = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_eye.xml")
    return _EYE_CASCADE


def analyze_emotion(
    image: ImageInput,
    camera_id: str = "cam-0",
    face_box: Optional[Any] = None,
) -> EmotionResult:
    """
    Определяет доминирующую эмоцию человека через `DeepFace.analyze(actions=['emotion'])`.

    Пример:
        >>> emo = analyze_emotion("frame.jpg", camera_id="entrance-1")
        >>> emo.dominant_emotion
        'happy'
    """
    try:
        bgr = _load_bgr_image(image)
        if face_box is None:
            det = detect_face(bgr, camera_id=camera_id)
            if not det.found:
                return EmotionResult(
                    dominant_emotion="unknown",
                    camera_id=camera_id,
                    available=False,
                    error="Лицо не найдено",
                )
            face_box = det.faces[0]

        crop = _crop_face_region(bgr, face_box)
        deepface = get_deepface()
        # DeepFace/TensorFlow не запускаем параллельно на нескольких камерах:
        # это снижает пики RAM и избегает конкурентной инициализации модели.
        with _EMOTION_LOCK:
            analysis = deepface.analyze(
                img_path=crop,
                actions=["emotion"],
                detector_backend="skip",
                enforce_detection=False,
            )
        item = analysis[0] if isinstance(analysis, list) else analysis
        raw_scores = item.get("emotion", {})
        scores = {str(k): round(float(v), 2) for k, v in raw_scores.items()}
        dominant = str(item.get("dominant_emotion", "neutral"))
        return EmotionResult(
            dominant_emotion=dominant,
            scores=scores,
            camera_id=camera_id,
            available=True,
        )
    except Exception as exc:
        logger.warning("analyze_emotion[%s] fallback: %s", camera_id, exc)
        return EmotionResult(
            dominant_emotion="unknown",
            camera_id=camera_id,
            available=False,
            error=str(exc),
        )


def liveness_check(
    image: ImageInput,
    prev_image: Optional[ImageInput] = None,
    camera_id: str = "cam-0",
) -> LivenessResult:
    """
    Базовая проверка живости (liveness detection): детекция глаз, факта моргания
    между соседними кадрами и микротекстуры кожи (защита от распечатанного фото).

    Пример:
        >>> live = liveness_check(frame_now, prev_image=frame_prev)
        >>> live.is_live
        True
    """
    try:
        bgr = _load_bgr_image(image)
        det = detect_face(bgr, camera_id=camera_id)
        if not det.found:
            return LivenessResult(
                is_live=False,
                score=0.0,
                blink_detected=False,
                eyes_detected=0,
                reason="Лицо не обнаружено",
                camera_id=camera_id,
            )

        crop = _crop_face_region(bgr, det.faces[0], pad_ratio=0.0)
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        quality = assess_image_quality(bgr, det.faces[0])

        eye_cascade = _get_eye_cascade()
        eyes_now = (
            len(eye_cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=3))
            if not eye_cascade.empty()
            else 0
        )

        blink_detected = False
        if prev_image is not None:
            prev_bgr = _load_bgr_image(prev_image)
            prev_det = detect_face(prev_bgr, camera_id=camera_id)
            if prev_det.found and not eye_cascade.empty():
                prev_crop = _crop_face_region(prev_bgr, prev_det.faces[0], pad_ratio=0.0)
                prev_gray = cv2.cvtColor(prev_crop, cv2.COLOR_BGR2GRAY)
                eyes_prev = len(
                    eye_cascade.detectMultiScale(prev_gray, scaleFactor=1.1, minNeighbors=3)
                )
                blink_detected = (eyes_prev >= 1 and eyes_now == 0) or (
                    eyes_prev == 0 and eyes_now >= 1
                )

        # Комбинированный скор живости: резкость текстуры + глаза/моргание
        texture_score = min(1.0, quality.laplacian_variance / 120.0)
        eye_score = 1.0 if (blink_detected or eyes_now >= 1) else 0.3
        score = round(min(1.0, 0.55 * texture_score + 0.45 * eye_score), 3)
        is_live = quality.passed and (blink_detected or score >= 0.45)

        reason = (
            "Зафиксировано моргание и живая текстура"
            if blink_detected
            else ("Проверка живости пройдена" if is_live else "Подозрение на статичное фото / низкая текстура")
        )
        return LivenessResult(
            is_live=is_live,
            score=score,
            blink_detected=blink_detected,
            eyes_detected=eyes_now,
            reason=reason,
            camera_id=camera_id,
        )
    except Exception as exc:
        logger.warning("liveness_check[%s] error: %s", camera_id, exc)
        return LivenessResult(
            is_live=False,
            score=0.0,
            blink_detected=False,
            eyes_detected=0,
            reason=str(exc),
            camera_id=camera_id,
        )


def greet(name: str, speak: bool = False, now: Optional[datetime] = None) -> str:
    """
    Формирует персональное приветствие по времени суток и опционально озвучивает
    его офлайн через `pyttsx3` (без интернета).

    Пример:
        >>> greet("Константин", speak=False)
        'Добрый день, Константин!'
    """
    current_hour = (now or datetime.now()).hour
    if 5 <= current_hour < 12:
        prefix = "Доброе утро"
    elif 12 <= current_hour < 18:
        prefix = "Добрый день"
    elif 18 <= current_hour < 23:
        prefix = "Добрый вечер"
    else:
        prefix = "Доброй ночи"

    phrase = f"{prefix}, {name.strip()}!"
    if speak:
        try:
            import pyttsx3  # type: ignore[import-untyped]

            engine = pyttsx3.init()
            engine.say(phrase)
            engine.runAndWait()
        except Exception as exc:
            logger.warning("greet: pyttsx3 недоступен (%s), возвращён только текст", exc)
    return phrase


def unknown_face_alert(
    image: ImageInput,
    database: FaceDatabase,
    model_name: str = DEFAULT_MODEL,
    camera_id: str = "cam-0",
) -> AlertResult:
    """
    Формирует событие тревоги, если в кадре обнаружен неизвестный человек
    (вместо безликого «нет доступа»).

    Пример:
        >>> alert = unknown_face_alert(frame, db, camera_id="lobby-2")
        >>> alert.triggered
        True
    """
    match = find_person(image, database, model_name=model_name, camera_id=camera_id)
    if match.status == "unknown":
        logger.warning("ALERT[%s]: неизвестный человек в кадре (dist=%s)", camera_id, match.distance)
        return AlertResult(
            triggered=True,
            severity="high",
            message=f"Неизвестный человек в кадре камеры {camera_id}",
            camera_id=camera_id,
            match=match,
        )
    if match.status == "low_quality":
        return AlertResult(
            triggered=False,
            severity="warning",
            message="Кадр низкого качества — требуется повторная съёмка",
            camera_id=camera_id,
            match=match,
        )
    return AlertResult(
        triggered=False,
        severity="none",
        message=(
            f"Опознан сотрудник: {match.name}"
            if match.matched
            else "Лиц в кадре не обнаружено"
        ),
        camera_id=camera_id,
        match=match,
    )


def on_recognized(
    match: MatchResult,
    liveness: Optional[LivenessResult] = None,
) -> Signal:
    """
    Преобразует результат распознавания в управляющий сигнал турникета / СКУД:
    - `Signal.OPEN`  — человек опознан (и прошёл liveness, если он передан);
    - `Signal.ALERT` — неизвестное лицо или провал проверки живости (спуфинг);
    - `Signal.DENY`  — нет лица, плохое качество или ошибка модуля.

    Пример:
        >>> on_recognized(match_result)
        <Signal.OPEN: 'OPEN'>
    """
    if liveness is not None and not liveness.is_live:
        return Signal.ALERT
    if match.matched and match.status == "matched":
        return Signal.OPEN
    if match.status == "unknown":
        return Signal.ALERT
    return Signal.DENY


def count_faces_in_frame(image: ImageInput, camera_id: str = "cam-0") -> int:
    """
    Подсчитывает количество людей (лиц) в кадре (для учёта посещаемости и пожарной безопасности).

    Пример:
        >>> count_faces_in_frame(frame)
        3
    """
    det = detect_face(image, camera_id=camera_id)
    return len(det.faces)


def analyze_attire(image: ImageInput, camera_id: str = "cam-0") -> Dict[str, Any]:
    """
    Опциональный архитектурный хук анализа дресс-кода / спецодежды по зоне торса под лицом.

    Пример:
        >>> info = analyze_attire(frame)
        >>> info["dress_code_checked"]
        True
    """
    try:
        bgr = _load_bgr_image(image)
        det = detect_face(bgr, camera_id=camera_id)
        if not det.found:
            return {
                "dress_code_checked": False,
                "dominant_color_bgr": None,
                "category": "unknown",
                "camera_id": camera_id,
            }

        box = det.faces[0]
        img_h, img_w = bgr.shape[:2]
        y1 = min(img_h - 1, box.y + box.h)
        y2 = min(img_h, box.y + int(box.h * 2.2))
        x1 = max(0, box.x - int(box.w * 0.25))
        x2 = min(img_w, box.x + int(box.w * 1.25))
        torso = bgr[y1:y2, x1:x2]
        if torso.size == 0:
            torso = bgr

        mean_bgr = [int(round(v)) for v in np.mean(torso.reshape(-1, 3), axis=0)]
        brightness = sum(mean_bgr) / 3.0
        category = "formal_dark" if brightness < 85 else ("light_casual" if brightness > 175 else "neutral")
        return {
            "dress_code_checked": True,
            "dominant_color_bgr": mean_bgr,
            "category": category,
            "camera_id": camera_id,
        }
    except Exception as exc:
        logger.warning("analyze_attire[%s] error: %s", camera_id, exc)
        return {
            "dress_code_checked": False,
            "dominant_color_bgr": None,
            "category": "error",
            "camera_id": camera_id,
            "error": str(exc),
        }


def detect_fall(image: ImageInput, camera_id: str = "cam-0") -> bool:
    """
    Базовый архитектурный хук детекции падения: эвристика положения лица в нижней
    трети кадра в сочетании с горизонтальной ориентацией.

    Пример:
        >>> detect_fall(frame)
        False
    """
    try:
        bgr = _load_bgr_image(image)
        det = detect_face(bgr, camera_id=camera_id)
        if not det.found:
            return False
        img_h = bgr.shape[0]
        face = det.faces[0]
        center_y_ratio = (face.y + face.h / 2.0) / float(img_h)
        aspect_ratio = face.w / max(1.0, float(face.h))
        return center_y_ratio >= 0.78 and aspect_ratio >= 1.15
    except Exception as exc:
        logger.warning("detect_fall[%s] error: %s", camera_id, exc)
        return False


def log_event(
    name: Optional[str],
    confidence: float,
    timestamp: Optional[datetime] = None,
    camera_id: str = "cam-0",
    emotion: Optional[str] = None,
) -> AuditEvent:
    """
    Записывает событие распознавания в потокобезопасный аудит-лог.

    Пример:
        >>> evt = log_event("Константин", 0.89, camera_id="door-1", emotion="happy")
    """
    ts = (timestamp or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    event = AuditEvent(
        name=name,
        confidence=round(float(confidence), 4),
        timestamp=ts,
        camera_id=camera_id,
        emotion=emotion,
    )
    with _AUDIT_LOCK:
        _AUDIT_LOG.append(event.to_dict())
    logger.info(
        "AUDIT[%s]: name=%s conf=%.2f%% emotion=%s",
        camera_id,
        name or "Unknown",
        confidence * 100.0,
        emotion or "-",
    )
    return event


def get_audit_log(limit: int = 100) -> List[Dict[str, Any]]:
    """Возвращает последние `limit` записей аудит-лога."""
    with _AUDIT_LOCK:
        return list(_AUDIT_LOG[-limit:])


def clear_audit_log() -> None:
    """Очищает аудит-лог в памяти (используется в тестах)."""
    with _AUDIT_LOCK:
        _AUDIT_LOG.clear()


def get_first_seen_today(
    name: str,
    reference_date: Optional[datetime] = None,
) -> Optional[datetime]:
    """
    Возвращает время первого появления сотрудника за текущие UTC-сутки (для «жаворонок/сова»).

    Пример:
        >>> first_ts = get_first_seen_today("Константин")
    """
    today = (reference_date or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    target = name.strip().lower()
    earliest: Optional[datetime] = None

    with _AUDIT_LOCK:
        for row in _AUDIT_LOG:
            if not row.get("name") or str(row["name"]).strip().lower() != target:
                continue
            dt = datetime.fromisoformat(row["timestamp"])
            if dt.astimezone(timezone.utc).date() == today:
                if earliest is None or dt < earliest:
                    earliest = dt
    return earliest


def to_pwa_response(
    match: MatchResult,
    camera_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Формирует стабильный JSON-контракт для офлайн-кэширования в PWA-фронтенде.

    Включает `schema_version`, детерминированный `etag` и управляющий `signal`.
    """
    cam = camera_id or match.camera_id
    body = {
        "schema_version": DB_SCHEMA_VERSION,
        "camera_id": cam,
        "status": match.status,
        "matched": match.matched,
        "name": match.name,
        "confidence": match.confidence,
        "distance": match.distance,
        "threshold": match.threshold,
        "signal": on_recognized(match).value,
        "latency_ms": match.latency_ms,
    }
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return {
        **body,
        "etag": f'W/"{digest}"',
        "cached_at": datetime.now(timezone.utc).isoformat(),
    }


def generate_openapi_spec(version: str = "2.0.0") -> Dict[str, Any]:
    """
    Генерирует OpenAPI 3.1.0 спецификацию для Flask-интеграции модуля на основе контрактов API.

    Пример:
        >>> spec = generate_openapi_spec()
        >>> spec["openapi"]
        '3.1.0'
    """
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Face Recognizer ML Module API",
            "version": version,
            "description": (
                "Автономный локальный ML-модуль распознавания лиц (OpenCV + DeepFace) "
                "с поддержкой СКУД-сигналов, гостевых пропусков и офлайн PWA-контракта."
            ),
        },
        "paths": {
            "/api/recognize": {
                "post": {
                    "summary": "Распознать человека на кадре",
                    "description": (find_person.__doc__ or "").strip().splitlines()[0],
                    "responses": {"200": {"description": "Результат идентификации (PWA-контракт)"}},
                }
            },
            "/api/enroll": {
                "post": {
                    "summary": "Добавить человека или новый эталон в базу",
                    "responses": {"201": {"description": "Профиль добавлен"}},
                }
            },
            "/api/people": {
                "get": {
                    "summary": "Получить список зарегистрированных людей",
                    "responses": {"200": {"description": "Список имён"}},
                }
            },
            "/api/people/{name}": {
                "delete": {
                    "summary": "Удалить профиль по имени или алиасу",
                    "responses": {
                        "200": {"description": "Профиль удалён"},
                        "404": {"description": "Профиль не найден"},
                    },
                }
            },
            "/api/guests": {
                "post": {
                    "summary": "Создать временный гостевой пропуск с TTL",
                    "responses": {"201": {"description": "Гость зарегистрирован"}},
                }
            },
            "/api/metrics": {
                "get": {
                    "summary": "Получить метрики производительности (avg/p95 latency, cache)",
                    "responses": {"200": {"description": "Снимок ModuleMetrics"}},
                }
            },
        },
    }
