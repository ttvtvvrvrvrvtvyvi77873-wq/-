"""
Мульти-камерная подсистема (SessionTracker, Deduplication, Registry, Spatial, Health, FrameQueue).
==================================================================================================

Надстройка поверх ядра `core.py` без изменения его контрактов:
1. `CameraConfig` и `CameraRegistry` — реестр камер, зон и приоритетов.
2. `CameraHealthMonitor` — heartbeat каждые 10 с, пометка неактивных (>30 с) и failover.
3. `SpatialModel` — ориентированный граф переходов между камерами, прогноз и аномалии.
4. `DeduplicationEngine` — окно дедупликации событий (по умолчанию 30 с).
5. `SessionTracker` — связывание распознаваний в единую сессию перемещений + агрегация вход/выход.
6. `FrameQueue` — потокобезопасная очередь кадров с политикой drop-oldest под высокую нагрузку.
"""

from __future__ import annotations

import logging
import queue
import threading
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger("face_recognizer.multicam")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class CameraConfig:
    """Метаданные и параметры отдельной камеры в мульти-камерной сети."""

    camera_id: str
    location: str  # Например: "вход", "коридор", "офис_101"
    resolution: Tuple[int, int] = (640, 480)
    fps: int = 30
    threshold_pct: int = 68
    is_active: bool = True
    last_heartbeat: datetime = field(default_factory=_utc_now)
    priority: int = 1  # Чем меньше число (1 = главная), тем выше приоритет в зоне
    zone: str = "default"
    stream_url: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "location": self.location,
            "resolution": list(self.resolution),
            "fps": self.fps,
            "threshold_pct": self.threshold_pct,
            "is_active": self.is_active,
            "last_heartbeat": self.last_heartbeat.isoformat(),
            "priority": self.priority,
            "zone": self.zone,
            "stream_url": self.stream_url,
        }


