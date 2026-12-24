"""
Голые интеграционные контракты (выходы) для подключения к фронту Ильи и бэкенду Flask/MySQL.
============================================================================================

Все функции этого модуля возвращают строго типизированные, стабильные JSON-словари
или задают протоколы-интерфейсы (`Protocol`) для частей вне зоны ML-модуля:
- Фронтенд Ильи: дашборд эмоций, экран liveness, карта Re-ID камер, heatmap overlay,
  бейдж возраста/пола, таблица аудит-лога, сетка 4 камер, PWA IndexedDB sync.
- Бэкенд: MySQL-репозиторий, WebSocket/SSE push-канал, MAX-бот webhook.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol

from .advanced import DemographicsResult, ExplainabilityResult
from .config import DB_SCHEMA_VERSION
from .core import MatchResult
from .extensions import EmotionResult, LivenessResult, on_recognized
from .multicam import CameraHealthMonitor, CameraRegistry, SessionTracker, SpatialModel
from .security import TamperEvidentAuditLog


# ---------------------------------------------------------------------------
# Голые выходы (JSON-контракты) для фронтенда Ильи
# ---------------------------------------------------------------------------


def build_dashboard_card_payload(
    match: MatchResult,
    emotion: Optional[EmotionResult] = None,
    demographics: Optional[DemographicsResult] = None,
    liveness: Optional[LivenessResult] = None,
    explainability: Optional[ExplainabilityResult] = None,
) -> Dict[str, Any]:
    """
    [FRONTEND CONTRACT] Единый JSON-выход для карточки распознавания на дашборде Ильи:
    - имя, уверенность, сигнал СКУД (`OPEN` / `DENY` / `ALERT`);
    - эмоция (`dominant_emotion`, `scores`);
    - бейдж возраста/пола (`"19, M"`);
    - состояние liveness + подсказка для UI («Моргните»);
    - полупрозрачный overlay тепловой карты Explainable AI (`overlay_png_b64`).
    """
    return {
        "schema_version": DB_SCHEMA_VERSION,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "camera_id": match.camera_id,
        "identity": {
            "matched": match.matched,
            "name": match.name,
            "status": match.status,
            "confidence": match.confidence,
            "distance": match.distance,
            "threshold": match.threshold,
            "signal": on_recognized(match, liveness=liveness).value,
            "box": match.box.to_tuple() if match.box else None,
        },
        "emotion": emotion.to_dict() if emotion else None,
        "demographics": demographics.to_dict() if demographics else None,
        "liveness": {
            **(liveness.to_dict() if liveness else {"is_live": None, "blink_detected": False}),
            "ui_prompt": None if (liveness and liveness.is_live) else "Пожалуйста, моргните в камеру",
        },
        "explainability": explainability.to_dict() if explainability else None,
    }


def build_reid_map_payload(
    registry: CameraRegistry,
    spatial_model: SpatialModel,
    session_tracker: SessionTracker,
) -> Dict[str, Any]:
    """
    [FRONTEND CONTRACT] Голый JSON-выход для интерактивной карты камер с треками Re-ID:
    узлы (камеры), рёбра (переходы) и активные маршруты сотрудников.
    """
    return {
        "schema_version": DB_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cameras": [c.to_dict() for c in registry.list_cameras()],
        "edges": spatial_model.export_topology(),
        "sessions": session_tracker.aggregate_sessions(),
    }


def build_multicam_grid_payload(
    registry: CameraRegistry,
    health_monitor: CameraHealthMonitor,
) -> Dict[str, Any]:
    """
    [FRONTEND CONTRACT] Голый JSON-выход для сетки камер (4+ камеры на одном экране)
    с индикаторами активности и failover-переключениями.
    """
    health = health_monitor.check_health()
    return {
        "schema_version": DB_SCHEMA_VERSION,
        "grid_cameras": [c.to_dict() for c in registry.list_cameras()],
        "health": health,
    }


def build_audit_table_payload(
    audit_log: TamperEvidentAuditLog,
    limit: int = 100,
) -> Dict[str, Any]:
    """
    [FRONTEND CONTRACT] Голый JSON-выход для таблицы посещений и индикатора целостности цепочки.
    """
    chain_ok, error = audit_log.verify_integrity()
    return {
        "schema_version": DB_SCHEMA_VERSION,
        "integrity_verified": chain_ok,
        "integrity_error": error,
        "rows": audit_log.list_records(limit=limit),
    }


# ---------------------------------------------------------------------------
# Голые интерфейсы (Protocols / Stubs) для подключения к бэкенду (Flask / MySQL / WS)
# ---------------------------------------------------------------------------


class MySQLRepositoryPort(Protocol):
    """[BACKEND PORT] Интерфейс сохранения/чтения эмбеддингов в MySQL (реализует бэкенд-команда)."""

    def save_embedding_blob(self, person_name: str, model_name: str, blob: bytes) -> None:
        ...

    def fetch_all_embeddings(self, model_name: str) -> List[Dict[str, Any]]:
        ...


class RealtimeEventBusPort(Protocol):
    """[BACKEND PORT] Интерфейс push-доставки событий на фронт (WebSocket / SSE)."""

    def publish(self, topic: str, payload: Dict[str, Any]) -> None:
        ...


class NoOpEventBus:
    """Голая заглушка шины событий до подключения Flask-SocketIO / SSE."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def publish(self, topic: str, payload: Dict[str, Any]) -> None:
        self.events.append(
            {
                "topic": topic,
                "payload": payload,
                "published_at": datetime.now(timezone.utc).isoformat(),
            }
        )
