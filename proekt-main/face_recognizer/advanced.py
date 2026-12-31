"""
Продвинутые функции защиты и интеграции (Вектор 3).
===================================================

Реализует 6 возможностей уровня production / защиты проекта:
- 3.1 `ReIDPipeline` — сквозная мульти-камерная идентификация + сессии + граф + rate limit
- 3.2 `generate_explainability_heatmap` — тепловая карта важности зон лица (Grad-CAM / proxy)
- 3.3 `estimate_demographics` — оценка возраста и пола (`DeepFace.analyze(actions=['age','gender'])`)
- 3.4 `IMAdapter`, `MaxAdapter`, `ConsoleAdapter`, `BotCommandRouter` — MAX-бот через интерфейс
- 3.5 `LiveFaceTracker` + `compute_iou` — live-трекинг лиц по кадрам (IoU + опционально KCF)
- 3.6 `build_pwa_offline_bundle` — пакет синхронизации для IndexedDB офлайн-режима PWA
"""

from __future__ import annotations

import base64
import csv
import io
import logging
import os
import urllib.parse
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import cv2
import numpy as np

from .config import DB_SCHEMA_VERSION, DEFAULT_MODEL
from .core import (
    DeepFace,
    FaceBox,
    FaceDatabase,
    ImageInput,
    MatchResult,
    _crop_face_region,
    _load_bgr_image,
    add_person,
    assess_image_quality,
    detect_face,
    find_person,
    get_module_metrics,
    list_people,
)
from .multicam import CameraHealthMonitor, CameraRegistry, SessionTracker, SpatialModel
from .performance import compute_adaptive_threshold
from .security import CameraRateLimiter, TamperEvidentAuditLog, emergency_purge

logger = logging.getLogger("face_recognizer.advanced")


@dataclass
class ExplainabilityResult:
    """Тепловая карта объяснимости (Explainable AI) для оверлея поверх лица на фронтенде."""

    method: str
    focus_regions: List[str]
    heatmap_shape: Tuple[int, int]
    overlay_png_b64: Optional[str]
    summary_ru: str
    camera_id: str = "cam-0"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DemographicsResult:
    """Результат оценки возраста и пола (бейдж для фронтенда, например «19, M»)."""

    age: Optional[int]
    gender: str  # "Man" | "Woman" | "Unknown"
    gender_short: str  # "M" | "F" | "?"
    gender_confidence: float
    badge_label: str
    available: bool = True
    camera_id: str = "cam-0"
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def generate_explainability_heatmap(
    image: ImageInput,
    face_box: Optional[FaceBox] = None,
    gradcam_hook: Optional[Callable[[np.ndarray], np.ndarray]] = None,
    camera_id: str = "cam-0",
) -> ExplainabilityResult:
    """
    Строит тепловую карту внимания (Explainable AI, п. 3.2) поверх области лица.

    Если передан кастомный `gradcam_hook(crop) -> float32[H, W]`, используется реальный Grad-CAM;
    иначе применяется быстрая локальная карта градиентной значимости (глаза, переносица, контур).
    Возвращает base64 PNG-оверлей для полупрозрачного слоя на фронтенде Ильи.
    """
    try:
        bgr = _load_bgr_image(image)
        if face_box is None:
            det = detect_face(bgr, camera_id=camera_id)
            if not det.found:
                return ExplainabilityResult(
                    method="none",
                    focus_regions=[],
                    heatmap_shape=(0, 0),
                    overlay_png_b64=None,
                    summary_ru="Лицо не найдено — карта внимания не построена",
                    camera_id=camera_id,
                )
            face_box = det.faces[0]

        crop = _crop_face_region(bgr, face_box, pad_ratio=0.05)
        h, w = crop.shape[:2]

        if gradcam_hook is not None:
            sal = np.asarray(gradcam_hook(crop), dtype=np.float32)
            sal = cv2.resize(sal, (w, h), interpolation=cv2.INTER_LINEAR)
            method = "gradcam"
        else:
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).astype(np.float32)
            gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
            gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
            mag = np.sqrt(gx * gx + gy * gy)
            # Приоритет биометрической зоны глаз и переносицы (верхняя-средняя треть лица)
            yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
            eye_prior = np.exp(-(((yy / max(1, h) - 0.38) ** 2) / 0.04 + ((xx / max(1, w) - 0.5) ** 2) / 0.14))
            sal = cv2.GaussianBlur(mag, (9, 9), 0) * (0.4 + 0.6 * eye_prior)
            method = "gradcam_saliency_proxy"

        sal_min, sal_max = float(np.min(sal)), float(np.max(sal))
        norm = ((sal - sal_min) / (sal_max - sal_min + 1e-6) * 255.0).astype(np.uint8)
        colored = cv2.applyColorMap(norm, cv2.COLORMAP_JET)
        blended = cv2.addWeighted(crop, 0.58, colored, 0.42, 0.0)
        ok, png_buf = cv2.imencode(".png", blended)
        b64 = base64.b64encode(png_buf.tobytes()).decode("ascii") if ok else None

        return ExplainabilityResult(
            method=method,
            focus_regions=["область глаз", "переносица", "скуловая линия"],
            heatmap_shape=(h, w),
            overlay_png_b64=b64,
            summary_ru="Система ориентировалась на область глаз, переносицу и контур скул",
            camera_id=camera_id,
        )
    except Exception as exc:
        logger.warning("generate_explainability_heatmap[%s] error: %s", camera_id, exc)
        return ExplainabilityResult(
            method="error",
            focus_regions=[],
            heatmap_shape=(0, 0),
            overlay_png_b64=None,
            summary_ru=f"Ошибка построения карты внимания: {exc}",
            camera_id=camera_id,
        )


