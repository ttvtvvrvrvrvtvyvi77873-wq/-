"""
Мост между Flask-бэкендом и ML-модулем Александра (`backend/ml_service.py`).
============================================================================

Зачем нужен этот файл (простыми словами):
Flask умеет принимать HTTP-запросы от браузера, а `face_recognizer` умеет находить
и узнавать лица на картинках. Этот файл стоит ровно посередине:
1. Декодирует картинку (присланный файл или base64 с веб-камеры `camera.html`).
2. Прогоняет её через наш ML-модуль (`ReIDPipeline`, `detect_face`, `find_person`,
   опционально эмоции, liveness, возраст/пол и тепловую карту).
3. Если человек узнан — автоматически отмечает его в журнале посещений (`db.record_attendance`),
   создаёт уведомление при опоздании или неизвестном лице, и пишет запись в защищённый
   аудит-лог с хэш-цепочкой + HMAC.
4. Сохраняет базу эмбеддингов безопасно:
   - если в `.env` задан `FACECORE_AES_KEY` -> шифрует через AES-256-GCM (152-ФЗ);
   - если ключа пока нет -> сохраняет атомарно в `faces_db.json`.
"""

from __future__ import annotations

import base64
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import cv2
import numpy as np

# Чтобы Python точно нашёл папку `face_recognizer/`, даже если она лежит
# прямо в корне ИЛИ внутри `face_recognition_module/face_recognizer/` (как в вашем репо)
_ROOT = Path(__file__).resolve().parent.parent
for _candidate in (_ROOT, _ROOT / "face_recognition_module"):
    if _candidate.exists() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from face_recognizer import (
    BotCommandRouter,
    CameraConfig,
    CameraHealthMonitor,
    CameraRateLimiter,
    CameraRegistry,
    DeduplicationEngine,
    MaxAdapter,
    ReIDPipeline,
    SessionTracker,
    SpatialModel,
    TamperEvidentAuditLog,
    add_person,
    analyze_emotion,
    build_audit_table_payload,
    build_dashboard_card_payload,
    build_multicam_grid_payload,
    build_pwa_offline_bundle,
    build_reid_map_payload,
    create_temp_guest,
    delete_person,
    emergency_purge,
    estimate_demographics,
    export_embeddings_for_mysql,
    generate_explainability_heatmap,
    get_module_metrics,
    liveness_check,
    load_database,
    load_encrypted_database,
    save_database,
    save_encrypted_database,
    update_person,
    warmup_pipeline,
)

from .config import BackendConfig
from .db import Database

logger = logging.getLogger("backend.ml_service")