class CameraRegistry:
    """Потокобезопасный реестр всех подключённых камер."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cameras: Dict[str, CameraConfig] = {}

    def register_camera(self, config: CameraConfig) -> CameraConfig:
        """Регистрирует или обновляет конфигурацию камеры."""
        with self._lock:
            self._cameras[config.camera_id] = config
            logger.info(
                "CameraRegistry: зарегистрирована '%s' (%s, zone=%s, priority=%d)",
                config.camera_id,
                config.location,
                config.zone,
                config.priority,
            )
            return config

    def unregister_camera(self, camera_id: str) -> bool:
        """Удаляет камеру из реестра."""
        with self._lock:
            return self._cameras.pop(camera_id, None) is not None

    def get_camera(self, camera_id: str) -> Optional[CameraConfig]:
        with self._lock:
            return self._cameras.get(camera_id)

    def list_cameras(self, active_only: bool = False) -> List[CameraConfig]:
        with self._lock:
            cams = list(self._cameras.values())
            if active_only:
                cams = [c for c in cams if c.is_active]
            return sorted(cams, key=lambda c: (c.zone, c.priority, c.camera_id))

    def get_primary_for_zone(self, zone: str) -> Optional[CameraConfig]:
        """Возвращает активную камеру с наивысшим приоритетом для указанной зоны."""
        with self._lock:
            candidates = [
                c for c in self._cameras.values() if c.zone == zone and c.is_active
            ]
            if not candidates:
                return None
            return min(candidates, key=lambda c: (c.priority, c.camera_id))


class SpatialModel:
    """
    Граф топологии камер (камера 1 -> камера 2 -> камера 3).

    Используется для:
    - предсказания следующей камеры (прогрев кэша эмбеддингов);
    - детекции аномальных переходов (появился на камере 3, минуя камеру 2).
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # {src_camera: {dst_camera: (min_travel_sec, avg_travel_sec)}}
        self._edges: Dict[str, Dict[str, Tuple[float, float]]] = {}

    def add_edge(
        self,
        src_camera: str,
        dst_camera: str,
        avg_travel_sec: float = 30.0,
        min_travel_sec: float = 1.0,
        bidirectional: bool = True,
    ) -> None:
        """Добавляет допустимый физический переход между двумя камерами."""
        with self._lock:
            self._edges.setdefault(src_camera, {})[dst_camera] = (
                float(min_travel_sec),
                float(avg_travel_sec),
            )
            if bidirectional:
                self._edges.setdefault(dst_camera, {})[src_camera] = (
                    float(min_travel_sec),
                    float(avg_travel_sec),
                )

    def predict_next_cameras(self, camera_id: str) -> List[Dict[str, Any]]:
        """Возвращает список вероятных следующих камер, отсортированных по времени пути."""
        with self._lock:
            neighbors = self._edges.get(camera_id, {})
            ordered = sorted(neighbors.items(), key=lambda item: item[1][1])
            return [
                {
                    "camera_id": dst,
                    "min_travel_sec": min_t,
                    "avg_travel_sec": avg_t,
                }
                for dst, (min_t, avg_t) in ordered
            ]

    def get_neighbors(self, camera_id: str) -> List[str]:
        with self._lock:
            return list(self._edges.get(camera_id, {}).keys())

    def is_transition_anomalous(
        self,
        prev_camera: str,
        curr_camera: str,
        elapsed_sec: float,
    ) -> Tuple[bool, Optional[str]]:
        """
        Проверяет переход между камерами на физическую невозможность / пропуск промежуточной зоны.
        """
        if prev_camera == curr_camera:
            return False, None
        with self._lock:
            if not self._edges:
                return False, None
            neighbors = self._edges.get(prev_camera, {})
            if curr_camera not in neighbors:
                return (
                    True,
                    f"Неожиданный переход {prev_camera} -> {curr_camera} (нет прямого маршрута в графе)",
                )
            min_travel_sec, _ = neighbors[curr_camera]
            if elapsed_sec < min_travel_sec:
                return (
                    True,
                    f"Слишком быстрый переход {prev_camera} -> {curr_camera} "
                    f"({elapsed_sec:.1f}с < мин. {min_travel_sec:.1f}с)",
                )
            return False, None

    def export_topology(self) -> List[Dict[str, Any]]:
        """Экспортирует рёбра графа в JSON для визуализации карты камер на фронтенде."""
        with self._lock:
            edges: List[Dict[str, Any]] = []
            for src, dst_map in self._edges.items():
                for dst, (min_t, avg_t) in dst_map.items():
                    edges.append(
                        {
                            "from": src,
                            "to": dst,
                            "min_travel_sec": min_t,
                            "avg_travel_sec": avg_t,
                        }
                    )
            return edges


