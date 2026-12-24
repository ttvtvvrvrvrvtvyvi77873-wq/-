"""
Пример интеграции `face_recognizer` v3.0 во Flask (с готовыми выходами для фронта Ильи).
=========================================================================================

Запуск:
    python flask_example.py

Базовые эндпоинты:
    POST   /api/recognize         — распознать лицо + карточка дашборда
    POST   /api/enroll            — зарегистрировать человека (с aliases)
    GET    /api/people            — список профилей и статистика
    DELETE /api/people/<name>     — удалить профиль по имени или алиасу
    POST   /api/guests            — выдать временный гостевой пропуск с TTL
    GET    /api/metrics           — метрики (avg/p95 latency, cache)
    GET    /api/openapi.json      — OpenAPI 3.1.0 спецификация

Голые выходы v3.0 (мульти-камера, Re-ID, 152-ФЗ, PWA, MAX-бот):
    POST   /api/multicam/frame    — обработка кадра в ReIDPipeline (rate limit + адаптивный порог + сессии)
    GET    /api/cameras           — состояние сетки камер + failover
    POST   /api/cameras/heartbeat — heartbeat от камеры
    GET    /api/reid/map          — граф камер и активные маршруты (для карты Ильи)
    GET    /api/audit             — аудит-лог + статус проверки хэш-цепочки и HMAC
    GET    /api/pwa/sync          — офлайн-снимок для IndexedDB PWA
    POST   /api/bot/max/webhook   — входная точка webhook для MAX-бота
    POST   /api/emergency/purge   — kill switch (требует заголовок X-Admin-Token из env)
"""

from __future__ import annotations

import hmac
import logging
import os
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
from flask import Flask, jsonify, request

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
    build_audit_table_payload,
    build_dashboard_card_payload,
    build_multicam_grid_payload,
    build_pwa_offline_bundle,
    build_reid_map_payload,
    create_temp_guest,
    delete_person,
    emergency_purge,
    find_person,
    generate_openapi_spec,
    get_module_metrics,
    get_person_stats,
    list_people,
    load_database,
    save_database,
    warmup_pipeline,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

app = Flask(__name__)
DB_PATH = Path("faces_db.json")
DATABASE = load_database(DB_PATH)

# Мульти-камерная надстройка и аудит с хэш-цепочкой + HMAC
REGISTRY = CameraRegistry()
REGISTRY.register_camera(CameraConfig(camera_id="cam-1", location="вход", zone="entrance", priority=1))
REGISTRY.register_camera(CameraConfig(camera_id="cam-2", location="коридор", zone="hall", priority=1))
REGISTRY.register_camera(CameraConfig(camera_id="cam-3", location="офис_101", zone="office", priority=1))

SPATIAL = SpatialModel()
SPATIAL.add_edge("cam-1", "cam-2", avg_travel_sec=20.0, min_travel_sec=3.0)
SPATIAL.add_edge("cam-2", "cam-3", avg_travel_sec=25.0, min_travel_sec=3.0)

HEALTH = CameraHealthMonitor(REGISTRY, SPATIAL, heartbeat_interval_sec=10.0, offline_timeout_sec=30.0)
SESSIONS = SessionTracker(REGISTRY, SPATIAL, DeduplicationEngine(window_sec=30.0))
AUDIT_LOG = TamperEvidentAuditLog()
RATE_LIMITER = CameraRateLimiter(max_requests_per_sec=5.0)
REID = ReIDPipeline(REGISTRY, SPATIAL, SESSIONS, AUDIT_LOG, RATE_LIMITER, HEALTH)
BOT_ROUTER = BotCommandRouter(MaxAdapter(), DATABASE, AUDIT_LOG, db_path=DB_PATH)


def _decode_request_image(field_name: str = "image") -> Optional[np.ndarray]:
    if field_name not in request.files:
        return None
    raw_bytes = request.files[field_name].read()
    if not raw_bytes:
        return None
    arr = np.frombuffer(raw_bytes, dtype=np.uint8)
    return cv2.imdecode(arr, cv2.IMREAD_COLOR)


def _verify_admin_token() -> bool:
    expected = os.environ.get("FACECORE_ADMIN_TOKEN", "").strip()
    provided = (request.headers.get("X-Admin-Token") or "").strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected, provided)


@app.post("/api/recognize")
def api_recognize():
    frame = _decode_request_image("image")
    if frame is None:
        return jsonify({"error": "Передайте изображение в поле 'image'"}), 400
    camera_id = request.form.get("camera_id", "cam-1")
    match = find_person(frame, DATABASE, camera_id=camera_id)
    AUDIT_LOG.append(event_type=match.status, name=match.name, confidence=match.confidence, camera_id=camera_id)
    return jsonify(build_dashboard_card_payload(match)), 200


