"""
Автоудаление устаревших данных по расписанию из внешнего файла настроек (`modules/database/retention.py`).
========================================================================================================

Читает пользовательский файл `faceaccess_settings.json` в корне проекта (по умолчанию `retention_days = 7`).
Если администратор меняет срок хранения в файле (например, с 7 на 31 день), изменения автоматически
подхватываются на следующем цикле очистки без перезапуска приложения.

Безопасность:
- Никогда не удаляет учётные записи (`users`), зарегистрированных сотрудников/биометрию (`people`) и камеры (`cameras`).
- Удаляет только старые операционные данные: посещаемость (`attendance`), уведомления (`notifications`),
  истекшие сессии, опционально отчёты/аудит и старые записи/фото журнала `FaceAccess.exe`.
- Все пути к удаляемым фото и бэкапам нормализуются через `.resolve()` и строго ограничиваются своими каталогами.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger("modules.database.retention")

SETTINGS_FILENAME = "faceaccess_settings.json"

DEFAULT_RETENTION_DICT: Dict[str, Any] = {
    "_comment": (
        "Настройки автоудаления старых данных FaceAccess. "
        "Отредактируйте retention_days (например, 7, 14 или 31) и сохраните файл — "
        "новые правила применяются автоматически без перезапуска."
    ),
    "auto_cleanup_enabled": True,
    "retention_days": 7,
    "cleanup_interval_minutes": 60,
    "delete_attendance_older_than_days": True,
    "delete_notifications_older_than_days": True,
    "delete_reports_older_than_days": False,
    "delete_admin_audit_older_than_days": False,
    "delete_desktop_journal_and_photos": True,
    "delete_old_backups_days": 0,
}


@dataclass(frozen=True)
class RetentionSettings:
    auto_cleanup_enabled: bool = True
    retention_days: int = 7
    cleanup_interval_minutes: int = 60
    delete_attendance_older_than_days: bool = True
    delete_notifications_older_than_days: bool = True
    delete_reports_older_than_days: bool = False
    delete_admin_audit_older_than_days: bool = False
    delete_desktop_journal_and_photos: bool = True
    delete_old_backups_days: int = 0
    settings_file: str = ""

    def to_public_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _to_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "yes", "on", "да"}:
            return True
        if low in {"0", "false", "no", "off", "нет"}:
            return False
    return default


def _to_int(value: Any, default: int, *, min_val: int, max_val: int) -> int:
    try:
        parsed = int(value)
    except Exception:
        return default
    return max(min_val, min(max_val, parsed))


def resolve_settings_path(repo_root: Path) -> Path:
    env_override = os.environ.get("FACEACCESS_SETTINGS_FILE", "").strip()
    if env_override:
        return Path(env_override).resolve()
    return (Path(repo_root).resolve() / SETTINGS_FILENAME).resolve()


def ensure_retention_settings_file(settings_path: Path) -> Path:
    """Создаёт `faceaccess_settings.json` со сроком хранения 7 дней, если файл ещё отсутствует."""
    target = Path(settings_path)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(DEFAULT_RETENTION_DICT, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    return target


def load_retention_settings(settings_path: Path) -> RetentionSettings:
    """Читает и валидирует настройки автоудаления из `faceaccess_settings.json`."""
    target = ensure_retention_settings_file(settings_path)
    raw: Dict[str, Any] = {}
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = loaded
    except Exception as exc:
        logger.warning("Не удалось прочитать %s (%s) — используются значения по умолчанию (7 дн.).", target, exc)

    retention_days = _to_int(raw.get("retention_days"), 7, min_val=0, max_val=3650)
    enabled = _to_bool(raw.get("auto_cleanup_enabled"), True) and retention_days > 0
    return RetentionSettings(
        auto_cleanup_enabled=enabled,
        retention_days=retention_days if retention_days > 0 else 7,
        cleanup_interval_minutes=_to_int(raw.get("cleanup_interval_minutes"), 60, min_val=1, max_val=10080),
        delete_attendance_older_than_days=_to_bool(raw.get("delete_attendance_older_than_days"), True),
        delete_notifications_older_than_days=_to_bool(raw.get("delete_notifications_older_than_days"), True),
        delete_reports_older_than_days=_to_bool(raw.get("delete_reports_older_than_days"), False),
        delete_admin_audit_older_than_days=_to_bool(raw.get("delete_admin_audit_older_than_days"), False),
        delete_desktop_journal_and_photos=_to_bool(raw.get("delete_desktop_journal_and_photos"), True),
        delete_old_backups_days=_to_int(raw.get("delete_old_backups_days"), 0, min_val=0, max_val=3650),
        settings_file=str(target),
    )


def compute_cutoff_bounds(retention_days: int, now: Optional[datetime] = None) -> Tuple[str, str]:
    """
    Возвращает `(cutoff_date, cutoff_iso_utc)`:
    - `cutoff_date` (`YYYY-MM-DD`) — записи со строго меньшей датой считаются устаревшими.
    - `cutoff_iso_utc` (`YYYY-MM-DDTHH:MM:SSZ`) — для колонок `created_at` в UTC.
    """
    days = max(1, int(retention_days))
    ref_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff_dt = ref_utc - timedelta(days=days)
    return cutoff_dt.strftime("%Y-%m-%d"), cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def purge_old_backup_files(backup_dir: Path, max_age_days: int, now_ts: Optional[float] = None) -> int:
    """Безопасно удаляет локальные файлы бэкапов старше `max_age_days` строго внутри `backup_dir`."""
    if max_age_days <= 0 or not backup_dir.exists():
        return 0
    root_res = backup_dir.resolve()
    ref_ts = time.time() if now_ts is None else float(now_ts)
    cutoff_ts = ref_ts - float(max_age_days) * 86400.0
    removed = 0
    for item in backup_dir.iterdir():
        if not item.is_file():
            continue
        if item.suffix.lower() not in {".json", ".db", ".bak", ".zip"}:
            continue
        try:
            cand = item.resolve()
            cand.relative_to(root_res)
            if cand.stat().st_mtime < cutoff_ts:
                cand.unlink(missing_ok=True)
                removed += 1
        except Exception:
            continue
    return removed


def run_database_retention_cleanup(
    db: Any,
    settings_path: Path,
    *,
    desktop_store: Any = None,
    journal_photos_dir: Optional[Path] = None,
    backup_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Читает `faceaccess_settings.json` и удаляет все устаревшие записи из SQLite,
    журнала `FaceAccess.exe` (вместе со снимками) и (при включении) старых бэкапов.
    """
    cfg = load_retention_settings(settings_path)
    if not cfg.auto_cleanup_enabled:
        return {
            "enabled": False,
            "retention_days": cfg.retention_days,
            "cutoff_date": "",
            "deleted_attendance": 0,
            "deleted_notifications": 0,
            "deleted_reports": 0,
            "deleted_audit": 0,
            "deleted_sessions": 0,
            "deleted_desktop_journal": 0,
            "deleted_photos": 0,
            "deleted_backups": 0,
            "total_deleted": 0,
            "settings_file": cfg.settings_file,
        }

    cutoff_date, cutoff_iso = compute_cutoff_bounds(cfg.retention_days, now=now)
    now_iso = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    db_counts = {
        "attendance": 0,
        "notifications": 0,
        "reports": 0,
        "audit": 0,
        "sessions": 0,
    }
    if db is not None and hasattr(db, "purge_old_data"):
        db_counts = db.purge_old_data(
            cutoff_date=cutoff_date,
            cutoff_iso=cutoff_iso,
            now_iso=now_iso,
            delete_attendance=cfg.delete_attendance_older_than_days,
            delete_notifications=cfg.delete_notifications_older_than_days,
            delete_reports=cfg.delete_reports_older_than_days,
            delete_audit=cfg.delete_admin_audit_older_than_days,
        )

    del_journal = 0
    del_photos = 0
    if cfg.delete_desktop_journal_and_photos and desktop_store is not None and hasattr(desktop_store, "purge_old_journal"):
        del_journal, del_photos = desktop_store.purge_old_journal(
            cutoff_date=cutoff_date,
            allowed_photos_dir=journal_photos_dir,
        )

    del_backups = 0
    if cfg.delete_old_backups_days > 0 and backup_dir is not None:
        ref_ts = (now or datetime.now(timezone.utc)).timestamp()
        del_backups = purge_old_backup_files(backup_dir, cfg.delete_old_backups_days, now_ts=ref_ts)

    total = (
        int(db_counts.get("attendance", 0))
        + int(db_counts.get("notifications", 0))
        + int(db_counts.get("reports", 0))
        + int(db_counts.get("audit", 0))
        + int(db_counts.get("sessions", 0))
        + int(del_journal)
        + int(del_photos)
        + int(del_backups)
    )
    return {
        "enabled": True,
        "retention_days": cfg.retention_days,
        "cutoff_date": cutoff_date,
        "deleted_attendance": int(db_counts.get("attendance", 0)),
        "deleted_notifications": int(db_counts.get("notifications", 0)),
        "deleted_reports": int(db_counts.get("reports", 0)),
        "deleted_audit": int(db_counts.get("audit", 0)),
        "deleted_sessions": int(db_counts.get("sessions", 0)),
        "deleted_desktop_journal": int(del_journal),
        "deleted_photos": int(del_photos),
        "deleted_backups": int(del_backups),
        "total_deleted": total,
        "settings_file": cfg.settings_file,
    }


