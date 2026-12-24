"""
Локальное хранилище секретов и ключей 152-ФЗ (`modules/secrets_vault/vault.py`).
================================================================================

Работает СТРОГО локально в C++ консоли администратора (Control Plane).
Никогда не отдаёт реальные значения секретов в веб-портал (Data Plane) —
только маскированный статус (`Настроен` / `Не задан`) и последние 4 символа.
"""

from __future__ import annotations

import base64
import os
import secrets
from pathlib import Path
from typing import Dict, List


MANAGED_KEYS = [
    "DB_BACKEND",
    "DATABASE_URL",
    "YDB_ENDPOINT",
    "YDB_DATABASE",
    "YDB_ACCESS_TOKEN",
    "YDB_SA_KEY_FILE",
    "YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS",
    "FACECORE_AES_KEY",
    "FACECORE_HMAC_KEY",
    "FACECORE_ADMIN_TOKEN",
    "FLASK_HOST",
    "FLASK_PORT",
    "WEB_ACCESS_MODE",
    "WORK_START_TIME",
]

SECRET_KEYS = {
    "DATABASE_URL",
    "YDB_ACCESS_TOKEN",
    "FACECORE_AES_KEY",
    "FACECORE_HMAC_KEY",
    "FACECORE_ADMIN_TOKEN",
    "MYSQL_PASSWORD",
    "SMTP_PASSWORD",
    "MAX_BOT_TOKEN",
    "TELEGRAM_BOT_TOKEN",
}


def mask_value(key: str, val: str) -> str:
    if not val:
        return ""
    if key not in SECRET_KEYS:
        return val
    if len(val) <= 6:
        return "******"
    return "••••••••" + val[-4:]


class SecretsVault:
    """Читает и безопасно обновляет `.env` в корне проекта (без перезаписи комментариев)."""

    def __init__(self, env_path: Path) -> None:
        self.env_path = Path(env_path)

    def read_map(self) -> Dict[str, str]:
        data: Dict[str, str] = {}
        if self.env_path.exists() and self.env_path.is_file():
            for raw in self.env_path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
        return data

    def set_values(self, updates: Dict[str, str]) -> Dict[str, str]:
        self.env_path.parent.mkdir(parents=True, exist_ok=True)
        existing_lines: List[str] = []
        if self.env_path.exists():
            existing_lines = self.env_path.read_text(encoding="utf-8").splitlines()

        clean_updates = {k.strip(): str(v).replace("\n", "").replace("\r", "").strip() for k, v in updates.items() if k.strip()}
        seen = set()
        new_lines: List[str] = []
        for raw in existing_lines:
            stripped = raw.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k = stripped.split("=", 1)[0].strip()
                if k in clean_updates:
                    new_lines.append(f"{k}={clean_updates[k]}")
                    seen.add(k)
                    continue
            new_lines.append(raw)

        for k, v in clean_updates.items():
            if k not in seen:
                new_lines.append(f"{k}={v}")

        tmp = self.env_path.with_suffix(".env.tmp")
        tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.env_path)

        # Обновляем текущий процесс, чтобы сразу подхватывалось без перезапуска
        for k, v in clean_updates.items():
            os.environ[k] = v
        return self.get_masked_status()

    def rotate_aes_key(self) -> Dict[str, str]:
        key_b64 = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        return self.set_values({"FACECORE_AES_KEY": key_b64})

    def rotate_hmac_key(self) -> Dict[str, str]:
        key_hex = secrets.token_hex(32)
        return self.set_values({"FACECORE_HMAC_KEY": key_hex})

    def rotate_admin_token(self) -> Dict[str, str]:
        tok = secrets.token_urlsafe(24)
        return self.set_values({"FACECORE_ADMIN_TOKEN": tok})

    def get_masked_status(self) -> Dict[str, str]:
        file_map = self.read_map()
        out: Dict[str, str] = {}
        for k in MANAGED_KEYS:
            val = file_map.get(k) or os.environ.get(k, "")
            out[k] = mask_value(k, val)
        if not out.get("DB_BACKEND"):
            out["DB_BACKEND"] = "sqlite"
        if not out.get("YDB_ENDPOINT"):
            out["YDB_ENDPOINT"] = "grpcs://ydb.serverless.yandexcloud.net:2135"
        if not out.get("YDB_DATABASE"):
            out["YDB_DATABASE"] = "/ru-central1/b1gsi8ph6dfbv04cq0a0/etnfi15v3alc5ai2m3ub"
        ydb_tok = file_map.get("YDB_ACCESS_TOKEN") or os.environ.get("YDB_ACCESS_TOKEN", "")
        ydb_sa = (
            file_map.get("YDB_SA_KEY_FILE")
            or file_map.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS")
            or os.environ.get("YDB_SA_KEY_FILE", "")
            or os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS", "")
        )
        out["ydb_auth_configured"] = "1" if bool(ydb_tok or ydb_sa) else "0"
        out["ydb_sa_key_file"] = ydb_sa
        out["ydb_key_name"] = Path(ydb_sa).name if ydb_sa else ""
        sa_id = ""
        if ydb_sa and Path(ydb_sa).exists():
            try:
                import json

                parsed = json.loads(Path(ydb_sa).read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    sa_id = str(parsed.get("service_account_id", "")).strip()
            except Exception:
                sa_id = ""
        out["ydb_sa_id"] = sa_id
        raw_mode = (file_map.get("WEB_ACCESS_MODE") or os.environ.get("WEB_ACCESS_MODE", "")).strip().lower()
        if raw_mode in ("public", "all", "internet", "network"):
            raw_mode = "public"
        else:
            raw_mode = "lan"
        out["web_access_mode"] = raw_mode
        out["aes_configured"] = "1" if bool(file_map.get("FACECORE_AES_KEY") or os.environ.get("FACECORE_AES_KEY")) else "0"
        out["hmac_configured"] = "1" if bool(file_map.get("FACECORE_HMAC_KEY") or os.environ.get("FACECORE_HMAC_KEY")) else "0"
        out["env_path"] = str(self.env_path)
        return out
