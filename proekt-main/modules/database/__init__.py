"""
Модуль базы данных и облачных провайдеров (`modules/database/`).
Поддерживает:
- Yandex Cloud YDB Serverless (Always Free 1M RU/мес + 1 ГБ, РФ, 152-ФЗ, работает без VPN)
- PostgreSQL по `DATABASE_URL` (Timeweb Cloud / Selectel / Yandex Managed PG / Neon / Supabase)
- Локальный SQLite (из коробки, нулевая настройка)
"""

from .backup import create_local_backup, list_local_backups
from .providers import (
    CLOUD_DB_PRESETS,
    DEFAULT_YDB_DATABASE,
    DEFAULT_YDB_ENDPOINT,
    DEFAULT_YDB_NAME,
    CloudDBConfig,
    detect_db_config,
    normalize_ydb_connection,
    sync_snapshot_to_cloud,
    test_cloud_connection,
    validate_ydb_sa_key_file,
)
from .retention import (
    DEFAULT_RETENTION_DICT,
    SETTINGS_FILENAME,
    RetentionScheduler,
    RetentionSettings,
    compute_cutoff_bounds,
    ensure_retention_settings_file,
    load_retention_settings,
    purge_old_backup_files,
    resolve_settings_path,
    run_database_retention_cleanup,
)
from .schedules import (
    CORE_GROUP_ORDER,
    DEFAULT_CATEGORY_SCHEDULES,
    WEEKDAYS,
    WEEKDAY_KEYS,
    WEEKDAY_LABELS,
    WEEKDAY_SHORT,
    build_default_core_schedules,
    build_unconfigured_group_schedule,
    evaluate_arrival_against_schedule,
    hhmm_to_minutes,
    infer_base_category,
    is_trackable_group_name,
    normalize_week_days,
    serialize_weekdays_meta,
    validate_hhmm,
    weekday_key_from_dt,
)

__all__ = [
    "CLOUD_DB_PRESETS",
    "DEFAULT_YDB_NAME",
    "DEFAULT_YDB_ENDPOINT",
    "DEFAULT_YDB_DATABASE",
    "CloudDBConfig",
    "normalize_ydb_connection",
    "validate_ydb_sa_key_file",
    "detect_db_config",
    "test_cloud_connection",
    "sync_snapshot_to_cloud",
    "create_local_backup",
    "list_local_backups",
    "SETTINGS_FILENAME",
    "DEFAULT_RETENTION_DICT",
    "RetentionSettings",
    "RetentionScheduler",
    "resolve_settings_path",
    "ensure_retention_settings_file",
    "load_retention_settings",
    "compute_cutoff_bounds",
    "purge_old_backup_files",
    "run_database_retention_cleanup",
    "WEEKDAYS",
    "WEEKDAY_KEYS",
    "WEEKDAY_LABELS",
    "WEEKDAY_SHORT",
    "CORE_GROUP_ORDER",
    "DEFAULT_CATEGORY_SCHEDULES",
    "validate_hhmm",
    "hhmm_to_minutes",
    "infer_base_category",
    "normalize_week_days",
    "build_default_core_schedules",
    "build_unconfigured_group_schedule",
    "is_trackable_group_name",
    "weekday_key_from_dt",
    "evaluate_arrival_against_schedule",
    "serialize_weekdays_meta",
]
