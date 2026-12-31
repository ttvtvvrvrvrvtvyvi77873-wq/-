#!/usr/bin/env python3
"""
Control Plane Orchestrator & ML Worker v5.0 (`cpp_app/scripts/ml_worker.py`).
=============================================================================

Запускается локально из нативного C++17 приложения `Cerberus.exe` (Control Plane)
и общается с ним через JSON-строки (stdin -> stdout) — никогда не торчит в интернет!

Интегрирует модульную структуру `modules/`:
  - `modules/recognition/`    — детектор лиц HD 720p, 200d CLAHE+HOG+Lab, Зашёл/Ушёл
  - `modules/database/`       — Yandex Cloud YDB (РФ, Always Free, 152-ФЗ) / PostgreSQL / SQLite + бэкапы
  - `modules/cameras/`        — управление камерами и зонами (добавить / удалить)
  - `modules/secrets_vault/`  — ключи AES-256 / HMAC / пароли облачной БД в `.env`
  - `modules/monitoring/`     — мониторинг CPU, RAM, диска, статуса ML, БД и веб-сервера
  - `modules/web_portal/`     — включение / выключение веб-портала (Data Plane) одной кнопкой
  - `backend/db.py`           — общая база пользователей (RBAC-заявки), людей, посещений и аудита
"""

from __future__ import annotations

import csv
import datetime as dt
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent
for candidate in (REPO_ROOT, REPO_ROOT / "face_recognition_module", REPO_ROOT / "face_recognizer"):
    if candidate.exists() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from backend.config import get_config, load_dotenv_file
from backend.dependency_setup import ensure_required_ml_dependencies
from backend.db import Database
from modules.cameras import CameraRegistry
from modules.database import (
    DEFAULT_YDB_DATABASE,
    DEFAULT_YDB_ENDPOINT,
    DEFAULT_YDB_NAME,
    RetentionScheduler,
    create_local_backup,
    detect_db_config,
    ensure_retention_settings_file,
    list_local_backups,
    load_retention_settings,
    normalize_ydb_connection,
    resolve_settings_path,
    sync_snapshot_to_cloud,
    test_cloud_connection,
    validate_ydb_sa_key_file,
)
from modules.monitoring import collect_system_health
from modules.recognition import (
    DESCRIPTOR_VERSION,
    FaceDetectorHelper,
    PresenceTracker,
    compute_enrollment_descriptors,
    compute_face_descriptor,
    make_portrait_crop,
    match_against_people,
    read_bgr_unicode,
    save_bgr_unicode,
    write_bgr_to_bmp,
)
from modules.recognition import detector as _rec_det
from modules.secrets_vault import SecretsVault
from modules.web_portal import WebServerController

load_dotenv_file(REPO_ROOT / ".env")

DATA_DIR = REPO_ROOT / "desktop_data"
PHOTOS_DIR = DATA_DIR / "photos"
JOURNAL_PHOTOS_DIR = DATA_DIR / "journal_photos"
BACKUP_DIR = DATA_DIR / "backups"
LIVE_BRIDGE_DIR = DATA_DIR / "live_bridge"
LIVE_WEB_FRAME = LIVE_BRIDGE_DIR / "live_web.jpg"
LIVE_WEB_META = LIVE_BRIDGE_DIR / "live_web_meta.json"
WEB_INBOX_DIR = DATA_DIR / "web_inbox"
STORE_FILE = DATA_DIR / "cerberus_desktop.json"
FRAME_DIR = Path(tempfile.gettempdir()) / "cerberus_live"

CV2_OK = _rec_det.CV2_OK
NP_OK = _rec_det.NP_OK
cv2 = _rec_det.cv2
np = _rec_det.np

PIL_OK = False
try:
    from PIL import Image, ImageDraw, ImageFont  # type: ignore

    PIL_OK = True
except Exception:
    Image = ImageDraw = ImageFont = None  # type: ignore

ML_OK = False
ML_MODULE_NAME = "none"
try:
    import face_recognizer as _ml_core  # type: ignore  # noqa: F401

    ML_OK = True
    ML_MODULE_NAME = "face_recognizer"
except Exception:
    try:
        import face_recognition_module as _ml_core  # type: ignore  # noqa: F401

        ML_OK = True
        ML_MODULE_NAME = "face_recognition_module"
    except Exception:
        ML_OK = False

_STDOUT_LOCK = threading.Lock()


def emit(payload: Dict[str, Any]) -> None:
    """Отправляет одну JSON-строку в C++ приложение."""
    line = json.dumps(payload, ensure_ascii=False)
    with _STDOUT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def emit_log(message: str) -> None:
    emit({"event": "log", "message": message})


def now_date() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d")


def now_time() -> str:
    return dt.datetime.now().strftime("%H:%M:%S")