class RetentionScheduler:
    """
    Фоновый планировщик автоочистки БД.
    При каждом цикле заново читает `faceaccess_settings.json`, чтобы изменение срока хранения
    (например, с 7 на 31 день) вступало в силу без перезапуска приложения.
    """

    def __init__(
        self,
        db: Any,
        settings_path: Path,
        *,
        desktop_store: Any = None,
        journal_photos_dir: Optional[Path] = None,
        backup_dir: Optional[Path] = None,
        on_cleanup: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.db = db
        self.settings_path = Path(settings_path)
        self.desktop_store = desktop_store
        self.journal_photos_dir = journal_photos_dir
        self.backup_dir = backup_dir
        self.on_cleanup = on_cleanup
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def run_once(self) -> Dict[str, Any]:
        result = run_database_retention_cleanup(
            self.db,
            self.settings_path,
            desktop_store=self.desktop_store,
            journal_photos_dir=self.journal_photos_dir,
            backup_dir=self.backup_dir,
        )
        if callable(self.on_cleanup):
            try:
                self.on_cleanup(result)
            except Exception:
                pass
        return result

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.run_once()
                except Exception as exc:
                    logger.warning("Ошибка фоновой автоочистки БД: %s", exc)
                cfg = load_retention_settings(self.settings_path)
                wait_sec = max(60, int(cfg.cleanup_interval_minutes) * 60)
                self._stop_event.wait(wait_sec)

        self._thread = threading.Thread(target=_loop, daemon=True, name="faceaccess-retention")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