def decode_image_bytes(raw_bytes: bytes) -> Optional[np.ndarray]:
    """Превращает сырые байты JPEG/PNG прямо в картинку OpenCV (в памяти, без записи на диск)."""
    if not raw_bytes:
        return None
    buf = np.frombuffer(raw_bytes, dtype=np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def decode_base64_image(data_url: str) -> Optional[np.ndarray]:
    """
    Принимает строку вида `data:image/jpeg;base64,/9j/4AAQ...` (из `<canvas>` в `camera.html`)
    и превращает её в BGR-кадр OpenCV.
    """
    if not data_url:
        return None
    b64_part = data_url.split(",", 1)[1] if "," in data_url else data_url
    try:
        raw = base64.b64decode(b64_part)
    except Exception:
        return None
    return decode_image_bytes(raw)


class MLService:
    """Единый сервис, объединяющий `face_recognizer` v3.0 и базу данных бэкенда."""

    def __init__(self, config: BackendConfig, db: Database) -> None:
        self.config = config
        self.db = db
        self._emotion_lock = threading.Lock()
        self._emotion_cache: Dict[tuple[str, str], Any] = {}
        self._emotion_cache_ts: Dict[tuple[str, str], float] = {}

        # 1. Загружаем базу векторов лиц (зашифрованную, если задан AES-ключ, иначе JSON)
        self.faces_db = self._load_faces_db()

        # 2. Реестр камер синхронизируется с Control Plane; фиктивных камер нет.
        self.registry = CameraRegistry()
        self._camera_sync_lock = threading.Lock()
        self._sync_camera_registry()

        # 3. Топология не содержит зашитых маршрутов: её можно расширять отдельно
        # по конфигурации площадки, не предполагая фиксированное число камер.
        self.spatial = SpatialModel()

        self.health = CameraHealthMonitor(self.registry, self.spatial)
        self.sessions = SessionTracker(self.registry, self.spatial, DeduplicationEngine(window_sec=30.0))
        self.audit_log = TamperEvidentAuditLog()
        self.rate_limiter = CameraRateLimiter(max_requests_per_sec=10.0)
        self.reid = ReIDPipeline(
            self.registry,
            self.spatial,
            self.sessions,
            self.audit_log,
            self.rate_limiter,
            self.health,
        )

        # 4. Роутер для MAX-бота (голый выход — реальный токен подставляется в .env)
        self.bot_router = BotCommandRouter(
            adapter=MaxAdapter(),
            database=self.faces_db,
            audit_log=self.audit_log,
            db_path=self.config.faces_db_path,
        )

        # Последние 50 событий камеры для живой ленты в `camera.html`
        self.recent_camera_events: List[Dict[str, Any]] = []

    def _sync_camera_registry(self) -> None:
        with self._camera_sync_lock:
            configured = self.db.list_cameras()
            desired: set[str] = set()
            for row in configured:
                camera_id = str(row.get("id", "")).strip()
                if not camera_id:
                    continue
                desired.add(camera_id)
                existing = self.registry.get_camera(camera_id)
                db_active = bool(row.get("active", True))
                threshold_pct = max(45, min(96, int(row.get("threshold_pct", 68) or 68)))
                fps = max(1, min(15, int(row.get("fps", 10) or 10)))
                resolution_text = str(row.get("resolution") or "1280x720")
                try:
                    resolution = tuple(int(part) for part in resolution_text.split("x", 1))
                    if len(resolution) != 2:
                        raise ValueError("invalid resolution")
                except (TypeError, ValueError):
                    resolution = (1280, 720)
                if existing is not None:
                    existing.location = str(row.get("name") or f"Камера {camera_id}")
                    existing.zone = str(row.get("zone") or "default")
                    existing.stream_url = str(row.get("source") or "")
                    existing.threshold_pct = threshold_pct
                    existing.fps = fps
                    existing.resolution = resolution
                    if not db_active:
                        existing.is_active = False
                    self.registry.register_camera(existing)
                else:
                    self.registry.register_camera(
                        CameraConfig(
                            camera_id=camera_id,
                            location=str(row.get("name") or f"Камера {camera_id}"),
                            zone=str(row.get("zone") or "default"),
                            is_active=db_active,
                            stream_url=str(row.get("source") or ""),
                            threshold_pct=threshold_pct,
                            fps=fps,
                            resolution=resolution,
                        )
                    )
            for existing in self.registry.list_cameras():
                if existing.camera_id not in desired:
                    self.registry.unregister_camera(existing.camera_id)

    def _load_faces_db(self) -> Dict[str, Any]:
        path = self.config.faces_db_path
        if self.config.use_aes_encryption:
            try:
                return load_encrypted_database(path)
            except Exception as exc:
                logger.warning("Не удалось прочитать зашифрованную базу (%s), старт с пустой.", exc)
                return {}
        return load_database(path)

    def persist_faces_db(self) -> None:
        """Сохраняет векторы лиц на диск (в AES-256-GCM при наличии ключа, иначе атомарный JSON)."""
        if self.config.use_aes_encryption:
            save_encrypted_database(self.faces_db, self.config.faces_db_path)
        else:
            save_database(self.faces_db, self.config.faces_db_path)

    def warmup(self) -> Dict[str, Any]:
        """Прогревает нейросеть при старте сервера, чтобы первый кадр не тормозил."""
        return warmup_pipeline()

    def register_person_with_photo(
        self,
        first_name: str,
        last_name: str,
        frame: np.ndarray,
        group_name: str = "10 класс",
        email: str = "",
        phone: str = "",
        notes: str = "",
        aliases: Optional[Sequence[str]] = None,
        active: bool = True,
        camera_id: str = "0",
    ) -> Dict[str, Any]:
        """
        Добавляет нового человека сразу в ДВА места:
        1. В ML-модуль (`add_person`) — извлекаем вектор лица и проверяем на двойника.
        2. В SQL-базу (`people`) — сохраняем ФИО, класс/отдел, email, телефон.
        """
        full_name = f"{first_name.strip()} {last_name.strip()}".strip()
        ml_res = add_person(
            name=full_name,
            image=frame,
            database=self.faces_db,
            aliases=aliases,
            camera_id=camera_id,
        )
        if not ml_res.get("added"):
            return {"ok": False, "error": ml_res.get("error", "Лицо не распознано на фото"), "ml": ml_res}

        self.persist_faces_db()
        person_row = self.db.upsert_person(
            first_name=first_name,
            last_name=last_name,
            group_name=group_name,
            email=email,
            phone=phone,
            notes=notes,
            aliases=ml_res.get("aliases", aliases or []),
            active=active,
            reference_count=int(ml_res.get("reference_count", 1)),
        )
        return {
            "ok": True,
            "person": person_row,
            "doppelganger_warning": ml_res.get("doppelganger_warning"),
        }

    def register_guest_with_photo(
        self,
        name: str,
        frame: np.ndarray,
        ttl_hours: float = 24.0,
        camera_id: str = "0",
    ) -> Dict[str, Any]:
        """Регистрирует временного гостя с автоматическим истечением пропуска (TTL)."""
        ml_res = create_temp_guest(name, frame, self.faces_db, ttl_hours=ttl_hours, camera_id=camera_id)
        if not ml_res.get("added"):
            return {"ok": False, "error": ml_res.get("error", "Ошибка регистрации гостя")}
        self.persist_faces_db()
        parts = name.strip().split(maxsplit=1)
        first = parts[0]
        last = parts[1] if len(parts) > 1 else "(Гость)"
        row = self.db.upsert_person(
            first_name=first,
            last_name=last,
            group_name="Гости",
            is_guest=True,
            expires_at=ml_res.get("expires_at"),
            reference_count=int(ml_res.get("reference_count", 1)),
        )
        return {"ok": True, "guest": row, "expires_at": ml_res.get("expires_at")}

    def update_person_photo(self, full_name: str, frame: np.ndarray, replace: bool = False) -> bool:
        ok = update_person(full_name, frame, self.faces_db, replace=replace)
        if ok:
            self.persist_faces_db()
        return ok

    def remove_person_everywhere(self, person_id: int) -> bool:
        """Удаляет человека и из SQL-таблицы `people`, и из базы векторов лиц."""
        full_name = self.db.delete_person(person_id)
        if full_name is None:
            return False
        delete_person(full_name, self.faces_db)
        self.persist_faces_db()
        return True

    def recognize_frame(
        self,
        frame: np.ndarray,
        camera_id: str = "0",
        with_extras: bool = False,
    ) -> Dict[str, Any]:
        """
        Главная функция для страницы `camera.html`:
        1. Прогоняет кадр через `ReIDPipeline` (rate limit + адаптивный порог + `find_person` + сессии).
        2. По настройкам из `settings.html` (или флагу `with_extras`) может добавить
           эмоцию, liveness, возраст/пол и тепловую карту Explainable AI.
        3. Если человек найден -> отмечает посещение в SQL-таблице `attendance` и создаёт
           уведомление при опоздании. Если лицо неизвестно -> создаёт уведомление тревоги.
        """
        self._sync_camera_registry()
        self.health.heartbeat(str(camera_id))
        settings = self.db.get_all_settings()
        rec_cfg = settings.get("recognition", {})
        templates = settings.get("notification_templates", {})

        camera_config = self.registry.get_camera(str(camera_id))
        threshold_override = (
            float(camera_config.threshold_pct) / 100.0
            if camera_config is not None else None
        )
        reid_out = self.reid.process_frame(
            frame,
            camera_id=camera_id,
            database=self.faces_db,
            model_name=str(rec_cfg.get("model_name", "ArcFace")),
            use_adaptive_threshold=threshold_override is None,
            threshold_override=threshold_override,
        )
        if reid_out.get("status") == "rate_limited":
            return reid_out

        # Восстанавливаем MatchResult-поля для конструктора карточки дашборда
        match_dict = reid_out["match"]
        emotion_obj = None
        demo_obj = None
        live_obj = None
        heatmap_obj = None

        # Эмоции анализируются независимо от with_extras: этот флаг оставлен
        # только для тяжёлых дополнительных проверок. Кэш ограничивает ML-нагрузку.
        # Эмоции оцениваются только для уже идентифицированного лица. DeepFace
        # получает готовый bbox ArcFace/ReID, поэтому повторная детекция не нужна.
        if rec_cfg.get("emotion_detect", True) and match_dict["status"] == "matched":
            box_data = match_dict.get("box") or {}
            try:
                from face_recognizer import FaceBox
                face_box = FaceBox(
                    int(box_data["x"]), int(box_data["y"]),
                    int(box_data["w"]), int(box_data["h"]),
                )
            except (KeyError, TypeError, ValueError):
                face_box = None
            cache_key = (camera_id, str(match_dict.get("name", "")))
            now_mono = time.monotonic()
            with self._emotion_lock:
                cached = self._emotion_cache.get(cache_key)
                cached_at = self._emotion_cache_ts.get(cache_key, 0.0)
                if cached is not None and now_mono - cached_at < 1.5:
                    emotion_obj = cached
                else:
                    emotion_obj = analyze_emotion(
                        frame, camera_id=camera_id, face_box=face_box
                    )
                    self._emotion_cache[cache_key] = emotion_obj
                    self._emotion_cache_ts[cache_key] = now_mono
                # Ограничиваем память кэша при большом количестве камер/лиц.
                if len(self._emotion_cache) > 128:
                    oldest = min(self._emotion_cache_ts, key=self._emotion_cache_ts.get)
                    self._emotion_cache.pop(oldest, None)
                    self._emotion_cache_ts.pop(oldest, None)

        if with_extras and match_dict["status"] in {"matched", "unknown"}:
            if rec_cfg.get("liveness_check"):
                live_obj = liveness_check(frame, camera_id=camera_id)
            if rec_cfg.get("demographics_detect"):
                demo_obj = estimate_demographics(frame, camera_id=camera_id)
            heatmap_obj = generate_explainability_heatmap(frame, camera_id=camera_id)

        attendance_record = None
        if match_dict["matched"] and match_dict["name"]:
            # Проверяем, не деактивирован ли человек в `people.html`
            person_meta = self.db.get_person_by_name(match_dict["name"])
            if person_meta and not person_meta["active"]:
                match_dict["matched"] = False
                match_dict["status"] = "deactivated"
            else:
                attendance_record = self.db.record_attendance(
                    person_name=match_dict["name"],
                    camera_id=camera_id,
                    confidence=float(match_dict["confidence"]),
                    emotion=emotion_obj.dominant_emotion if emotion_obj else "",
                    work_start_hour=self.config.work_start_hour,
                    work_start_minute=self.config.work_start_minute,
                )
                if attendance_record["is_new_today"] and attendance_record["is_late"]:
                    tpl = templates.get("late", "Опоздание: {name}, вход в {time}")
                    self.db.add_notification(
                        "warning",
                        f"Опоздание: {match_dict['name']}",
                        tpl.format(name=match_dict["name"], time=attendance_record["check_in"]),
                    )
        elif match_dict["status"] == "unknown":
            tpl = templates.get("unknown", "Неизвестное лицо на камере {camera}")
            self.db.add_notification(
                "danger",
                "Неизвестное лицо",
                tpl.format(camera=camera_id),
            )

        # Собираем чистый ответ для фронта `camera.html`
        from face_recognizer import FaceBox, MatchResult

        box_data = match_dict.get("box")
        box_obj = (
            FaceBox(box_data["x"], box_data["y"], box_data["w"], box_data["h"])
            if isinstance(box_data, dict)
            else None
        )
        match_obj = MatchResult(
            matched=bool(match_dict["matched"]),
            name=match_dict["name"],
            confidence=float(match_dict["confidence"]),
            distance=match_dict["distance"],
            threshold=float(match_dict["threshold"]),
            status=str(match_dict["status"]),
            camera_id=camera_id,
            box=box_obj,
            latency_ms=float(match_dict.get("latency_ms", 0.0)),
        )
        card = build_dashboard_card_payload(
            match_obj,
            emotion=emotion_obj,
            demographics=demo_obj,
            liveness=live_obj,
            explainability=heatmap_obj,
        )
        event_summary = {
            **card,
            "attendance": attendance_record,
            "reid": reid_out.get("reid"),
        }
        self.recent_camera_events.insert(0, event_summary)
        self.recent_camera_events = self.recent_camera_events[:50]
        return event_summary

    # Вспомогательные выходы для контрактов фронта и бэкенда
    def get_reid_map(self) -> Dict[str, Any]:
        self._sync_camera_registry()
        return build_reid_map_payload(self.registry, self.spatial, self.sessions)

    def get_cameras_grid(self) -> Dict[str, Any]:
        self._sync_camera_registry()
        return build_multicam_grid_payload(self.registry, self.health)

    def get_audit_table(self) -> Dict[str, Any]:
        return build_audit_table_payload(self.audit_log)

    def get_pwa_sync(self) -> Dict[str, Any]:
        return build_pwa_offline_bundle(self.faces_db, self.audit_log, self.registry)

    def export_mysql_blobs(self) -> bytes:
        return export_embeddings_for_mysql(self.faces_db)

    def run_emergency_purge(self) -> Dict[str, Any]:
        res = emergency_purge(self.config.faces_db_path, database=self.faces_db)
        self.db.clear_all_people()
        return res

    def get_metrics(self) -> Dict[str, Any]:
        return get_module_metrics().to_dict()