@app.post("/api/multicam/frame")
def api_multicam_frame():
    frame = _decode_request_image("image")
    if frame is None:
        return jsonify({"error": "Передайте изображение в поле 'image'"}), 400
    camera_id = request.form.get("camera_id", "cam-1")
    result = REID.process_frame(frame, camera_id=camera_id, database=DATABASE)
    code = 429 if result.get("status") == "rate_limited" else 200
    return jsonify(result), code


@app.post("/api/enroll")
def api_enroll():
    name = (request.form.get("name") or "").strip()
    frame = _decode_request_image("image")
    if not name or frame is None:
        return jsonify({"error": "Нужны поля 'name' и файл 'image'"}), 400
    aliases = [a.strip() for a in request.form.get("aliases", "").split(",") if a.strip()]
    camera_id = request.form.get("camera_id", "cam-1")
    result = add_person(name, frame, DATABASE, aliases=aliases, camera_id=camera_id)
    if not result.get("added"):
        return jsonify(result), 422
    save_database(DATABASE, DB_PATH)
    return jsonify(result), 201


@app.get("/api/people")
def api_list_people():
    people = [get_person_stats(name, DATABASE) for name in list_people(DATABASE)]
    return jsonify({"count": len(people), "people": people}), 200


@app.delete("/api/people/<string:name>")
def api_delete_person(name: str):
    if not delete_person(name, DATABASE):
        return jsonify({"error": f"Профиль '{name}' не найден"}), 404
    save_database(DATABASE, DB_PATH)
    return jsonify({"deleted": True, "name": name}), 200


@app.post("/api/guests")
def api_create_guest():
    name = (request.form.get("name") or "").strip()
    frame = _decode_request_image("image")
    if not name or frame is None:
        return jsonify({"error": "Нужны поля 'name' и файл 'image'"}), 400
    try:
        ttl_hours = float(request.form.get("ttl_hours", "24"))
    except ValueError:
        return jsonify({"error": "Некорректное значение ttl_hours"}), 400
    guest = create_temp_guest(name, frame, DATABASE, ttl_hours=ttl_hours)
    if not guest.get("added"):
        return jsonify(guest), 422
    save_database(DATABASE, DB_PATH)
    return jsonify(guest), 201


@app.get("/api/cameras")
def api_cameras():
    """Голый выход для сетки камер Ильи и failover-статусов."""
    return jsonify(build_multicam_grid_payload(REGISTRY, HEALTH)), 200


@app.post("/api/cameras/heartbeat")
def api_camera_heartbeat():
    data = request.get_json(silent=True) or {}
    camera_id = str(data.get("camera_id", "")).strip()
    if not camera_id or not HEALTH.heartbeat(camera_id):
        return jsonify({"error": "Камера не найдена в реестре"}), 404
    return jsonify({"ok": True, "camera_id": camera_id}), 200


@app.get("/api/reid/map")
def api_reid_map():
    """Голый выход для карты камер и маршрутов Re-ID."""
    return jsonify(build_reid_map_payload(REGISTRY, SPATIAL, SESSIONS)), 200


@app.get("/api/audit")
def api_audit():
    """Голый выход для таблицы посещений с проверкой хэш-цепочки и HMAC."""
    return jsonify(build_audit_table_payload(AUDIT_LOG)), 200


@app.get("/api/pwa/sync")
def api_pwa_sync():
    """Голый выход для офлайн-синхронизации PWA (IndexedDB)."""
    return jsonify(build_pwa_offline_bundle(DATABASE, AUDIT_LOG, REGISTRY)), 200


@app.post("/api/bot/max/webhook")
def api_max_webhook():
    """Голый webhook-приёмник для MAX-бота (подключается отдельным сервисом)."""
    payload = request.get_json(silent=True) or {}
    chat_id = str(payload.get("chat_id", "default"))
    text = str(payload.get("text", "")).strip()
    response = BOT_ROUTER.handle_command(chat_id=chat_id, text=text)
    return jsonify(response), 200


@app.post("/api/emergency/purge")
def api_emergency_purge():
    """Kill switch 152-ФЗ: требует заголовок X-Admin-Token (из FACECORE_ADMIN_TOKEN)."""
    if not _verify_admin_token():
        return jsonify({"error": "Требуется валидный X-Admin-Token"}), 403
    result = emergency_purge(DB_PATH, database=DATABASE)
    return jsonify(result), 200


@app.get("/api/metrics")
def api_metrics():
    return jsonify(get_module_metrics().to_dict()), 200


@app.get("/api/openapi.json")
def api_openapi():
    return jsonify(generate_openapi_spec()), 200


if __name__ == "__main__":
    # Прогрев нейросети до старта HTTP-сервера (п. 2.4)
    warmup_pipeline()
    app.run(host="127.0.0.1", port=5000, debug=False)