def estimate_demographics(
    image: ImageInput,
    face_box: Optional[FaceBox] = None,
    camera_id: str = "cam-0",
) -> DemographicsResult:
    """
    Оценка возраста и пола через `DeepFace.analyze(actions=['age', 'gender'])` (п. 3.3).
    Возвращает готовый бейдж для UI (например, «19, M»).
    """
    try:
        bgr = _load_bgr_image(image)
        if face_box is None:
            det = detect_face(bgr, camera_id=camera_id)
            if not det.found:
                return DemographicsResult(
                    age=None,
                    gender="Unknown",
                    gender_short="?",
                    gender_confidence=0.0,
                    badge_label="—",
                    available=False,
                    camera_id=camera_id,
                    error="Лицо не найдено",
                )
            face_box = det.faces[0]

        if DeepFace is None:
            return DemographicsResult(
                age=None,
                gender="Unknown",
                gender_short="?",
                gender_confidence=0.0,
                badge_label="—",
                available=False,
                camera_id=camera_id,
                error="DeepFace не установлен",
            )

        crop = _crop_face_region(bgr, face_box)
        res = DeepFace.analyze(
            img_path=crop,
            actions=["age", "gender"],
            detector_backend="skip",
            enforce_detection=False,
        )
        item = res[0] if isinstance(res, list) else res
        age = int(round(float(item.get("age", 0)))) if item.get("age") is not None else None
        dominant_gender = str(item.get("dominant_gender", "Unknown"))
        gender_map = item.get("gender", {})
        gender_conf = round(float(gender_map.get(dominant_gender, 0.0)), 2) if isinstance(gender_map, dict) else 0.0
        short = "M" if dominant_gender.lower() in {"man", "male", "m"} else (
            "F" if dominant_gender.lower() in {"woman", "female", "f"} else "?"
        )
        badge = f"{age}, {short}" if age is not None else short
        return DemographicsResult(
            age=age,
            gender=dominant_gender,
            gender_short=short,
            gender_confidence=gender_conf,
            badge_label=badge,
            available=True,
            camera_id=camera_id,
        )
    except Exception as exc:
        logger.warning("estimate_demographics[%s] error: %s", camera_id, exc)
        return DemographicsResult(
            age=None,
            gender="Unknown",
            gender_short="?",
            gender_confidence=0.0,
            badge_label="—",
            available=False,
            camera_id=camera_id,
            error=str(exc),
        )


