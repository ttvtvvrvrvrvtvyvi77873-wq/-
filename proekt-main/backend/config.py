"""
Настройки бэкенда FaceAccess v5.0 (`backend/config.py`).
========================================================
Читает параметры из `.env` в корне проекта (без внешних библиотек).
Поддерживает SQLite, Yandex Cloud YDB Serverless (РФ, 152-ФЗ, Always Free) и PostgreSQL.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import List


def load_dotenv_file(env_path: Path) -> None:
    """Читает `.env` построчно (КЛЮЧ=ЗНАЧЕНИЕ) и загружает в `os.environ`."""
    if not env_path.exists() or not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent

load_dotenv_file(PROJECT_ROOT / ".env")
load_dotenv_file(BACKEND_DIR / ".env")


@dataclass(frozen=True)
class BackendConfig:
    """Все настройки сервера Data Plane в одном неизменяемом объекте."""

    project_root: Path
    frontend_dir: Path
    data_dir: Path

    host: str
    port: int
    debug: bool
    max_upload_mb: int
    cors_allowed_origins: List[str]

    # База данных: sqlite | yandex_ydb | postgresql | mysql
    db_backend: str
    sqlite_path: Path
    database_url: str
    ydb_endpoint: str
    ydb_database: str
    ydb_access_token: str
    ydb_sa_key_file: str
    mysql_host: str
    mysql_port: int
    mysql_user: str
    mysql_password: str
    mysql_database: str

    faces_db_path: Path
    use_aes_encryption: bool

    work_start_hour: int
    work_start_minute: int

    max_bot_token: str
    telegram_bot_token: str
    telegram_chat_id: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    onnx_model_path: str


def get_config() -> BackendConfig:
    """Собирает настройки из переменных окружения с безопасными дефолтами."""
    default_frontend = PROJECT_ROOT / "frontend"
    frontend_dir = Path(os.environ.get("FRONTEND_DIR", str(default_frontend))).resolve()

    data_dir = Path(os.environ.get("BACKEND_DATA_DIR", str(BACKEND_DIR / "data"))).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    use_aes = bool(os.environ.get("FACECORE_AES_KEY", "").strip())
    default_faces_file = "faces_db.json.enc" if use_aes else "faces_db.json"

    raw_origins = os.environ.get(
        "CORS_ALLOWED_ORIGINS",
        "http://127.0.0.1:5000,http://localhost:5000,http://127.0.0.1:5500,http://localhost:5500",
    )
    origins = [o.strip() for o in raw_origins.split(",") if o.strip()]

    start_hhmm = os.environ.get("WORK_START_TIME", "08:30").strip()
    try:
        hh_str, mm_str = start_hhmm.split(":")
        work_h, work_m = int(hh_str), int(mm_str)
    except ValueError:
        work_h, work_m = 8, 30

    return BackendConfig(
        project_root=PROJECT_ROOT,
        frontend_dir=frontend_dir,
        data_dir=data_dir,
        host=os.environ.get("FLASK_HOST", "127.0.0.1"),
        port=int(os.environ.get("FLASK_PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true",
        max_upload_mb=int(os.environ.get("MAX_UPLOAD_MB", "10")),
        cors_allowed_origins=origins,
        db_backend=os.environ.get("DB_BACKEND", "sqlite").strip().lower(),
        sqlite_path=Path(os.environ.get("SQLITE_PATH", str(data_dir / "faceaccess.db"))),
        database_url=os.environ.get("DATABASE_URL", "").strip(),
        ydb_endpoint=os.environ.get("YDB_ENDPOINT", "").strip() or "grpcs://ydb.serverless.yandexcloud.net:2135",
        ydb_database=os.environ.get("YDB_DATABASE", "").strip() or "/ru-central1/b1gsi8ph6dfbv04cq0a0/etnfi15v3alc5ai2m3ub",
        ydb_access_token=os.environ.get("YDB_ACCESS_TOKEN", "").strip(),
        ydb_sa_key_file=(
            os.environ.get("YDB_SA_KEY_FILE", "").strip()
            or os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS", "").strip()
        ),
        mysql_host=os.environ.get("MYSQL_HOST", "127.0.0.1"),
        mysql_port=int(os.environ.get("MYSQL_PORT", "3306")),
        mysql_user=os.environ.get("MYSQL_USER", ""),
        mysql_password=os.environ.get("MYSQL_PASSWORD", ""),
        mysql_database=os.environ.get("MYSQL_DATABASE", "faceaccess"),
        faces_db_path=Path(os.environ.get("FACES_DB_PATH", str(data_dir / default_faces_file))),
        use_aes_encryption=use_aes,
        work_start_hour=work_h,
        work_start_minute=work_m,
        max_bot_token=os.environ.get("MAX_BOT_TOKEN", ""),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
        smtp_host=os.environ.get("SMTP_HOST", ""),
        smtp_port=int(os.environ.get("SMTP_PORT", "587")),
        smtp_user=os.environ.get("SMTP_USER", ""),
        smtp_password=os.environ.get("SMTP_PASSWORD", ""),
        onnx_model_path=os.environ.get("ONNX_MODEL_PATH", ""),
    )