class DesktopStore:
    """Локальное хранилище биометрических векторов + двусторонняя синхронизация с общей SQL-базой."""

    def __init__(self, detector: FaceDetectorHelper, shared_db: Database) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
        JOURNAL_PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
        WEB_INBOX_DIR.mkdir(parents=True, exist_ok=True)
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        FRAME_DIR.mkdir(parents=True, exist_ok=True)
        self.detector = detector
        self.shared_db = shared_db
        self.lock = threading.RLock()
        self.data: Dict[str, Any] = {"next_person_id": 1, "next_journal_id": 1, "people": [], "journal": []}
        self._load()
        self.upgrade_legacy_descriptors()
        self._sync_people_to_shared_db()

    def _load(self) -> None:
        with self.lock:
            if STORE_FILE.exists():
                try:
                    loaded = json.loads(STORE_FILE.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        self.data["people"] = loaded.get("people", [])
                        self.data["journal"] = loaded.get("journal", [])
                        self.data["next_person_id"] = int(loaded.get("next_person_id", len(self.data["people"]) + 1))
                        self.data["next_journal_id"] = int(loaded.get("next_journal_id", len(self.data["journal"]) + 1))
                except Exception as exc:
                    emit_log(f"[Хранилище] Ошибка чтения JSON, создана чистая база: {exc}")
            self._import_from_shared_db()

    def _import_from_shared_db(self) -> None:
        try:
            existing_names = {str(p.get("name", "")).strip().lower() for p in self.data["people"]}
            changed = False
            for r in self.shared_db.list_people():
                full_name = str(r.get("full_name") or f"Участник #{r['id']}").strip()
                if full_name.lower() in existing_names:
                    continue
                existing_names.add(full_name.lower())
                self.data["people"].append(
                    {
                        "id": self.data["next_person_id"],
                        "name": full_name,
                        "group": r["group_name"] or "Общая",
                        "active": bool(r["active"]),
                        "photo_count": int(r.get("reference_count", 0)),
                        "photo_path": str(r.get("photo_path", "")),
                        "added_at": str(r.get("added", now_date()))[:10],
                        "last_seen": "",
                        "is_inside": bool(r.get("is_inside", False)),
                        "last_action": str(r.get("last_action", "")),
                        "desc_ver": DESCRIPTOR_VERSION,
                        "descriptors": [],
                        "descriptor": [],
                    }
                )
                self.data["next_person_id"] += 1
                changed = True
            if changed:
                self._save()
        except Exception:
            pass

    def _sync_people_to_shared_db(self) -> None:
        """Синхронизирует карточки людей из C++ консоли в общую БД веб-портала."""
        with self.lock:
            for p in self.data["people"]:
                parts = str(p.get("name", "")).strip().split(" ", 1)
                first = parts[0] if parts else "Сотрудник"
                last = parts[1] if len(parts) > 1 else ""
                try:
                    self.shared_db.upsert_person(
                        first_name=first,
                        last_name=last,
                        group_name=str(p.get("group", "Общая")),
                        active=bool(p.get("active", True)),
                        reference_count=max(1 if p.get("photo_path") else 0, int(p.get("photo_count", 0))),
                        photo_path=str(p.get("photo_path", "")),
                    )
                except Exception:
                    pass

    def upgrade_legacy_descriptors(self) -> None:
        if not _rec_det.CV2_OK or not _rec_det.NP_OK:
            return
        changed = False
        with self.lock:
            for p in self.data["people"]:
                if p.get("desc_ver") == DESCRIPTOR_VERSION and p.get("descriptors"):
                    continue
                photo = str(p.get("photo_path", ""))
                if not photo or not Path(photo).exists():
                    continue
                img = read_bgr_unicode(photo)
                if img is None:
                    continue
                boxes = self.detector.detect(img, sensitive=True)
                crop = img[boxes[0][1] : boxes[0][1] + boxes[0][3], boxes[0][0] : boxes[0][0] + boxes[0][2]] if boxes else img
                descs = compute_enrollment_descriptors(crop)
                if descs:
                    p["descriptors"] = descs
                    p["descriptor"] = descs[0]
                    p["desc_ver"] = DESCRIPTOR_VERSION
                    changed = True
            if changed:
                self._save()
                emit_log("[ML] Эталоны лиц обновлены до точного 200-мерного формата.")

    def _save(self) -> None:
        with self.lock:
            tmp = STORE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, STORE_FILE)

    def public_people(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [
                {
                    "id": int(p["id"]),
                    "name": str(p["name"]),
                    "group": str(p.get("group", "Общая")),
                    "active": bool(p.get("active", True)),
                    "photo_count": int(p.get("photo_count", 0)),
                    "photo_path": str(p.get("photo_path", "")),
                    "added_at": str(p.get("added_at", "")),
                    "last_seen": str(p.get("last_seen", "")),
                    "is_inside": bool(p.get("is_inside", False)),
                    "last_action": str(p.get("last_action", "")),
                }
                for p in self.data["people"]
            ]

    def public_journal(self, limit: int = 200) -> List[Dict[str, Any]]:
        with self.lock:
            out = []
            for e in self.data["journal"][:limit]:
                item = dict(e)
                item.setdefault("photo_path", "")
                out.append(item)
            return out

    def add_person(
        self,
        name: str,
        group: str,
        photo_path: str = "",
        descriptors: Optional[List[List[float]]] = None,
    ) -> Dict[str, Any]:
        with self.lock:
            pid = int(self.data["next_person_id"])
            self.data["next_person_id"] = pid + 1
            saved_photo = ""
            photo_count = 0
            if photo_path and Path(photo_path).exists():
                ext = Path(photo_path).suffix.lower() or ".jpg"
                dest = PHOTOS_DIR / f"person_{pid}{ext}"
                if Path(photo_path).resolve() != dest.resolve():
                    shutil.copy2(photo_path, dest)
                saved_photo = str(dest)
                photo_count = 1
            descs = descriptors or []
            rec = {
                "id": pid,
                "name": name.strip(),
                "group": group.strip() or "Общая",
                "active": True,
                "photo_count": photo_count,
                "photo_path": saved_photo,
                "added_at": now_date(),
                "last_seen": "",
                "is_inside": False,
                "last_action": "",
                "desc_ver": DESCRIPTOR_VERSION,
                "descriptors": descs,
                "descriptor": descs[0] if descs else [],
            }
            self.data["people"].insert(0, rec)
            self._save()

            # Пишем в общую SQL-базу, чтобы веб-портал сразу видел сотрудника
            parts = rec["name"].split(" ", 1)
            self.shared_db.upsert_person(
                first_name=parts[0],
                last_name=parts[1] if len(parts) > 1 else "",
                group_name=rec["group"],
                active=True,
                reference_count=photo_count,
                photo_path=saved_photo,
            )
            try:
                sched_row = self.shared_db.ensure_schedule_group_exists(rec["group"])
                if sched_row and sched_row.get("needs_setup"):
                    emit_log(
                        f"[Расписание] Новая группа «{rec['group']}» добавлена во вкладку «Расписание» — настройте её часы работы/учёбы."
                    )
                    self.shared_db.add_notification(
                        "warning",
                        f"Новая группа: {rec['group']}",
                        f"Появилась группа «{rec['group']}». Откройте вкладку «Расписание», чтобы настроить её график по дням недели.",
                    )
            except Exception:
                pass
            self.shared_db.log_admin_action("local-admin@control-plane", f"Добавил в базу: {rec['name']} ({rec['group']})", "bi-person-plus-fill", "success")
            return rec

    def delete_person(self, pid: int) -> bool:
        with self.lock:
            target = next((p for p in self.data["people"] if int(p["id"]) == pid), None)
            if not target:
                return False
            self.data["people"] = [p for p in self.data["people"] if int(p["id"]) != pid]
            self._save()
            sql_person = self.shared_db.get_person_by_name(str(target["name"]))
            if sql_person:
                self.shared_db.delete_person(int(sql_person["id"]))
            self.shared_db.log_admin_action("local-admin@control-plane", f"Удалил из базы: {target['name']}", "bi-person-x-fill", "danger")
            return True

    def toggle_person(self, pid: int) -> Optional[bool]:
        with self.lock:
            for p in self.data["people"]:
                if int(p["id"]) == pid:
                    p["active"] = not bool(p.get("active", True))
                    self._save()
                    sql_person = self.shared_db.get_person_by_name(str(p["name"]))
                    if sql_person:
                        self.shared_db.update_person_meta(int(sql_person["id"]), {"active": p["active"]})
                    return bool(p["active"])
            return None

    def inside_count(self) -> int:
        with self.lock:
            return sum(1 for p in self.data["people"] if bool(p.get("is_inside", False)))

    def record_person_pass(self, pid: int, when_str: str) -> str:
        with self.lock:
            for p in self.data["people"]:
                if int(p["id"]) == pid:
                    new_inside, action = PresenceTracker.next_state(bool(p.get("is_inside", False)))
                    p["is_inside"] = new_inside
                    p["last_action"] = action
                    p["last_seen"] = when_str
                    self._save()
                    return action
            return "Зашёл"

    def add_journal_entry(
        self,
        name: str,
        group: str,
        status: str,
        confidence_pct: int,
        latency_ms: int,
        camera_id: str = "0",
        camera_label: str = "",
        photo_path: str = "",
        snapshot_bgr: Any = None,
        event_time: Optional[str] = None,
        event_date: Optional[str] = None,
        sync_to_shared_db: bool = True,
    ) -> Dict[str, Any]:
        with self.lock:
            jid = int(self.data["next_journal_id"])
            self.data["next_journal_id"] = jid + 1
            final_photo = photo_path
            if snapshot_bgr is not None and _rec_det.CV2_OK:
                snap_dest = JOURNAL_PHOTOS_DIR / f"evt_{jid}.jpg"
                thumb = _rec_det.cv2.resize(snapshot_bgr, (256, 256), interpolation=_rec_det.cv2.INTER_AREA)
                if save_bgr_unicode(snap_dest, thumb, quality=94):
                    final_photo = str(snap_dest)

            t_now = event_time or now_time()
            d_now = event_date or now_date()
            entry = {
                "id": jid,
                "name": name,
                "group": group,
                "date": d_now,
                "time": t_now,
                "status": status,
                "confidence_pct": int(confidence_pct),
                "latency_ms": int(latency_ms),
                "camera_id": str(camera_id),
                "camera_label": str(camera_label or camera_id),
                "photo_path": final_photo,
            }
            self.data["journal"].insert(0, entry)
            self.data["journal"] = self.data["journal"][:500]
            self._save()

            if sync_to_shared_db:
                # Записываем проход в общую SQL-базу, чтобы сотрудники с соответствующими разрешениями Data Plane сразу его видели.
                if status in ("Зашёл", "Ушёл"):
                    cfg = get_config()
                    try:
                        self.shared_db.record_attendance(
                            person_name=name,
                            camera_id=camera_id,
                            confidence=confidence_pct / 100.0,
                            work_start_hour=cfg.work_start_hour,
                            work_start_minute=cfg.work_start_minute,
                            action_override=status,
                        )
                    except Exception:
                        pass
                elif status == "Неизвестный":
                    try:
                        self.shared_db.add_notification(
                            "warning",
                            "Неизвестное лицо на камере",
                            f"Зафиксирован неизвестный посетитель ({camera_label or camera_id}, {t_now}).",
                        )
                    except Exception:
                        pass
            return entry

    def match_descriptor(
        self,
        desc: List[float],
        desc_flip: Optional[List[float]],
        threshold_pct: int,
    ) -> Tuple[Optional[Dict[str, Any]], int]:
        with self.lock:
            return match_against_people(self.data["people"], desc, desc_flip, threshold_pct)

    def today_visits_count(self) -> int:
        today = now_date()
        with self.lock:
            return sum(1 for e in self.data["journal"] if e.get("date") == today)

    def _safe_remove_journal_photo(self, photo_path: str) -> None:
        if not photo_path:
            return
        try:
            p = Path(photo_path).resolve()
            if p.exists() and p.is_file() and p.parent == JOURNAL_PHOTOS_DIR.resolve():
                p.unlink()
        except Exception:
            pass

    def delete_journal_entry(self, jid: int) -> bool:
        with self.lock:
            target = next((e for e in self.data["journal"] if int(e.get("id", 0)) == int(jid)), None)
            if not target:
                return False
            self._safe_remove_journal_photo(str(target.get("photo_path", "")))
            self.data["journal"] = [e for e in self.data["journal"] if int(e.get("id", 0)) != int(jid)]
            self._save()
            return True

    def clear_journal_by_scope(self, scope: str) -> int:
        """
        Очищает журнал проходов по категории:
          - `all`     -> удалить ВСЕ записи журнала проходов
          - `entered` -> удалить только «Зашли» (не Неизвестный и не Ушёл)
          - `exited`  -> удалить только «Ушли»
          - `unknown` -> удалить только «Неизвестные»
        """
        clean_scope = str(scope or "all").strip().lower()
        with self.lock:
            kept: List[Dict[str, Any]] = []
            removed = 0
            for e in self.data["journal"]:
                st = str(e.get("status", ""))
                should_del = False
                if clean_scope == "all":
                    should_del = True
                elif clean_scope in ("entered", "in", "1"):
                    should_del = st not in ("Неизвестный", "Ушёл")
                elif clean_scope in ("exited", "out", "2"):
                    should_del = st == "Ушёл"
                elif clean_scope in ("unknown", "3"):
                    should_del = st == "Неизвестный"

                if should_del:
                    self._safe_remove_journal_photo(str(e.get("photo_path", "")))
                    removed += 1
                else:
                    kept.append(e)

            if removed > 0:
                self.data["journal"] = kept
                self._save()
                if clean_scope == "all":
                    try:
                        self.shared_db.clear_attendance()
                    except Exception:
                        pass
            return removed

    def purge_old_journal(
        self,
        cutoff_date: str,
        allowed_photos_dir: Optional[Path] = None,
    ) -> Tuple[int, int]:
        """Удаляет записи настольного журнала старше `cutoff_date` (`YYYY-MM-DD`) и их снимки."""
        photos_root = (allowed_photos_dir or JOURNAL_PHOTOS_DIR).resolve()
        removed_entries = 0
        removed_photos = 0
        with self.lock:
            kept: List[Dict[str, Any]] = []
            for e in self.data["journal"]:
                entry_date = str(e.get("date", "")).strip()
                if entry_date and entry_date < cutoff_date:
                    photo_str = str(e.get("photo_path", "")).strip()
                    if photo_str:
                        try:
                            cand = Path(photo_str).resolve()
                            cand.relative_to(photos_root)
                            if cand.is_file():
                                cand.unlink(missing_ok=True)
                                removed_photos += 1
                        except Exception:
                            pass
                    removed_entries += 1
                else:
                    kept.append(e)
            if removed_entries > 0:
                self.data["journal"] = kept
                self._save()
        return removed_entries, removed_photos

    def export_csv(self, out_path: Path) -> int:
        with self.lock:
            rows = list(self.data["journal"])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow(["ID", "Дата", "Время", "Кто", "Группа / Отдел", "Событие (Вход/Выход)", "Совпадение (%)", "Задержка (мс)", "Где (Камера)", "Фото"])
            for r in rows:
                writer.writerow(
                    [
                        r.get("id", ""),
                        r.get("date", ""),
                        r.get("time", ""),
                        r.get("name", ""),
                        r.get("group", ""),
                        r.get("status", ""),
                        r.get("confidence_pct", 0),
                        r.get("latency_ms", 0),
                        r.get("camera_id", "Главный вход"),
                        r.get("photo_path", ""),
                    ]
                )
        return len(rows)


class CameraEngine:
    """Живой захват веб-камеры OpenCV HD 720p + детекция + распознавание + BMP-кадры."""

    def __init__(
        self,
        store: DesktopStore,
        detector: FaceDetectorHelper,
        recognition_semaphore: Optional[threading.Semaphore] = None,
        presence_tracker: Optional[PresenceTracker] = None,
    ) -> None:
        self.store = store
        self.detector = detector
        self.recognition_semaphore = recognition_semaphore or threading.Semaphore(1)
        self.presence = presence_tracker or PresenceTracker(person_cooldown_sec=12.0, unknown_cooldown_sec=20.0)
        self.running = False
        self.connected = False
        self.camera_index = 0
        self.camera_id = 0
        self.camera_source: Any = 0
        self.camera_label = "Камера #0 · Главный вход"
        self.threshold_pct = 68
        self.thread: Optional[threading.Thread] = None
        self.last_raw_frame: Any = None
        self.last_face_box: Optional[Tuple[int, int, int, int]] = None
        self.frame_lock = threading.Lock()
        self.capture_lock = threading.Lock()
        self.capture: Any = None
        self.ping_pong = 0
        self.publish_desktop_frames = True
        self._last_web_pub = 0.0
        LIVE_BRIDGE_DIR.mkdir(parents=True, exist_ok=True)

    def _write_web_meta(self, payload: Dict[str, Any]) -> None:
        try:
            LIVE_BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
            meta_path = LIVE_BRIDGE_DIR / f"live_web_meta_{self.camera_id}.json"
            tmp_meta = meta_path.with_suffix(".json.tmp")
            payload["camera_id"] = self.camera_id
            tmp_meta.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_meta, meta_path)
        except Exception:
            pass

    def _clear_web_state(self) -> None:
        self._write_web_meta(
            {
                "active": False,
                "source": "idle",
                "camera_index": self.camera_index,
                "camera_label": self.camera_label,
                "faces": 0,
                "matched_name": "",
                "matched_action": "",
                "confidence_pct": 0,
                "latency_ms": 0,
                "updated_at": time.time(),
            }
        )

    def _publish_web_frame(
        self,
        drawn: Any,
        faces_n: int,
        matched_name: str,
        matched_action: str,
        conf: int,
        latency_ms: int,
    ) -> None:
        now_ts = time.time()
        # Веб-кадр каждой камеры хранится отдельно, потоки не перезаписывают друг друга.
        if now_ts - self._last_web_pub < 0.1:
            return
        self._last_web_pub = now_ts
        cv2_mod = _rec_det.cv2
        if cv2_mod is None or drawn is None:
            return
        try:
            LIVE_BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
            h, w = drawn.shape[:2]
            ok, buf = cv2_mod.imencode(".jpg", drawn, [int(cv2_mod.IMWRITE_JPEG_QUALITY), 92])
            if ok:
                frame_path = LIVE_BRIDGE_DIR / f"live_web_{self.camera_id}.jpg"
                tmp_jpg = frame_path.with_suffix(".jpg.tmp")
                tmp_jpg.write_bytes(buf.tobytes())
                os.replace(tmp_jpg, frame_path)
            self._write_web_meta(
                {
                    "active": True,
                    "source": "desktop_app",
                    "camera_id": self.camera_id,
                    "camera_index": self.camera_index,
                    "camera_label": self.camera_label,
                    "frame_width": int(w),
                    "frame_height": int(h),
                    "faces": int(faces_n),
                    "matched_name": str(matched_name or ""),
                    "matched_action": str(matched_action or ""),
                    "confidence_pct": int(conf),
                    "latency_ms": int(latency_ms),
                    "updated_at": now_ts,
                }
            )
        except Exception:
            pass

    def start(
        self,
        camera_index: int = 0,
        threshold_pct: int = 68,
        label: str = "",
        camera_id: int = 0,
        source: Any = None,
        resolution: Tuple[int, int] = (1280, 720),
        target_fps: int = 10,
    ) -> bool:
        if not _rec_det.CV2_OK:
            emit({"event": "camera_error", "camera_id": int(camera_id), "message": "OpenCV (cv2) ещё не установлен. Откройте «Система и БД» -> Установить пакеты."})
            return False
        if not self.stop():
            emit({"event": "camera_error", "camera_id": int(camera_id), "message": "Предыдущая сессия камеры ещё завершается. Повторите запуск через несколько секунд."})
            return False
        self.camera_id = int(camera_id)
        self.camera_source = camera_index if source is None else source
        try:
            self.camera_index = int(self.camera_source)
        except (TypeError, ValueError):
            self.camera_index = -1
        self.threshold_pct = int(threshold_pct)
        self.target_resolution = (max(320, int(resolution[0])), max(240, int(resolution[1])))
        self.target_fps = max(1, min(15, int(target_fps)))
        self.camera_label = label.strip() or f"Камера #{self.camera_index if self.camera_index >= 0 else self.camera_id}"
        self.running = True
        self.thread = threading.Thread(target=self._loop, name=f"camera-{self.camera_id}", daemon=True)
        self.thread.start()
        return True

    def stop(self) -> bool:
        had_thread = self.thread is not None
        self.running = False
        self.connected = False
        # Serialize release with cap.read(): never release an OpenCV handle
        # while its owning worker is inside the backend read call.
        # A backend may block in cap.read(). Bound lock acquisition so
        # the UI/worker command never hangs behind a disconnected device.
        # If the read still owns the lock, it will observe running=False and
        # release its own capture when it returns.
        acquired = self.capture_lock.acquire(timeout=1.0)
        if acquired:
            try:
                cap = self.capture
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    self.capture = None
            finally:
                self.capture_lock.release()
        thread = self.thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        stopped = thread is None or not thread.is_alive()
        if stopped:
            self.thread = None
            if self.publish_desktop_frames:
                self._clear_web_state()
            if had_thread:
                emit({"event": "camera_worker_stopped", "camera_id": self.camera_id})
        return stopped

    def _draw_label(self, img: Any, text: str, x: int, y: int, color_bgr: Tuple[int, int, int]) -> Any:
        cv2_mod = _rec_det.cv2
        np_mod = _rec_det.np
        fw = img.shape[1] if img is not None else 640
        font_px = max(18, min(32, int(round(fw / 38.0))))
        if PIL_OK and Image is not None:
            try:
                rgb = cv2_mod.cvtColor(img, cv2_mod.COLOR_BGR2RGB)
                pil_img = Image.fromarray(rgb)
                draw = ImageDraw.Draw(pil_img)
                font = None
                for fp in (
                    "C:/Windows/Fonts/segoeui.ttf",
                    "C:/Windows/Fonts/arial.ttf",
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                ):
                    if Path(fp).exists():
                        font = ImageFont.truetype(fp, font_px)
                        break
                if font is None:
                    font = ImageFont.load_default()
                bbox = draw.textbbox((0, 0), text, font=font)
                pad_x = max(8, font_px // 2)
                pad_y = max(5, font_px // 4)
                tw = bbox[2] - bbox[0] + pad_x * 2
                th = bbox[3] - bbox[1] + pad_y * 2
                top = max(0, y - th - 6)
                col_rgb = (color_bgr[2], color_bgr[1], color_bgr[0])
                draw.rounded_rectangle([x, top, x + tw, top + th], radius=8, fill=col_rgb)
                draw.text((x + pad_x, top + pad_y - 1), text, fill=(255, 255, 255), font=font)
                return cv2_mod.cvtColor(np_mod.array(pil_img), cv2_mod.COLOR_RGB2BGR)
            except Exception:
                pass
        safe_txt = text.encode("ascii", "ignore").decode("ascii") or "FaceID"
        cv2_mod.rectangle(img, (x, max(0, y - 30)), (x + 220, max(30, y)), color_bgr, -1)
        cv2_mod.putText(img, safe_txt, (x + 8, max(20, y - 8)), cv2_mod.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2, cv2_mod.LINE_AA)
        return img

    def _detect_and_recognize(self, frame: Any, force_log: bool = False) -> Tuple[Any, int, str, str, int, int]:
        # Ограничиваем число одновременных тяжёлых ML-инференсов, не ограничивая
        # число подключённых камер. У каждой камеры остаётся только свежий кадр.
        with self.recognition_semaphore:
            return self._detect_and_recognize_locked(frame, force_log)

    def _detect_and_recognize_locked(self, frame: Any, force_log: bool = False) -> Tuple[Any, int, str, str, int, int]:
        cv2_mod = _rec_det.cv2
        t0 = time.perf_counter()
        drawn = frame.copy()
        faces = self.detector.detect(frame, sensitive=force_log)

        matched_name = ""
        matched_action = ""
        matched_conf = 0
        best_box: Optional[Tuple[int, int, int, int]] = faces[0] if faces else None

        process_boxes = list(faces)
        if not process_boxes and force_log:
            fh, fw = frame.shape[:2]
            side = int(min(fw, fh) * 0.55)
            process_boxes = [((fw - side) // 2, (fh - side) // 2, side, side)]

        for (x, y, w, h) in process_boxes:
            crop = frame[y : y + h, x : x + w]
            portrait = make_portrait_crop(frame, (x, y, w, h))
            live = _rec_det.liveness_check(frame, (int(x), int(y), int(w), int(h)), face_id=self.camera_id, require_blink=False)
            if live.get("spoof_by_size") or not live.get("alive", True):
                color = (40, 40, 255)
                label = "Спуфинг"
                matched_action = "Спуфинг"
                matched_name = "Спуфинг"
                if force_log or self.presence.should_record(f"__spoof__:{self.camera_id}", is_unknown=True, force=False):
                    lat = max(1, int((time.perf_counter() - t0) * 1000))
                    entry = self.store.add_journal_entry(
                        name="Спуфинг",
                        group="Безопасность",
                        status="Спуфинг",
                        confidence_pct=0,
                        latency_ms=lat,
                        camera_id=str(self.camera_id),
                        camera_label=self.camera_label,
                        snapshot_bgr=portrait,
                    )
                    emit({"event": "journal_added", "entry": entry, "today_visits": self.store.today_visits_count(), "inside_count": self.store.inside_count()})
                box_thick = max(2, int(round(drawn.shape[1] / 420.0)))
                cv2_mod.rectangle(drawn, (int(x), int(y)), (int(x + w), int(y + h)), color, box_thick)
                drawn = self._draw_label(drawn, label, int(x), int(y), color)
                continue
            desc = compute_face_descriptor(crop)
            desc_flip = compute_face_descriptor(cv2_mod.flip(crop, 1)) if _rec_det.CV2_OK else None

            person, conf = (None, 0)
            if desc is not None:
                person, conf = self.store.match_descriptor(desc, desc_flip, self.threshold_pct)

            if person is not None:
                matched_name = str(person["name"])
                matched_conf = conf
                action_to_show = str(person.get("last_action", ""))
                is_now_inside = bool(person.get("is_inside", False))

                if self.presence.should_record(f"person:{person['id']}", is_unknown=False, force=force_log):
                    lat = max(1, int((time.perf_counter() - t0) * 1000))
                    t_now = now_time()
                    action_status = self.store.record_person_pass(int(person["id"]), t_now)
                    action_to_show = action_status
                    is_now_inside = action_status == "Зашёл"
                    entry = self.store.add_journal_entry(
                        name=matched_name,
                        group=str(person.get("group", "Общая")),
                        status=action_status,
                        confidence_pct=conf,
                        latency_ms=lat,
                        camera_id=str(self.camera_id),
                        camera_label=self.camera_label,
                        photo_path=str(person.get("photo_path", "")),
                        snapshot_bgr=portrait,
                        event_time=t_now,
                    )
                    emit(
                        {
                            "event": "journal_added",
                            "entry": entry,
                            "today_visits": self.store.today_visits_count(),
                            "inside_count": self.store.inside_count(),
                        }
                    )
                    emit({"event": "people_list", "items": self.store.public_people()})

                matched_action = action_to_show or ("Зашёл" if is_now_inside else "Ушёл")
                if is_now_inside:
                    color = (94, 197, 34)
                    label = f"{person['name']} · Внутри ({conf}%)"
                elif action_to_show == "Ушёл":
                    color = (11, 158, 245)
                    label = f"{person['name']} · Ушёл ({conf}%)"
                else:
                    color = (94, 197, 34)
                    label = f"{person['name']} ({conf}%)"
            else:
                color = (68, 68, 239)
                label = f"Неизвестный ({conf}%)" if conf > 0 else "Неизвестный"
                matched_conf = max(matched_conf, conf)
                if force_log or (len(faces) > 0 and self.presence.should_record(f"__unknown__:{self.camera_id}", is_unknown=True, force=False)):
                    lat = max(1, int((time.perf_counter() - t0) * 1000))
                    entry = self.store.add_journal_entry(
                        name="Неизвестный посетитель",
                        group="Гость",
                        status="Неизвестный",
                        confidence_pct=conf,
                        latency_ms=lat,
                        camera_id=str(self.camera_id),
                        camera_label=self.camera_label,
                        snapshot_bgr=portrait,
                    )
                    emit(
                        {
                            "event": "journal_added",
                            "entry": entry,
                            "today_visits": self.store.today_visits_count(),
                            "inside_count": self.store.inside_count(),
                        }
                    )

            box_thick = max(2, int(round(drawn.shape[1] / 420.0)))
            cv2_mod.rectangle(drawn, (int(x), int(y)), (int(x + w), int(y + h)), color, box_thick)
            drawn = self._draw_label(drawn, label, int(x), int(y), color)

        with self.frame_lock:
            self.last_raw_frame = frame.copy()
            self.last_face_box = best_box

        latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
        return drawn, len(faces), matched_name, matched_action, matched_conf, latency_ms

    def _loop(self) -> None:
        cv2_mod = _rec_det.cv2
        is_local_index = isinstance(self.camera_source, int) or str(self.camera_source).strip().isdigit()
        backend = cv2_mod.CAP_DSHOW if os.name == "nt" and is_local_index else cv2_mod.CAP_ANY
        cap = None
        attempt = 0
        # Keep retrying while this camera worker is enabled. A camera that is
        # powered on later must recover without requiring an operator restart.
        while self.running:
            cap = cv2_mod.VideoCapture(self.camera_source, backend)
            if cap.isOpened():
                break
            try:
                cap.release()
            except Exception:
                pass
            attempt += 1
            emit({"event": "camera_reconnecting", "camera_id": self.camera_id, "attempt": attempt})
            time.sleep(min(2.0, 0.4 * attempt))
        if not self.running or cap is None or not cap.isOpened():
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            return

        with self.capture_lock:
            if not self.running:
                cap.release()
                return
            self.capture = cap
            self.connected = True
        cap.set(cv2_mod.CAP_PROP_FRAME_WIDTH, self.target_resolution[0])
        cap.set(cv2_mod.CAP_PROP_FRAME_HEIGHT, self.target_resolution[1])
        if hasattr(cv2_mod, "CAP_PROP_BUFFERSIZE"):
            try:
                cap.set(cv2_mod.CAP_PROP_BUFFERSIZE, 1)
            except Exception:
                pass
        actual_w = int(cap.get(cv2_mod.CAP_PROP_FRAME_WIDTH) or 640)
        actual_h = int(cap.get(cv2_mod.CAP_PROP_FRAME_HEIGHT) or 480)
        emit({"event": "camera_started", "camera_id": self.camera_id, "camera_index": self.camera_index, "camera_label": self.camera_label})
        emit_log(f"[Камера] {self.camera_label} запущена ({actual_w}x{actual_h}, порог {self.threshold_pct}%).")

        last_emit = 0.0
        read_failures = 0
        frame_interval = 1.0 / float(self.target_fps)  # No unbounded queue; each camera keeps only the newest capture frame.
        while self.running:
            loop_started = time.perf_counter()
            try:
                with self.capture_lock:
                    if not self.running:
                        break
                    ok, frame = cap.read()
                if not ok or frame is None:
                    read_failures += 1
                    if read_failures >= 10 and self.running:
                        emit({"event": "camera_reconnecting", "camera_id": self.camera_id, "attempt": read_failures // 10})
                        with self.capture_lock:
                            if not self.running:
                                break
                            try:
                                cap.release()
                            except Exception:
                                pass
                            self.capture = None
                            self.connected = False
                        time.sleep(0.5)
                        if not self.running:
                            break
                        cap = cv2_mod.VideoCapture(self.camera_source, backend)
                        if not cap.isOpened():
                            cap.release()
                            time.sleep(1.0)
                            continue
                        cap.set(cv2_mod.CAP_PROP_FRAME_WIDTH, self.target_resolution[0])
                        cap.set(cv2_mod.CAP_PROP_FRAME_HEIGHT, self.target_resolution[1])
                        if hasattr(cv2_mod, "CAP_PROP_BUFFERSIZE"):
                            try:
                                cap.set(cv2_mod.CAP_PROP_BUFFERSIZE, 1)
                            except Exception:
                                pass
                        with self.capture_lock:
                            if not self.running:
                                cap.release()
                                break
                            self.capture = cap
                            self.connected = True
                        read_failures = 0
                        emit({"event": "camera_reconnected", "camera_id": self.camera_id, "camera_label": self.camera_label})
                    else:
                        time.sleep(0.05)
                    continue
                read_failures = 0
                now_ts = time.time()
                if now_ts - last_emit < frame_interval:
                    time.sleep(max(0.0, frame_interval - (now_ts - last_emit)))
                    continue
                last_emit = now_ts

                drawn, faces_n, matched_name, matched_action, conf, latency_ms = self._detect_and_recognize(frame, force_log=False)
                if self.publish_desktop_frames:
                    self._publish_web_frame(drawn, faces_n, matched_name, matched_action, conf, latency_ms)
                self.ping_pong ^= 1
                bmp_path = FRAME_DIR / f"frame_cam_{self.camera_id}_{self.ping_pong}.bmp"
                if write_bgr_to_bmp(drawn, bmp_path):
                    emit(
                        {
                            "event": "frame",
                            "path": str(bmp_path),
                            "camera_id": self.camera_id,
                            "faces": faces_n,
                            "matched_name": matched_name,
                            "matched_action": matched_action,
                            "confidence_pct": conf,
                            "latency_ms": latency_ms,
                            "camera_index": self.camera_index,
                            "camera_label": self.camera_label,
                        }
                    )
            except Exception as exc:
                emit_log(f"[Камера] Ошибка цикла: {exc}")
                time.sleep(0.1)
            leftover = frame_interval - (time.perf_counter() - loop_started)
            if leftover > 0:
                time.sleep(leftover)

        try:
            cap.release()
        except Exception:
            pass
        with self.capture_lock:
            if self.capture is cap:
                self.capture = None
        if self.publish_desktop_frames:
            self._clear_web_state()
        emit_log(f"[Камера] Поток {self.camera_label} остановлен.")

    def snap_recognize(self) -> Dict[str, Any]:
        with self.frame_lock:
            frame = None if self.last_raw_frame is None else self.last_raw_frame.copy()
        if frame is None:
            return {"ok": False, "message": "Сначала запустите камеру на вкладке Главная."}
        _, faces_n, matched_name, matched_action, conf, latency_ms = self._detect_and_recognize(frame, force_log=True)
        return {
            "ok": True,
            "faces": faces_n,
            "matched_name": matched_name,
            "matched_action": matched_action,
            "confidence_pct": conf,
            "latency_ms": latency_ms,
        }

    def capture_face_for_enrollment(self, camera_index: int) -> Tuple[str, List[List[float]], str]:
        frame = None
        box: Optional[Tuple[int, int, int, int]] = None
        with self.frame_lock:
            if self.last_raw_frame is not None:
                frame = self.last_raw_frame.copy()
                box = self.last_face_box

        if frame is None:
            if not _rec_det.CV2_OK:
                return "", [], "OpenCV (cv2) не установлен — карточка создана без фото."
            cv2_mod = _rec_det.cv2
            backend = cv2_mod.CAP_DSHOW if os.name == "nt" else cv2_mod.CAP_ANY
            cap = cv2_mod.VideoCapture(int(camera_index), backend)
            if not cap.isOpened():
                cap = cv2_mod.VideoCapture(int(camera_index))
            if not cap.isOpened():
                return "", [], f"Камера #{camera_index} недоступна — карточка создана без фото."
            for _ in range(6):
                cap.read()
            ok, shot = cap.read()
            cap.release()
            if not ok or shot is None:
                return "", [], "Не удалось получить кадр с камеры."
            frame = shot

        boxes = self.detector.detect(frame, sensitive=True)
        if boxes:
            box = boxes[0]

        if box is not None:
            x, y, w, h = box
            face_crop = frame[y : y + h, x : x + w]
            portrait = make_portrait_crop(frame, box)
        else:
            portrait = make_portrait_crop(frame, None)
            face_crop = portrait

        photo_path = PHOTOS_DIR / f"shot_{int(time.time() * 1000)}.jpg"
        saved = save_bgr_unicode(photo_path, portrait, quality=92)
        descs = compute_enrollment_descriptors(face_crop)
        if saved and descs:
            msg = "Фото лица снято с камеры и эталон ML обучен!" if box is not None else "Фото снято (держите лицо ровнее)."
            return str(photo_path), descs, msg
        return (str(photo_path) if saved else ""), descs, "Человек добавлен в базу."

    def extract_from_photo_file(self, photo_path: str) -> Tuple[str, List[List[float]]]:
        img = read_bgr_unicode(photo_path)
        if img is None:
            return photo_path, []
        boxes = self.detector.detect(img, sensitive=True)
        if boxes:
            x, y, w, h = boxes[0]
            face_crop = img[y : y + h, x : x + w]
            portrait = make_portrait_crop(img, boxes[0])
            dest = PHOTOS_DIR / f"import_{int(time.time() * 1000)}.jpg"
            if save_bgr_unicode(dest, portrait, quality=92):
                return str(dest), compute_enrollment_descriptors(face_crop)
            return photo_path, compute_enrollment_descriptors(face_crop)
        return photo_path, compute_enrollment_descriptors(img)


def install_python_deps_async(on_reloaded: Any = None) -> None:
    """Устанавливает полный закреплённый runtime из корневого requirements.txt."""

    def _run() -> None:
        global CV2_OK, NP_OK, PIL_OK, Image, ImageDraw, ImageFont
        emit({"event": "install_started"})
        requirements = REPO_ROOT / "requirements.txt"
        if not requirements.is_file():
            emit_log(f"[Установка] Не найден файл зависимостей: {requirements}")
            emit({"event": "install_done", "ok": False})
            return
        emit_log(f"[Установка] Установка полного runtime из {requirements.name} через {sys.executable}...")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PIP_PROGRESS_BAR"] = "off"
        command = [
            sys.executable, "-m", "pip", "install", "--prefer-binary",
            "--disable-pip-version-check", "--progress-bar", "off",
            "-r", str(requirements),
        ]
        try:
            proc = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                clean = line.strip()
                if clean:
                    emit_log("[pip] " + clean)
            rc = proc.wait()
            if rc != 0:
                emit_log(f"[Установка] pip завершился с кодом {rc}.")
                emit({"event": "install_done", "ok": False})
                return

            importlib.invalidate_caches()
            CV2_OK, NP_OK = _rec_det.refresh_cv_runtime()
            try:
                from PIL import Image as _Img, ImageDraw as _Draw, ImageFont as _Font  # type: ignore
                Image, ImageDraw, ImageFont = _Img, _Draw, _Font
                PIL_OK = True
            except Exception:
                PIL_OK = False

            # YDB SDK устанавливается только когда он выбран в конфигурации.
            if get_config().db_backend in {"ydb", "yandex_ydb"}:
                emit_log("[Установка] Установка Yandex Cloud YDB SDK...")
                ydb_proc = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--prefer-binary",
                     "--disable-pip-version-check", "--progress-bar", "off",
                     "ydb[yc]", "pyjwt", "cryptography"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    timeout=240, check=False, env=env,
                )
                for line in (ydb_proc.stdout or "").splitlines():
                    if line.strip():
                        emit_log("[pip] " + line.strip())
                if ydb_proc.returncode != 0:
                    emit_log("[Установка] YDB SDK не установлен; проверьте сеть и конфигурацию YDB.")
                    emit({"event": "install_done", "ok": False})
                    return

            if callable(on_reloaded):
                on_reloaded()
            emit_log("[Установка] Полный runtime Cerberus установлен и проверен.")
            emit({"event": "install_done", "ok": True})
        except Exception as exc:
            emit_log(f"[Установка] Исключение: {exc}")
            emit({"event": "install_done", "ok": False})

    threading.Thread(target=_run, name="cerberus-dependency-installer", daemon=True).start()


def ingest_web_inbox_once(
    store: DesktopStore,
    inbox_dir: Path = WEB_INBOX_DIR,
    allowed_data_root: Path = DATA_DIR,
) -> List[Dict[str, Any]]:
    """
    Принимает фото-снимки и события распознавания, созданные на веб-портале (Data Plane),
    проверяет что путь фото строго внутри desktop_data/ и добавляет их в журнал Cerberus.exe.
    """
    added: List[Dict[str, Any]] = []
    if not inbox_dir.exists():
        return added

    root_resolved = allowed_data_root.resolve()
    files = sorted(p for p in inbox_dir.glob("*.json") if p.is_file())
    for evt_path in files:
        try:
            raw = json.loads(evt_path.read_text(encoding="utf-8"))
        except Exception:
            try:
                evt_path.unlink(missing_ok=True)
            except Exception:
                pass
            continue

        if not isinstance(raw, dict):
            evt_path.unlink(missing_ok=True)
            continue

        photo_str = str(raw.get("photo_path", "")).strip()
        safe_photo = ""
        if photo_str:
            try:
                cand = Path(photo_str).resolve()
                cand.relative_to(root_resolved)
                if cand.is_file():
                    safe_photo = str(cand)
            except Exception:
                safe_photo = ""

        entry = store.add_journal_entry(
            name=str(raw.get("name") or "Снимок с веб-портала").strip()[:120],
            group=str(raw.get("group") or "Веб-портал").strip()[:80],
            status=str(raw.get("status") or "Снимок с сайта").strip()[:40],
            confidence_pct=max(0, min(100, int(raw.get("confidence_pct", 0) or 0))),
            latency_ms=max(0, int(raw.get("latency_ms", 0) or 0)),
            camera_id=str(raw.get("camera_id") or "0").strip()[:100],
            camera_label=str(raw.get("camera_label") or raw.get("camera_id") or "Веб-портал").strip()[:120],
            photo_path=safe_photo,
            event_time=str(raw.get("time") or "").strip() or None,
            event_date=str(raw.get("date") or "").strip() or None,
            sync_to_shared_db=False,
        )
        added.append(entry)
        try:
            evt_path.unlink(missing_ok=True)
        except Exception:
            pass
    return added


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")

    emit_log("Проверка обязательных ML-зависимостей DeepFace/TensorFlow...")
    try:
        ensure_required_ml_dependencies(log_callback=emit_log)
    except Exception as exc:
        emit_log(f"[Критическая ошибка] Не удалось подготовить ML-зависимости: {exc}")
        emit({"event": "fatal", "message": "DeepFace/TensorFlow не установлены"})
        return

    cfg = get_config()
    shared_db = Database(cfg.sqlite_path)
    cam_registry = CameraRegistry(shared_db)
    vault = SecretsVault(REPO_ROOT / ".env")
    web_ctrl = WebServerController(REPO_ROOT, on_log=emit_log)

    detector = FaceDetectorHelper()
    store = DesktopStore(detector, shared_db)
    cpu_count = os.cpu_count() or 2
    max_parallel_inference = max(1, min(3, cpu_count // 2))
    recognition_semaphore = threading.Semaphore(max_parallel_inference)
    # A person seen by multiple cameras must share one cooldown to avoid
    # toggling their inside/outside state on every camera sighting.
    shared_presence_tracker = PresenceTracker(person_cooldown_sec=12.0, unknown_cooldown_sec=20.0)
    camera = CameraEngine(store, detector, recognition_semaphore, shared_presence_tracker)
    camera_workers: Dict[int, CameraEngine] = {}

    def _emit_camera_list() -> None:
        items = []
        for row in cam_registry.list_cameras():
            item = dict(row)
            worker = camera_workers.get(int(item["id"]))
            item["running"] = bool(worker and worker.running and worker.connected)
            item["connecting"] = bool(worker and worker.running and not worker.connected)
            items.append(item)
        emit({"event": "cameras_list", "items": items})

    def _camera_source(value: Any) -> Any:
        source = str(value if value is not None else "0").strip() or "0"
        return int(source) if source.isdigit() else source

    def _camera_runtime_profile(camera_count: int) -> Tuple[Tuple[int, int], int]:
        # Адаптируем нагрузку по количеству потоков, не ограничивая их число.
        if camera_count <= 4:
            return (1280, 720), 10
        if camera_count <= 12:
            return (960, 540), 6
        return (640, 360), 4

    def _start_camera_row(
        row: Dict[str, Any],
        threshold: int,
        resolution: Optional[Tuple[int, int]] = None,
        target_fps: Optional[int] = None,
    ) -> bool:
        camera_id = int(row.get("id", 0))
        existing = camera_workers.get(camera_id)
        if existing and existing.running:
            return True
        if existing:
            existing.stop()
        source = _camera_source(row.get("source", "0"))
        source_index = source if isinstance(source, int) else -1
        profile_resolution, profile_fps = _camera_runtime_profile(max(1, len(camera_workers) + 1))
        profile_resolution = resolution or profile_resolution
        profile_fps = target_fps or profile_fps
        requested_resolution = str(row.get("resolution") or "1280x720").lower()
        resolution_rank = {"640x360": 0, "960x540": 1, "1280x720": 2}
        if requested_resolution not in resolution_rank:
            requested_resolution = "1280x720"
        profile_name = next((name for name in resolution_rank if resolution_rank[name] == min(resolution_rank[requested_resolution], resolution_rank.get(f"{profile_resolution[0]}x{profile_resolution[1]}", 0))), "640x360")
        selected_resolution = tuple(int(part) for part in profile_name.split("x"))
        selected_fps = min(max(1, int(row.get("fps", profile_fps) or profile_fps)), profile_fps)
        selected_threshold = max(45, min(96, int(row.get("threshold_pct", threshold) or threshold)))
        engine = CameraEngine(store, FaceDetectorHelper(), recognition_semaphore, shared_presence_tracker)
        # Каждый поток публикует отдельный web bridge файл по своему camera_id.
        engine.publish_desktop_frames = True
        label = f"{row.get('name', f'Камера #{camera_id}')} · {row.get('zone', '')}".strip(" ·")
        if not engine.start(
            camera_index=source_index,
            threshold_pct=selected_threshold,
            label=label,
            camera_id=camera_id,
            source=source,
            resolution=selected_resolution,
            target_fps=selected_fps,
        ):
            return False
        camera_workers[camera_id] = engine
        return True

    def _stop_camera_row(camera_id: int) -> None:
        engine = camera_workers.pop(int(camera_id), None)
        if engine is None:
            return
        was_primary = engine.publish_desktop_frames
        engine.stop()
        if was_primary:
            replacement = next((w for w in camera_workers.values() if w.running), None)
            if replacement is not None:
                replacement.publish_desktop_frames = True

    def _start_all_cameras(threshold: int, fallback_index: int = 0) -> None:
        rows = [row for row in cam_registry.list_cameras() if bool(row.get("active", True))]
        if not rows:
            rows = [{
                "id": 0, "name": f"Камера #{fallback_index}", "zone": "Локальная",
                "source": str(fallback_index), "active": True,
            }]
        resolution, target_fps = _camera_runtime_profile(len(rows))
        for row in rows:
            _start_camera_row(row, threshold, resolution, target_fps)
        _emit_camera_list()

    def _stop_all_cameras() -> None:
        for camera_id in list(camera_workers):
            _stop_camera_row(camera_id)
        emit({"event": "camera_stopped"})
        _emit_camera_list()

    def _primary_camera() -> CameraEngine:
        for worker in camera_workers.values():
            if worker.running:
                return worker
        return camera

    def send_status() -> None:
        web_st = web_ctrl.status()
        db_cfg = detect_db_config(cfg.sqlite_path)
        health = collect_system_health(
            repo_root=REPO_ROOT,
            cv2_ok=_rec_det.CV2_OK,
            ml_ok=ML_OK,
            ml_module=ML_MODULE_NAME,
            db_backend=db_cfg.backend,
            web_running=bool(web_st["running"]),
            web_url=str(web_st["url"]),
        )
        users = shared_db.list_users()
        pending_count = sum(1 for u in users if u.get("account_status") == "pending")
        emit(
            {
                "event": "status",
                "python_exe": sys.executable,
                "python_version": sys.version.split()[0],
                "cv2_ok": _rec_det.CV2_OK,
                "ml_ok": ML_OK,
                "ml_module": ML_MODULE_NAME,
                "camera_running": any(worker.running for worker in camera_workers.values()),
                "people_count": len(store.public_people()),
                "inside_count": store.inside_count(),
                "today_visits": store.today_visits_count(),
                "journal_count": len(store.public_journal()),
                "pending_accounts": pending_count,
                "web_running": bool(web_st["running"]),
                "web_url": str(web_st["url"]),
                "web_mode": str(web_st.get("access_mode", "lan")),
                "web_local_url": str(web_st.get("local_url", "http://127.0.0.1:5000")),
                "web_network_url": str(web_st.get("network_url", str(web_st["url"]))),
                "web_port": int(web_st.get("port", 5000)),
                "web_firewall_open": bool(web_st.get("firewall_open", False)),
                "db_backend": db_cfg.backend,
                "cpu_pct": health["cpu_pct"],
                "ram_pct": health["ram_pct"],
                "ram_used_mb": health["ram_used_mb"],
                "ram_total_mb": health["ram_total_mb"],
                "disk_free_gb": health["disk_free_gb"],
            }
        )

    def send_control_plane_lists() -> None:
        emit({"event": "accounts_list", "items": shared_db.list_users()})
        _emit_camera_list()
        emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
        emit({"event": "vault_status", "data": vault.get_masked_status()})
        emit({"event": "backups_list", "items": list_local_backups(BACKUP_DIR)})

    emit_log(
        f"[Control Plane v5.0.0] Готов! Python {sys.version.split()[0]} | OpenCV: {'ДА' if _rec_det.CV2_OK else 'НЕТ'} | БД: {cfg.db_backend.upper()}"
    )
    ingest_web_inbox_once(store)

    # Автоудаление устаревших данных по настройкам из `cerberus_settings.json` (по умолчанию 7 дней)
    retention_file = ensure_retention_settings_file(resolve_settings_path(REPO_ROOT))
    ret_cfg = load_retention_settings(retention_file)
    if ret_cfg.auto_cleanup_enabled:
        emit_log(
            f"[Очистка БД] Автоудаление активно: старше {ret_cfg.retention_days} дн. (файл {retention_file.name}, интервал {ret_cfg.cleanup_interval_minutes} мин)."
        )
    else:
        emit_log(f"[Очистка БД] Автоудаление отключено в {retention_file.name}.")

    def _on_retention_cleanup(res: Dict[str, Any]) -> None:
        if res.get("total_deleted", 0) > 0:
            emit_log(
                f"[Очистка БД] Удалены старые данные до {res['cutoff_date']} (срок {res['retention_days']} дн.): "
                f"БД={res['deleted_attendance'] + res['deleted_notifications']}, "
                f"журнал={res['deleted_desktop_journal']}, фото={res['deleted_photos']}."
            )
            emit({"event": "journal_list", "items": store.public_journal()})
            send_status()

    retention_scheduler = RetentionScheduler(
        shared_db,
        retention_file,
        desktop_store=store,
        journal_photos_dir=JOURNAL_PHOTOS_DIR,
        backup_dir=BACKUP_DIR,
        on_cleanup=_on_retention_cleanup,
    )
    retention_scheduler.start()

    send_status()
    emit({"event": "people_list", "items": store.public_people()})
    emit({"event": "journal_list", "items": store.public_journal()})
    send_control_plane_lists()

    # Фоновый приём фото-снимков с веб-портала прямо в журнал Cerberus.exe в реальном времени
    stop_inbox_watcher = threading.Event()

    def _watch_web_inbox() -> None:
        while not stop_inbox_watcher.is_set():
            try:
                new_entries = ingest_web_inbox_once(store)
                if new_entries:
                    for entry in new_entries:
                        emit(
                            {
                                "event": "journal_added",
                                "entry": entry,
                                "today_visits": store.today_visits_count(),
                                "inside_count": store.inside_count(),
                            }
                        )
                        emit_log(f"[Веб-портал] Получен снимок в журнал: {entry['name']} ({entry['camera_id']}).")
                    emit({"event": "journal_list", "items": store.public_journal()})
                    send_status()
                    last_e = new_entries[-1]
                    emit({"event": "toast", "kind": "info", "message": f"Получено фото с сайта: {last_e['name']}"})
            except Exception:
                pass
            stop_inbox_watcher.wait(0.6)

    threading.Thread(target=_watch_web_inbox, daemon=True).start()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue

        cmd = str(req.get("cmd", "")).strip()

        if cmd in ("ping", "status", "get_health"):
            send_status()

        elif cmd == "list_people":
            emit({"event": "people_list", "items": store.public_people()})

        elif cmd == "list_journal":
            emit({"event": "journal_list", "items": store.public_journal()})

        elif cmd == "list_accounts":
            emit({"event": "accounts_list", "items": shared_db.list_users()})
        elif cmd == "list_roles":
            emit({"event": "roles_list", "items": shared_db.list_roles(), "permissions": shared_db.list_permissions()})

        elif cmd == "list_cameras":
            _emit_camera_list()

        elif cmd == "list_audit":
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})

        elif cmd == "get_vault":
            emit({"event": "vault_status", "data": vault.get_masked_status()})

        elif cmd == "set_threshold":
            threshold = max(45, min(96, int(req.get("threshold_pct", 68))))
            for row in cam_registry.list_cameras():
                shared_db.update_camera_settings(int(row["id"]), threshold_pct=threshold)
                worker = camera_workers.get(int(row["id"]))
                if worker:
                    worker.threshold_pct = threshold
            camera.threshold_pct = threshold
            _emit_camera_list()
            emit_log(f"[ML] Общий порог совпадения изменён на {threshold}%.")

        # --- 1. Веб-сервер Data Plane (вкл/выкл 1 кнопкой) ---
        elif cmd == "web_toggle":
            res = web_ctrl.toggle()
            shared_db.log_admin_action(
                "local-admin@control-plane",
                "Включил веб-сервер (Data Plane)" if res.get("running") else "Выключил веб-сервер (Data Plane)",
                "bi-globe",
                "success" if res.get("running") else "warning",
            )
            send_status()
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            emit({"event": "toast", "kind": "success" if res.get("ok") else "error", "message": str(res.get("message", ""))})

        elif cmd == "web_start":
            res = web_ctrl.start(req.get("host"), req.get("port"))
            send_status()
            emit({"event": "toast", "kind": "success" if res.get("ok") else "error", "message": str(res.get("message", ""))})

        elif cmd == "web_stop":
            res = web_ctrl.stop()
            send_status()
            emit({"event": "toast", "kind": "info", "message": str(res.get("message", ""))})

        elif cmd == "set_web_mode":
            raw_mode = str(req.get("mode", "lan")).strip().lower()
            mode = "public" if raw_mode in ("public", "all", "internet", "network") else "lan"
            new_host = "0.0.0.0"
            st_vault = vault.set_values({"WEB_ACCESS_MODE": mode, "FLASK_HOST": new_host})
            res = web_ctrl.set_access_mode(mode)
            label = (
                "Для всех (открыт для всех устройств и внешних подключений)"
                if mode == "public"
                else "Одна Wi-Fi сеть (доступ только устройствам в вашей Wi-Fi / LAN сети)"
            )
            shared_db.log_admin_action("local-admin@control-plane", f"Изменил доступ к сайту: {label}", "bi-globe2", "primary")
            emit({"event": "vault_status", "data": st_vault})
            send_status()
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            emit({"event": "toast", "kind": "success" if res.get("ok") else "warning", "message": str(res.get("message", label))})

        # --- Удаление записей журнала проходов и аудит-лога (по одной или по категории) ---
        elif cmd == "delete_journal_item":
            jid = int(req.get("id", 0))
            if store.delete_journal_entry(jid):
                emit_log(f"[Журнал] Удалена запись #{jid}.")
                emit({"event": "journal_list", "items": store.public_journal()})
                send_status()
                emit({"event": "toast", "kind": "info", "message": f"Запись #{jid} удалена из журнала"})

        elif cmd == "clear_journal":
            scope = str(req.get("scope", "all")).strip().lower()
            if scope in ("audit", "4"):
                cnt = shared_db.clear_admin_actions()
                emit_log(f"[Аудит] Очищено записей аудит-лога: {cnt}.")
                emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
                emit({"event": "toast", "kind": "info", "message": f"Аудит-лог очищен ({cnt} зап.)"})
            else:
                cnt = store.clear_journal_by_scope(scope)
                scope_names = {
                    "all": "Весь журнал проходов",
                    "entered": "Категория «Зашли»",
                    "exited": "Категория «Ушли»",
                    "unknown": "Категория «Неизвестные»",
                }
                title = scope_names.get(scope, "Журнал проходов")
                shared_db.log_admin_action("local-admin@control-plane", f"Очистил: {title} ({cnt} зап.)", "bi-trash3", "warning")
                emit_log(f"[Журнал] {title}: удалено {cnt} записей.")
                emit({"event": "journal_list", "items": store.public_journal()})
                emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
                send_status()
                emit({"event": "toast", "kind": "info", "message": f"{title}: удалено {cnt}"})

        elif cmd == "delete_audit_item":
            aid = int(req.get("id", 0))
            if shared_db.delete_admin_action(aid):
                emit_log(f"[Аудит] Удалена запись аудита #{aid}.")
                emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
                emit({"event": "toast", "kind": "info", "message": f"Запись аудита #{aid} удалена"})

        # --- 2. Подтверждение аккаунтов сайта и RBAC ---
        elif cmd == "approve_account":
            uid = int(req.get("id", 0))
            role = str(req.get("role", "")).strip().lower()
            try:
                updated = shared_db.approve_user(uid, role)
            except ValueError as exc:
                emit({"event": "toast", "kind": "error", "message": str(exc)})
                updated = None
            if updated:
                shared_db.log_admin_action(
                    "local-admin@control-plane",
                    f"Одобрил аккаунт {updated['email']} с ролью «{updated['role_label']}»",
                    "bi-person-check-fill",
                    "success",
                )
                emit_log(f"[RBAC] Аккаунт {updated['email']} подтверждён -> {updated['role_label']}.")
                emit({"event": "toast", "kind": "success", "message": f"{updated['email']}: роль «{updated['role_label']}»"})
            send_status()
            emit({"event": "accounts_list", "items": shared_db.list_users()})
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})

        elif cmd == "upsert_role":
            try:
                role = shared_db.upsert_role(
                    name=str(req.get("name", "")),
                    label=str(req.get("label", "")),
                    description=str(req.get("description", "")),
                    landing=str(req.get("landing", "index.html")),
                    pages=req.get("pages") or [],
                    permissions=req.get("permissions") or [],
                    self_scoped=bool(req.get("self_scoped", False)),
                )
                shared_db.log_admin_action("local-admin@control-plane", f"Создал/изменил роль «{role['label']}»", "bi-shield-lock", "success")
                emit({"event": "toast", "kind": "success", "message": f"Роль «{role['label']}» сохранена"})
            except Exception as exc:
                emit({"event": "toast", "kind": "error", "message": str(exc)})
            emit({"event": "roles_list", "items": shared_db.list_roles(), "permissions": shared_db.list_permissions()})
            emit({"event": "accounts_list", "items": shared_db.list_users()})

        elif cmd == "delete_role":
            name = str(req.get("name", "")).strip().lower()
            try:
                if not shared_db.delete_role(name):
                    raise ValueError("Роль не найдена")
                shared_db.log_admin_action("local-admin@control-plane", f"Удалил роль «{name}»", "bi-trash", "warning")
                emit({"event": "toast", "kind": "success", "message": f"Роль «{name}» удалена"})
            except Exception as exc:
                emit({"event": "toast", "kind": "error", "message": str(exc)})
            emit({"event": "roles_list", "items": shared_db.list_roles(), "permissions": shared_db.list_permissions()})

        elif cmd == "decline_account":
            uid = int(req.get("id", 0))
            try:
                updated = shared_db.decline_user(uid)
            except ValueError as exc:
                emit({"event": "toast", "kind": "error", "message": str(exc)})
                updated = None
            if updated:
                shared_db.log_admin_action("local-admin@control-plane", f"Отклонил заявку {updated['email']}", "bi-person-x", "warning")
                emit({"event": "toast", "kind": "info", "message": f"Заявка {updated['email']} отклонена; пользователь сможет подать её повторно."})
            emit({"event": "accounts_list", "items": shared_db.list_users()})
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})

        elif cmd == "block_account":
            uid = int(req.get("id", 0))
            updated = shared_db.block_user(uid)
            if updated:
                shared_db.log_admin_action("local-admin@control-plane", f"Заблокировал аккаунт {updated['email']}", "bi-slash-circle", "danger")
                emit({"event": "toast", "kind": "warning", "message": f"Аккаунт {updated['email']} заблокирован"})
            send_status()
            emit({"event": "accounts_list", "items": shared_db.list_users()})
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})

        elif cmd == "delete_account":
            uid = int(req.get("id", 0))
            if shared_db.delete_user(uid):
                shared_db.log_admin_action("local-admin@control-plane", f"Удалил аккаунт сайта ID={uid}", "bi-trash", "danger")
                emit({"event": "toast", "kind": "info", "message": f"Аккаунт #{uid} удалён"})
            send_status()
            emit({"event": "accounts_list", "items": shared_db.list_users()})
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})

        # --- 3. Камеры и зоны (Control Plane) ---
        elif cmd == "add_camera":
            cam = cam_registry.add_camera(
                name=str(req.get("name", "Камера проходной")),
                zone=str(req.get("zone", "Главный вход")),
                source=str(req.get("source", "0")),
            )
            shared_db.log_admin_action("local-admin@control-plane", f"Добавил камеру: {cam['name']} ({cam['zone']})", "bi-camera-video", "success")
            _emit_camera_list()
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            emit({"event": "toast", "kind": "success", "message": f"Камера добавлена: {cam['name']}"})

        elif cmd == "delete_camera":
            cid = int(req.get("id", 0))
            _stop_camera_row(cid)
            if cam_registry.delete_camera(cid):
                shared_db.log_admin_action("local-admin@control-plane", f"Удалил камеру ID={cid}", "bi-camera-video-off", "warning")
                _emit_camera_list()
                emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
                emit({"event": "toast", "kind": "info", "message": f"Камера #{cid} удалена"})

        # --- 4. Секреты (AES-256 / HMAC) и Облачная БД (Yandex YDB / PostgreSQL / SQLite) ---
        elif cmd == "rotate_aes_key":
            st = vault.rotate_aes_key()
            shared_db.log_admin_action("local-admin@control-plane", "Сгенерировал новый ключ AES-256 (152-ФЗ)", "bi-key-fill", "warning")
            emit({"event": "vault_status", "data": st})
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            emit({"event": "toast", "kind": "success", "message": "Новый ключ AES-256 сохранён в .env!"})

        elif cmd == "rotate_hmac_key":
            st = vault.rotate_hmac_key()
            shared_db.log_admin_action("local-admin@control-plane", "Сгенерировал новый ключ HMAC-SHA256", "bi-shield-lock", "warning")
            emit({"event": "vault_status", "data": st})
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            emit({"event": "toast", "kind": "success", "message": "Новый ключ HMAC сохранён в .env!"})

        elif cmd == "save_db_config":
            updates: Dict[str, str] = {}
            for k in (
                "DB_BACKEND",
                "DATABASE_URL",
                "YDB_ENDPOINT",
                "YDB_DATABASE",
                "YDB_ACCESS_TOKEN",
                "YDB_SA_KEY_FILE",
                "YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS",
            ):
                if k in req and req[k] is not None:
                    updates[k] = str(req[k]).strip()
            if "provider" in req:
                updates["DB_BACKEND"] = str(req["provider"]).strip().lower()

            target_backend = updates.get("DB_BACKEND") or os.environ.get("DB_BACKEND", "sqlite")
            backend_titles = {
                "sqlite": "Локальная SQLite",
                "postgresql": "PostgreSQL",
                "yandex_ydb": f"Yandex YDB ({DEFAULT_YDB_NAME})",
            }
            toast_msg = f"Активна база данных: {backend_titles.get(target_backend, target_backend.upper())}"
            toast_kind = "success"

            if target_backend == "yandex_ydb":
                ep, db_path = normalize_ydb_connection(
                    updates.get("YDB_ENDPOINT") or os.environ.get("YDB_ENDPOINT", DEFAULT_YDB_ENDPOINT),
                    updates.get("YDB_DATABASE") or os.environ.get("YDB_DATABASE", DEFAULT_YDB_DATABASE),
                )
                updates["YDB_ENDPOINT"] = ep
                updates["YDB_DATABASE"] = db_path

                # Если выбран JSON-файл сервисного аккаунта (`key.json`), проверяем его и сохраняем локальную копию
                raw_sa_path = (
                    updates.get("YDB_SA_KEY_FILE", "").strip()
                    or updates.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS", "").strip()
                )
                if raw_sa_path:
                    ok_key, sa_id, key_msg = validate_ydb_sa_key_file(Path(raw_sa_path))
                    if not ok_key:
                        emit_log(f"[YDB] Ошибка проверки JSON-ключа: {key_msg}")
                        emit({"event": "toast", "kind": "error", "message": key_msg})
                        continue
                    DATA_DIR.mkdir(parents=True, exist_ok=True)
                    dest_key = DATA_DIR / "ydb_sa_key.json"
                    try:
                        if Path(raw_sa_path).resolve() != dest_key.resolve():
                            shutil.copy2(raw_sa_path, dest_key)
                        final_key_path = str(dest_key)
                    except Exception:
                        final_key_path = str(Path(raw_sa_path).resolve())
                    updates["YDB_SA_KEY_FILE"] = final_key_path
                    # Официальная переменная окружения из документации Yandex Cloud YDB (`ydb.credentials_from_env_variables()`)
                    updates["YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS"] = final_key_path
                    # Очищаем временный 12-часовой IAM-токен, чтобы всегда работало вечное автообновление по key.json!
                    updates["YDB_ACCESS_TOKEN"] = ""
                    emit_log(f"[YDB] {key_msg}")
                    toast_msg = f"Yandex YDB ({DEFAULT_YDB_NAME}) подключена через key.json (SA {sa_id[:8]}… · без 12ч сброса)!"
                else:
                    existing_sa = (
                        os.environ.get("YDB_SA_KEY_FILE", "").strip()
                        or os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS", "").strip()
                    )
                    existing_tok = updates.get("YDB_ACCESS_TOKEN") or os.environ.get("YDB_ACCESS_TOKEN", "").strip()
                    if existing_sa:
                        updates["YDB_SA_KEY_FILE"] = existing_sa
                        updates["YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS"] = existing_sa
                        toast_msg = f"Активна база Yandex YDB ({DEFAULT_YDB_NAME})"
                    elif existing_tok:
                        toast_msg = f"Активна база Yandex YDB ({DEFAULT_YDB_NAME})"
                    else:
                        toast_msg = f"Выбрана Yandex YDB ({DEFAULT_YDB_NAME}). Нажмите «Ключ JSON...» и выберите key.json."
                        toast_kind = "warning"

            st = vault.set_values(updates)
            shared_db.log_admin_action("local-admin@control-plane", f"Обновил настройки БД: {target_backend}", "bi-database-gear", "primary")
            emit({"event": "vault_status", "data": st})
            send_status()
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            emit({"event": "toast", "kind": toast_kind, "message": toast_msg})

        elif cmd == "test_db":
            cur_db_cfg = detect_db_config(cfg.sqlite_path)
            if cur_db_cfg.backend == "yandex_ydb":
                emit_log("[БД] Проверка подключения к Yandex YDB Serverless (до 15 сек)...")
                emit({"event": "toast", "kind": "info", "message": "Проверяем подключение к Yandex YDB (до 15 сек)..."})
            elif cur_db_cfg.backend == "postgresql":
                emit_log("[БД] Проверка подключения к PostgreSQL...")
                emit({"event": "toast", "kind": "info", "message": "Проверяем подключение к PostgreSQL..."})
            else:
                emit_log("[БД] Проверка локальной базы данных SQLite...")
                emit({"event": "toast", "kind": "info", "message": "Проверяем локальную базу SQLite..."})

            def _run_test_db() -> None:
                try:
                    db_cfg = detect_db_config(cfg.sqlite_path)
                    res = test_cloud_connection(db_cfg)
                    emit_log(f"[БД] {res['message']}")
                    emit({"event": "toast", "kind": "success" if res["ok"] else "warning", "message": res["message"]})
                except Exception as exc:
                    emit_log(f"[БД] Ошибка проверки: {exc}")
                    emit({"event": "toast", "kind": "error", "message": f"Ошибка проверки БД: {exc}"})

            threading.Thread(target=_run_test_db, daemon=True).start()

        elif cmd == "sync_cloud_db":
            cur_db_cfg = detect_db_config(cfg.sqlite_path)
            if cur_db_cfg.backend == "sqlite":
                msg = "Активна локальная SQLite — данные уже хранятся локально на диске."
                emit_log(f"[БД] {msg}")
                emit({"event": "toast", "kind": "info", "message": msg})
                continue
            sync_target = "PostgreSQL" if cur_db_cfg.backend == "postgresql" else "Yandex Cloud YDB"
            emit_log(f"[БД] Запуск синхронизации данных с {sync_target}...")
            emit({"event": "toast", "kind": "info", "message": f"Синхронизация с {sync_target}..."})
            snap_copy = shared_db.export_full_snapshot()

            def _run_sync_db() -> None:
                try:
                    db_cfg = detect_db_config(cfg.sqlite_path)
                    res = sync_snapshot_to_cloud(db_cfg, snap_copy)
                    emit_log(f"[БД] {res['message']}")
                    emit({"event": "toast", "kind": "success" if res["ok"] else "warning", "message": res["message"]})
                except Exception as exc:
                    emit_log(f"[БД] Ошибка синхронизации: {exc}")
                    emit({"event": "toast", "kind": "error", "message": f"Ошибка синхронизации БД: {exc}"})

            threading.Thread(target=_run_sync_db, daemon=True).start()

        elif cmd == "backup_db":
            snap = shared_db.export_full_snapshot()
            snap["desktop_journal"] = store.public_journal(limit=500)
            res = create_local_backup(BACKUP_DIR, cfg.sqlite_path, snap)
            shared_db.log_admin_action("local-admin@control-plane", f"Создал бэкап БД ({res['size_kb']} КБ)", "bi-cloud-download", "success")
            emit_log(f"[Бэкап] Сохранено: {res['json_path']}")
            emit({"event": "backups_list", "items": list_local_backups(BACKUP_DIR)})
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            emit({"event": "toast", "kind": "success", "message": f"Бэкап готов ({res['size_kb']} КБ)!"})

        # --- 5. База людей и Live FaceID ---
        elif cmd == "add_person":
            name = str(req.get("name", "")).strip()
            group = str(req.get("group", "Отдел")).strip() or "Общая"
            photo_path = str(req.get("photo_path", "")).strip()
            from_camera = bool(req.get("from_camera", False))
            cam_idx = int(req.get("camera_index", 0))

            if not name:
                emit({"event": "toast", "kind": "error", "message": "Введите имя человека."})
                continue

            descs: List[List[float]] = []
            note = "Человек добавлен в базу."
            if from_camera:
                photo_path, descs, note = _primary_camera().capture_face_for_enrollment(cam_idx)
            elif photo_path:
                photo_path, descs = _primary_camera().extract_from_photo_file(photo_path)
                note = "Человек добавлен с фото (ML обучен)." if descs else "Человек добавлен с фото."

            store.add_person(name=name, group=group, photo_path=photo_path, descriptors=descs)
            emit_log(f"[База] Добавлен: {name} ({group}). {note}")
            emit({"event": "people_list", "items": store.public_people()})
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            send_status()
            emit({"event": "toast", "kind": "success", "message": note})

        elif cmd == "delete_person":
            pid = int(req.get("id", 0))
            if store.delete_person(pid):
                emit_log(f"[База] Удалена запись #{pid}.")
                emit({"event": "people_list", "items": store.public_people()})
                emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
                send_status()

        elif cmd == "toggle_person":
            pid = int(req.get("id", 0))
            new_state = store.toggle_person(pid)
            if new_state is not None:
                emit_log(f"[База] Запись #{pid}: {'Активен' if new_state else 'Отключён'}.")
                emit({"event": "people_list", "items": store.public_people()})

        elif cmd == "start_camera":
            cam_idx = int(req.get("camera_index", 0))
            thr = int(req.get("threshold_pct", 68))
            _start_all_cameras(thr, cam_idx)
            shared_db.log_admin_action("local-admin@control-plane", "Запустил все активные камеры", "bi-camera-video", "success")
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            send_status()

        elif cmd == "connect_camera":
            camera_id = int(req.get("id", 0))
            row = next((item for item in cam_registry.list_cameras() if int(item["id"]) == camera_id), None)
            if row is None:
                emit({"event": "toast", "kind": "error", "message": "Камера не найдена в реестре."})
            else:
                resolution, target_fps = _camera_runtime_profile(max(1, len(camera_workers) + 1))
                ok = _start_camera_row(row, int(req.get("threshold_pct", 68)), resolution, target_fps)
                if ok:
                    shared_db.log_admin_action("local-admin@control-plane", f"Подключил камеру «{row['name']}»", "bi-camera-video", "success")
                emit({"event": "toast", "kind": "success" if ok else "error", "message": f"Камера {row['name']}: {'подключена' if ok else 'ошибка запуска'}."})
            _emit_camera_list()
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            send_status()

        elif cmd == "disconnect_camera":
            camera_id = int(req.get("id", 0))
            row = next((item for item in cam_registry.list_cameras() if int(item["id"]) == camera_id), None)
            was_running = camera_id in camera_workers
            _stop_camera_row(camera_id)
            if was_running and row:
                shared_db.log_admin_action("local-admin@control-plane", f"Отключил камеру «{row['name']}»", "bi-camera-video-off", "warning")
            _emit_camera_list()
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            send_status()

        elif cmd == "update_camera_settings":
            camera_id = int(req.get("id", 0))
            try:
                updated = shared_db.update_camera_settings(
                    camera_id,
                    threshold_pct=int(req.get("threshold_pct", 68)),
                    fps=int(req.get("fps", 10)),
                    resolution=str(req.get("resolution", "1280x720")),
                )
                if updated is None:
                    raise ValueError("Камера не найдена.")
                if camera_id in camera_workers:
                    _stop_camera_row(camera_id)
                    resolution, target_fps = _camera_runtime_profile(max(1, len(camera_workers) + 1))
                    _start_camera_row(updated, updated["threshold_pct"], resolution, target_fps)
                shared_db.log_admin_action("local-admin@control-plane", f"Изменил настройки камеры «{updated['name']}»", "bi-sliders", "primary")
                _emit_camera_list()
                emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
                emit({"event": "toast", "kind": "success", "message": f"Настройки камеры «{updated['name']}» сохранены."})
            except (ValueError, TypeError) as exc:
                emit({"event": "toast", "kind": "error", "message": str(exc)})
            send_status()

        elif cmd == "scan_cameras":
            from modules.cameras.manager import probe_local_cameras

            thr = int(req.get("threshold_pct", camera.threshold_pct or 68))
            max_index = max(0, min(64, int(req.get("max_index", 16))))
            found = probe_local_cameras(max_index)
            existing_sources = {str(item.get("source", "")).strip() for item in cam_registry.list_cameras()}
            for index in found:
                if str(index) not in existing_sources:
                    cam_registry.add_camera(f"Камера #{index}", "Автообнаружение", str(index))
            if not found:
                emit({"event": "toast", "kind": "warning", "message": f"Локальные камеры не найдены (0..{max_index})."})
            else:
                _start_all_cameras(thr, found[0])
                emit({"event": "cameras_scan", "indices": found})
                emit({"event": "toast", "kind": "success", "message": f"Обнаружено камер: {len(found)}. Все зарегистрированные источники запускаются независимо."})
            _emit_camera_list()
            send_status()

        elif cmd == "stop_camera":
            _stop_all_cameras()
            shared_db.log_admin_action("local-admin@control-plane", "Остановил все камеры", "bi-camera-video-off", "warning")
            emit({"event": "audit_list", "items": shared_db.list_admin_actions(limit=100)})
            send_status()

        elif cmd == "snap_recognize":
            res = _primary_camera().snap_recognize()
            if res.get("ok"):
                emit({"event": "journal_list", "items": store.public_journal()})
                emit({"event": "people_list", "items": store.public_people()})
                send_status()
                if res.get("matched_name"):
                    act = str(res.get("matched_action") or "Зашёл")
                    emit(
                        {
                            "event": "toast",
                            "kind": "success" if act == "Зашёл" else "warning",
                            "message": f"{act}: {res['matched_name']} ({res.get('confidence_pct', 0)}%)",
                        }
                    )
                else:
                    emit(
                        {
                            "event": "toast",
                            "kind": "warning",
                            "message": f"Неизвестный ({res.get('confidence_pct', 0)}%) — фото сохранено в Журнал",
                        }
                    )
            else:
                emit({"event": "toast", "kind": "warning", "message": str(res.get("message", "Ошибка кадра"))})

        elif cmd == "export_csv":
            out = str(req.get("out_path", "")).strip()
            target = Path(out) if out else (DATA_DIR / f"journal_{now_date()}.csv")
            count = store.export_csv(target)
            emit_log(f"[Экспорт] Сохранено {count} записей -> {target}")
            emit({"event": "toast", "kind": "success", "message": f"Экспорт готов ({count} зап.): {target.name}"})

        elif cmd == "install_deps":
            def _after_install() -> None:
                detector.reload()
                store.upgrade_legacy_descriptors()
                send_status()

            install_python_deps_async(on_reloaded=_after_install)

        elif cmd == "quit":
            _stop_all_cameras()
            web_ctrl.shutdown_on_app_exit()
            break

    _stop_all_cameras()
    web_ctrl.shutdown_on_app_exit()


if __name__ == "__main__":
    main()