class CameraHealthMonitor:
    """
    Мониторинг состояния камер: heartbeat каждые 10 с, деактивация после 30 с простоя
    и автоматический подбор резервной соседней камеры (failover).
    """

    def __init__(
        self,
        registry: CameraRegistry,
        spatial_model: Optional[SpatialModel] = None,
        heartbeat_interval_sec: float = 10.0,
        offline_timeout_sec: float = 30.0,
    ) -> None:
        self._registry = registry
        self._spatial = spatial_model
        self.heartbeat_interval_sec = float(heartbeat_interval_sec)
        self.offline_timeout_sec = float(offline_timeout_sec)

    def heartbeat(self, camera_id: str, timestamp: Optional[datetime] = None) -> bool:
        """Обновляет метку активности камеры."""
        cam = self._registry.get_camera(camera_id)
        if cam is None:
            return False
        cam.last_heartbeat = timestamp or _utc_now()
        cam.is_active = True
        return True

    def check_health(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Проверяет все камеры, отключает зависшие и рассчитывает failover-переключения."""
        ref_now = now or _utc_now()
        offline: List[str] = []
        active: List[str] = []
        failover_map: Dict[str, Optional[str]] = {}

        for cam in self._registry.list_cameras(active_only=False):
            age_sec = (ref_now - cam.last_heartbeat).total_seconds()
            if age_sec > self.offline_timeout_sec:
                if cam.is_active:
                    logger.warning(
                        "CameraHealthMonitor: камера '%s' не отвечает %.1fс -> is_active=False",
                        cam.camera_id,
                        age_sec,
                    )
                cam.is_active = False
                offline.append(cam.camera_id)
            else:
                cam.is_active = True
                active.append(cam.camera_id)

        for failed_id in offline:
            failed_cam = self._registry.get_camera(failed_id)
            backup: Optional[str] = None
            if failed_cam is not None:
                # 1. Ищем активную камеру в той же зоне
                zone_primary = self._registry.get_primary_for_zone(failed_cam.zone)
                if zone_primary is not None:
                    backup = zone_primary.camera_id
                # 2. Если в зоне никого — ищем активного соседа в SpatialModel
                elif self._spatial is not None:
                    for neighbor_id in self._spatial.get_neighbors(failed_id):
                        neighbor = self._registry.get_camera(neighbor_id)
                        if neighbor is not None and neighbor.is_active:
                            backup = neighbor.camera_id
                            break
            failover_map[failed_id] = backup

        return {
            "checked_at": ref_now.isoformat(),
            "heartbeat_interval_sec": self.heartbeat_interval_sec,
            "offline_timeout_sec": self.offline_timeout_sec,
            "active_cameras": active,
            "offline_cameras": offline,
            "failover_map": failover_map,
        }


class DeduplicationEngine:
    """
    Окно дедупликации событий распознавания.

    Если тот же человек распознан на любой камере в пределах `window_sec` (30 с),
    повторное событие подавляется, не засоряя аудит-лог.
    """

    def __init__(self, window_sec: float = 30.0) -> None:
        self.window_sec = float(window_sec)
        self._lock = threading.Lock()
        self._last_seen: Dict[str, Tuple[datetime, str]] = {}

    def should_emit(
        self,
        person_name: str,
        camera_id: str,
        timestamp: Optional[datetime] = None,
    ) -> bool:
        """Возвращает True, если событие нужно записать (не является дубликатом в окне)."""
        now = timestamp or _utc_now()
        key = person_name.strip().lower()
        with self._lock:
            prev = self._last_seen.get(key)
            if prev is not None:
                prev_time, _ = prev
                if (now - prev_time).total_seconds() < self.window_sec:
                    return False
            self._last_seen[key] = (now, camera_id)
            return True

    def reset(self) -> None:
        with self._lock:
            self._last_seen.clear()


@dataclass
class SessionStep:
    """Одна точка маршрута человека на конкретной камере."""

    camera_id: str
    location: str
    timestamp: str
    confidence: float


@dataclass
class PersonSession:
    """Активная или завершённая сессия перемещения человека по зданию."""

    session_id: str
    person_name: str
    started_at: datetime
    last_seen_at: datetime
    last_camera_id: str
    path: List[SessionStep] = field(default_factory=list)
    anomalies: List[str] = field(default_factory=list)
    sightings_count: int = 0
    is_closed: bool = False

    def to_aggregated_dict(self) -> Dict[str, Any]:
        """Агрегированное представление сессии (вход, выход, длительность, маршрут)."""
        duration_sec = max(0.0, (self.last_seen_at - self.started_at).total_seconds())
        unique_cameras: List[str] = []
        for step in self.path:
            if not unique_cameras or unique_cameras[-1] != step.camera_id:
                unique_cameras.append(step.camera_id)
        return {
            "session_id": self.session_id,
            "person_name": self.person_name,
            "entered_at": self.started_at.isoformat(),
            "exited_at": self.last_seen_at.isoformat(),
            "duration_sec": round(duration_sec, 1),
            "last_camera_id": self.last_camera_id,
            "visited_cameras": unique_cameras,
            "sightings_count": self.sightings_count,
            "anomalies": list(self.anomalies),
            "is_closed": self.is_closed,
            "path": [asdict(s) for s in self.path],
        }


class SessionTracker:
    """
    Трекинг сессий и re-identification человека между камерами + агрегация событий.

    Если тот же человек появился на другой камере меньше чем через `session_timeout_sec`
    (по умолчанию 5 минут), событие связывается в текущую сессию, проверяется граф
    переходов `SpatialModel` и выдаётся прогноз следующей камеры.
    """

    def __init__(
        self,
        registry: Optional[CameraRegistry] = None,
        spatial_model: Optional[SpatialModel] = None,
        dedup: Optional[DeduplicationEngine] = None,
        session_timeout_sec: float = 300.0,
    ) -> None:
        self._lock = threading.RLock()
        self._registry = registry
        self._spatial = spatial_model
        self._dedup = dedup or DeduplicationEngine(window_sec=30.0)
        self.session_timeout_sec = float(session_timeout_sec)
        self._active: Dict[str, PersonSession] = {}
        self._history: List[PersonSession] = []

    def record_sighting(
        self,
        person_name: str,
        camera_id: str,
        confidence: float,
        timestamp: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Фиксирует распознавание, применяет дедупликацию и обновляет/создаёт сессию.
        """
        now = timestamp or _utc_now()
        cam_cfg = self._registry.get_camera(camera_id) if self._registry else None
        location = cam_cfg.location if cam_cfg else camera_id
        emitted = self._dedup.should_emit(person_name, camera_id, timestamp=now)

        with self._lock:
            existing = self._active.get(person_name)
            is_new_session = False
            anomaly_msg: Optional[str] = None

            if existing is None or (now - existing.last_seen_at).total_seconds() > self.session_timeout_sec:
                if existing is not None:
                    existing.is_closed = True
                    self._history.append(existing)
                session = PersonSession(
                    session_id=str(uuid.uuid4())[:12],
                    person_name=person_name,
                    started_at=now,
                    last_seen_at=now,
                    last_camera_id=camera_id,
                    sightings_count=1,
                )
                session.path.append(
                    SessionStep(
                        camera_id=camera_id,
                        location=location,
                        timestamp=now.isoformat(),
                        confidence=round(float(confidence), 4),
                    )
                )
                self._active[person_name] = session
                is_new_session = True
            else:
                session = existing
                elapsed = (now - session.last_seen_at).total_seconds()
                if self._spatial is not None:
                    is_anom, reason = self._spatial.is_transition_anomalous(
                        session.last_camera_id, camera_id, elapsed
                    )
                    if is_anom and reason:
                        anomaly_msg = reason
                        session.anomalies.append(reason)
                        logger.warning("SessionTracker anomaly [%s]: %s", person_name, reason)

                session.last_seen_at = now
                session.sightings_count += 1
                if emitted or session.last_camera_id != camera_id:
                    session.path.append(
                        SessionStep(
                            camera_id=camera_id,
                            location=location,
                            timestamp=now.isoformat(),
                            confidence=round(float(confidence), 4),
                        )
                    )
                session.last_camera_id = camera_id

            predicted_next = (
                self._spatial.predict_next_cameras(camera_id) if self._spatial else []
            )
            return {
                "session_id": session.session_id,
                "person_name": person_name,
                "camera_id": camera_id,
                "location": location,
                "is_new_session": is_new_session,
                "deduplicated": not emitted,
                "anomaly": anomaly_msg,
                "predicted_next_cameras": predicted_next,
                "session": session.to_aggregated_dict(),
            }

    def close_stale_sessions(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Закрывает все сессии, неактивные дольше `session_timeout_sec`."""
        ref_now = now or _utc_now()
        closed: List[Dict[str, Any]] = []
        with self._lock:
            stale_names = [
                name
                for name, sess in self._active.items()
                if (ref_now - sess.last_seen_at).total_seconds() > self.session_timeout_sec
            ]
            for name in stale_names:
                sess = self._active.pop(name)
                sess.is_closed = True
                self._history.append(sess)
                closed.append(sess.to_aggregated_dict())
        return closed

    def aggregate_sessions(self, person_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        EventAggregation: возвращает агрегированные интервалы пребывания (вход/выход/маршрут)
        вместо десятков сырых распознаваний.
        """
        with self._lock:
            all_sessions = list(self._history) + list(self._active.values())
            if person_name is not None:
                target = person_name.strip().lower()
                all_sessions = [s for s in all_sessions if s.person_name.strip().lower() == target]
            return [s.to_aggregated_dict() for s in all_sessions]


@dataclass
class QueuedFrame:
    """Элемент асинхронной очереди кадров от конкретной камеры."""

    camera_id: str
    frame: Any
    enqueued_at: datetime = field(default_factory=_utc_now)


class FrameQueue:
    """
    Потокобезопасная очередь кадров для мульти-камерной нагрузки (например, 4 камеры × 30 fps).

    Использует политику drop-oldest на каждую камеру, чтобы при пике нагрузки не росла
    задержка и не переполнялась RAM.
    """

    def __init__(self, max_per_camera: int = 4) -> None:
        self.max_per_camera = max(1, int(max_per_camera))
        self._lock = threading.Lock()
        self._not_empty = threading.Condition(self._lock)
        self._buffers: Dict[str, Deque[QueuedFrame]] = {}
        self._rr_order: Deque[str] = deque()
        self._dropped_total: int = 0
        self._processed_total: int = 0
        self._stop_event = threading.Event()
        self._workers: List[threading.Thread] = []

    def push_frame(self, camera_id: str, frame: Any) -> bool:
        """Кладёт свежий кадр в буфер камеры; при переполнении вытесняет самый старый кадр."""
        dropped = False
        with self._not_empty:
            buf = self._buffers.get(camera_id)
            if buf is None:
                buf = deque()
                self._buffers[camera_id] = buf
                self._rr_order.append(camera_id)
            if len(buf) >= self.max_per_camera:
                buf.popleft()
                self._dropped_total += 1
                dropped = True
            buf.append(QueuedFrame(camera_id=camera_id, frame=frame))
            self._not_empty.notify()
        return not dropped

    def pop_frame(self, timeout: float = 0.05) -> Optional[QueuedFrame]:
        """Извлекает следующий кадр по round-robin между камерами (справедливое планирование)."""
        with self._not_empty:
            end_wait = _utc_now() + timedelta(seconds=timeout)
            while True:
                for _ in range(len(self._rr_order)):
                    cam_id = self._rr_order[0]
                    self._rr_order.rotate(-1)
                    buf = self._buffers[cam_id]
                    if buf:
                        item = buf.popleft()
                        self._processed_total += 1
                        return item
                remaining = (end_wait - _utc_now()).total_seconds()
                if remaining <= 0 or self._stop_event.is_set():
                    return None
                self._not_empty.wait(timeout=remaining)

    def start_workers(
        self,
        handler: Callable[[QueuedFrame], Any],
        num_workers: int = 2,
    ) -> None:
        """Запускает пул фоновых воркеров для обработки очереди кадров."""
        self._stop_event.clear()

        def _worker_loop() -> None:
            while not self._stop_event.is_set():
                item = self.pop_frame(timeout=0.05)
                if item is None:
                    continue
                try:
                    handler(item)
                except Exception as exc:
                    logger.error("FrameQueue worker error [%s]: %s", item.camera_id, exc)

        for idx in range(max(1, int(num_workers))):
            t = threading.Thread(target=_worker_loop, name=f"frame-worker-{idx}", daemon=True)
            t.start()
            self._workers.append(t)

    def stop_workers(self, timeout: float = 2.0) -> None:
        """Корректно останавливает все фоновые воркеры очереди."""
        self._stop_event.set()
        with self._not_empty:
            self._not_empty.notify_all()
        for t in self._workers:
            t.join(timeout=timeout)
        self._workers.clear()

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            pending_per_cam = {cam_id: len(buf) for cam_id, buf in self._buffers.items()}
            return {
                "max_per_camera": self.max_per_camera,
                "pending_total": sum(pending_per_cam.values()),
                "pending_per_camera": pending_per_cam,
                "processed_total": self._processed_total,
                "dropped_total": self._dropped_total,
                "active_workers": sum(1 for t in self._workers if t.is_alive()),
            }