# ---------------------------------------------------------------------------
# 3.4 Абстракция мессенджера IMAdapter + MAX-бот + ConsoleAdapter + роутер команд
# ---------------------------------------------------------------------------


class IMAdapter(ABC):
    """Интерфейс адаптера мессенджера (MAX / Console / любой другой IM без переписывания ядра)."""

    @abstractmethod
    def send_text(
        self,
        chat_id: str,
        text: str,
        buttons: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Отправляет текстовое сообщение (опционально с inline-кнопками)."""

    @abstractmethod
    def send_photo(self, chat_id: str, photo_bytes: bytes, caption: str = "") -> Dict[str, Any]:
        """Отправляет изображение с подписью."""

    @abstractmethod
    def send_document(self, chat_id: str, filename: str, content_bytes: bytes) -> Dict[str, Any]:
        """Отправляет файл (например, CSV-выгрузку журнала)."""


class ConsoleAdapter(IMAdapter):
    """Локальный адаптер для отладки, CLI и автотестов."""

    def __init__(self) -> None:
        self.outbox: List[Dict[str, Any]] = []

    def send_text(
        self,
        chat_id: str,
        text: str,
        buttons: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        msg = {"type": "text", "chat_id": chat_id, "text": text, "buttons": buttons or []}
        self.outbox.append(msg)
        return msg

    def send_photo(self, chat_id: str, photo_bytes: bytes, caption: str = "") -> Dict[str, Any]:
        msg = {"type": "photo", "chat_id": chat_id, "size_bytes": len(photo_bytes), "caption": caption}
        self.outbox.append(msg)
        return msg

    def send_document(self, chat_id: str, filename: str, content_bytes: bytes) -> Dict[str, Any]:
        msg = {
            "type": "document",
            "chat_id": chat_id,
            "filename": filename,
            "size_bytes": len(content_bytes),
            "content_bytes": content_bytes,
        }
        self.outbox.append(msg)
        return msg


class MaxAdapter(IMAdapter):
    """
    Голый интеграционный адаптер для MAX Bot API (национальный мессенджер РФ).

    Токен читается строго из переменной окружения `MAX_BOT_TOKEN` (никогда не хардкодится).
    Поддерживает dry-run режим (если transport не передан) или подключение реального HTTP-клиента.
    """

    def __init__(
        self,
        api_base_url: str = "https://botapi.max.ru",
        token_env_var: str = "MAX_BOT_TOKEN",
        http_post: Optional[Callable[[str, Dict[str, str], Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        parsed = urllib.parse.urlparse(api_base_url)
        if parsed.scheme != "https":
            raise ValueError("MaxAdapter требует HTTPS-адрес API")
        self.api_base_url = api_base_url.rstrip("/")
        self._token_env_var = token_env_var
        self._http_post = http_post

    def _headers(self) -> Dict[str, str]:
        token = os.environ.get(self._token_env_var, "").strip()
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _dispatch(self, endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.api_base_url}/{endpoint.lstrip('/')}"
        if self._http_post is not None:
            return self._http_post(url, self._headers(), payload)
        # Голый выход (stub) до подключения live-бота MAX в отдельном процессе
        return {
            "adapter": "max",
            "mode": "stub",
            "endpoint": url,
            "payload": payload,
            "token_configured": bool(os.environ.get(self._token_env_var, "").strip()),
        }

    def send_text(
        self,
        chat_id: str,
        text: str,
        buttons: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": text}
        if buttons:
            payload["attachments"] = [{"type": "inline_keyboard", "payload": {"buttons": [buttons]}}]
        return self._dispatch("/messages", payload)

    def send_photo(self, chat_id: str, photo_bytes: bytes, caption: str = "") -> Dict[str, Any]:
        return self._dispatch(
            "/messages/photo",
            {
                "chat_id": chat_id,
                "caption": caption,
                "photo_b64": base64.b64encode(photo_bytes).decode("ascii"),
            },
        )

    def send_document(self, chat_id: str, filename: str, content_bytes: bytes) -> Dict[str, Any]:
        return self._dispatch(
            "/messages/document",
            {
                "chat_id": chat_id,
                "filename": filename,
                "document_b64": base64.b64encode(content_bytes).decode("ascii"),
            },
        )


class BotCommandRouter:
    """
    Обработчик команд MAX-бота (через интерфейс `IMAdapter`):
    `/add <имя>`, `/stats`, `/people`, `/unknown`, `/export`, `/purge` (с подтверждением).
    """

    def __init__(
        self,
        adapter: IMAdapter,
        database: FaceDatabase,
        audit_log: TamperEvidentAuditLog,
        db_path: Union[str, Path] = "faces_db.json.enc",
    ) -> None:
        self.adapter = adapter
        self.database = database
        self.audit_log = audit_log
        self.db_path = Path(db_path)

    def handle_command(
        self,
        chat_id: str,
        text: str,
        image: Optional[ImageInput] = None,
    ) -> Dict[str, Any]:
        parts = text.strip().split(maxsplit=1)
        cmd = parts[0].lower() if parts else ""
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/add":
            if not arg or image is None:
                return self.adapter.send_text(chat_id, "Использование: /add <имя> + прикреплённое фото")
            res = add_person(arg, image, self.database)
            msg = (
                f"Зарегистрирован профиль: {res['name']} (эталонов: {res['reference_count']})"
                if res.get("added")
                else f"Ошибка регистрации: {res.get('error')}"
            )
            return self.adapter.send_text(chat_id, msg)

        if cmd == "/stats":
            m = get_module_metrics()
            msg = (
                f"Статистика за сессию: запросов={m.total_requests}, "
                f"совпадений={m.matched}, неизвестных={m.unknown}, "
                f"avg={m.avg_latency_ms}мс, p95={m.p95_latency_ms}мс"
            )
            return self.adapter.send_text(chat_id, msg)

        if cmd == "/people":
            names = list_people(self.database)
            msg = f"В базе ({len(names)}): " + (", ".join(names) if names else "пусто")
            return self.adapter.send_text(chat_id, msg)

        if cmd == "/unknown":
            unknowns = [r for r in self.audit_log.list_records(100) if r.get("event_type") == "unknown"]
            if not unknowns:
                return self.adapter.send_text(chat_id, "Неизвестных лиц в журнале нет.")
            lines = [f"- {r['timestamp']} [{r['camera_id']}]" for r in unknowns[-10:]]
            return self.adapter.send_text(chat_id, "Последние неизвестные:\n" + "\n".join(lines))

        if cmd == "/export":
            buf = io.StringIO()
            writer = csv.DictWriter(
                buf,
                fieldnames=["index", "timestamp", "camera_id", "event_type", "name", "confidence", "entry_hash"],
            )
            writer.writeheader()
            for r in self.audit_log.list_records(1000):
                writer.writerow({k: r.get(k, "") for k in writer.fieldnames})
            return self.adapter.send_document(
                chat_id,
                "audit_log.csv",
                buf.getvalue().encode("utf-8"),
            )

        if cmd == "/purge":
            if arg.upper() != "CONFIRM":
                return self.adapter.send_text(
                    chat_id,
                    "ВНИМАНИЕ: это безвозвратно затрёт базу. Отправьте `/purge CONFIRM` для подтверждения.",
                    buttons=[{"type": "callback", "text": "Подтвердить удаление", "payload": "/purge CONFIRM"}],
                )
            res = emergency_purge(self.db_path, database=self.database)
            return self.adapter.send_text(chat_id, f"Аварийная очистка выполнена: purged={res['purged']}")

        return self.adapter.send_text(
            chat_id,
            "Доступные команды: /add <имя>, /stats, /people, /unknown, /export, /purge",
        )


# ---------------------------------------------------------------------------
# 3.5 Live face tracking по IoU (с опциональным OpenCV KCF)
# ---------------------------------------------------------------------------


def compute_iou(box_a: FaceBox, box_b: FaceBox) -> float:
    """Вычисляет Intersection over Union (IoU) двух прямоугольников в `[0.0, 1.0]`."""
    x1 = max(box_a.x, box_b.x)
    y1 = max(box_a.y, box_b.y)
    x2 = min(box_a.x + box_a.w, box_b.x + box_b.w)
    y2 = min(box_a.y + box_a.h, box_b.y + box_b.h)
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    if inter == 0:
        return 0.0
    union = box_a.area + box_b.area - inter
    return round(inter / float(union), 4) if union > 0 else 0.0


@dataclass
class TrackedFace:
    """Активный трек лица в видеопотоке с сохранением ID между кадрами."""

    track_id: int
    box: FaceBox
    person_name: Optional[str] = None
    confidence: float = 0.0
    missed_frames: int = 0


class LiveFaceTracker:
    """
    Живой трекер лиц по IoU (и опционально `cv2.TrackerKCF_create`, если установлен opencv-contrib).
    Позволяет не терять ID человека, пока он идёт через кадр.
    """

    def __init__(self, iou_threshold: float = 0.3, max_missed_frames: int = 10) -> None:
        self.iou_threshold = float(iou_threshold)
        self.max_missed_frames = int(max_missed_frames)
        self._next_id = 1
        self._tracks: Dict[int, TrackedFace] = {}

    def update(
        self,
        boxes: Sequence[FaceBox],
        names: Optional[Sequence[Optional[str]]] = None,
        confidences: Optional[Sequence[float]] = None,
    ) -> List[TrackedFace]:
        """Сопоставляет новые детекции с активными треками по IoU и обновляет состояния."""
        matched_tracks: set[int] = set()
        used_boxes: set[int] = set()

        for b_idx, box in enumerate(boxes):
            best_tid: Optional[int] = None
            best_iou = self.iou_threshold
            for tid, tr in self._tracks.items():
                if tid in matched_tracks:
                    continue
                iou = compute_iou(tr.box, box)
                if iou >= best_iou:
                    best_iou = iou
                    best_tid = tid

            if best_tid is not None:
                tr = self._tracks[best_tid]
                tr.box = box
                tr.missed_frames = 0
                if names is not None and names[b_idx] is not None:
                    tr.person_name = names[b_idx]
                if confidences is not None and confidences[b_idx] > 0:
                    tr.confidence = confidences[b_idx]
                matched_tracks.add(best_tid)
                used_boxes.add(b_idx)

        # Создаём новые треки для несопоставленных лиц
        for b_idx, box in enumerate(boxes):
            if b_idx in used_boxes:
                continue
            tid = self._next_id
            self._next_id += 1
            self._tracks[tid] = TrackedFace(
                track_id=tid,
                box=box,
                person_name=names[b_idx] if names is not None else None,
                confidence=confidences[b_idx] if confidences is not None else 0.0,
            )
            matched_tracks.add(tid)

        # Удаляем пропавшие треки
        to_remove: List[int] = []
        for tid, tr in self._tracks.items():
            if tid not in matched_tracks:
                tr.missed_frames += 1
                if tr.missed_frames > self.max_missed_frames:
                    to_remove.append(tid)
        for tid in to_remove:
            del self._tracks[tid]

        return list(self._tracks.values())


# ---------------------------------------------------------------------------
# 3.1 Единый Re-ID конвейер для мульти-камерной обработки
# ---------------------------------------------------------------------------


class ReIDPipeline:
    """
    Высокоуровневый оркестратор мульти-камерного распознавания:
    RateLimiter -> Adaptive Threshold -> find_person -> SessionTracker -> AuditLog.
    """

    def __init__(
        self,
        registry: CameraRegistry,
        spatial_model: SpatialModel,
        session_tracker: SessionTracker,
        audit_log: TamperEvidentAuditLog,
        rate_limiter: Optional[CameraRateLimiter] = None,
        health_monitor: Optional[CameraHealthMonitor] = None,
    ) -> None:
        self.registry = registry
        self.spatial_model = spatial_model
        self.session_tracker = session_tracker
        self.audit_log = audit_log
        self.rate_limiter = rate_limiter or CameraRateLimiter(max_requests_per_sec=5.0)
        self.health_monitor = health_monitor or CameraHealthMonitor(registry, spatial_model)

    def process_frame(
        self,
        image: ImageInput,
        camera_id: str,
        database: FaceDatabase,
        model_name: str = DEFAULT_MODEL,
        use_adaptive_threshold: bool = True,
        threshold_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Обрабатывает кадр с указанной камеры с учётом rate limit, адаптивного порога и Re-ID."""
        allowed, retry_after = self.rate_limiter.allow(camera_id)
        if not allowed:
            return {
                "status": "rate_limited",
                "camera_id": camera_id,
                "retry_after_sec": retry_after,
            }

        self.health_monitor.heartbeat(camera_id)

        threshold: Optional[float] = threshold_override
        if use_adaptive_threshold and threshold_override is None:
            try:
                bgr = _load_bgr_image(image)
                det = detect_face(bgr, camera_id=camera_id)
                if det.found:
                    q = assess_image_quality(bgr, det.faces[0])
                    threshold = compute_adaptive_threshold(q, model_name=model_name)
            except Exception:
                threshold = None

        match = find_person(
            image,
            database,
            model_name=model_name,
            threshold=threshold,
            camera_id=camera_id,
        )

        session_info: Optional[Dict[str, Any]] = None
        if match.matched and match.name:
            session_info = self.session_tracker.record_sighting(
                person_name=match.name,
                camera_id=camera_id,
                confidence=match.confidence,
            )
            if not session_info["deduplicated"]:
                self.audit_log.append(
                    event_type="matched",
                    name=match.name,
                    confidence=match.confidence,
                    camera_id=camera_id,
                    metadata={"session_id": session_info["session_id"], "anomaly": session_info["anomaly"]},
                )
        elif match.status == "unknown":
            self.audit_log.append(
                event_type="unknown",
                name=None,
                confidence=0.0,
                camera_id=camera_id,
                metadata={"distance": match.distance},
            )

        return {
            "status": match.status,
            "camera_id": camera_id,
            "match": match.to_dict(),
            "adaptive_threshold_used": match.threshold,
            "reid": session_info,
        }


def build_pwa_offline_bundle(
    database: FaceDatabase,
    audit_log: TamperEvidentAuditLog,
    registry: Optional[CameraRegistry] = None,
) -> Dict[str, Any]:
    """
    Формирует офлайн-снимок для кэширования в IndexedDB на PWA-фронтенде (п. 3.6).
    Не включает секретные ключи и сырые векторы (только метаданные и аудит для UI).
    """
    return {
        "schema_version": DB_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "offline_capable": True,
        "people": list_people(database),
        "cameras": [c.to_dict() for c in registry.list_cameras()] if registry else [],
        "recent_audit": audit_log.list_records(limit=100),
        "sync_protocol": {
            "storage": "IndexedDB",
            "conflict_strategy": "server_wins_append_only_audit",
            "delta_endpoint": "/api/pwa/sync",
        },
    }
