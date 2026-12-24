"""
Адаптер облачных баз данных (`modules/database/providers.py`).
==============================================================

Рекомендованный бесплатный облачный сервис, стабильно доступный в РФ без VPN:
  1. **Yandex Cloud YDB Serverless** (`DB_BACKEND=yandex_ydb`)
     - Тариф: Always Free навсегда (1 000 000 RU/мес + 1 ГБ хранилища бесплатно).
     - Локация: Дата-центры в России (Москва/Владимир/Рязань), аттестация 152-ФЗ (УЗ-1).
     - Работает напрямую из РФ без VPN, простая регистрация через Яндекс ID.
     - Подключение: `YDB_ENDPOINT=grpcs://ydb.serverless.yandexcloud.net:2135`,
       `YDB_DATABASE=/ru-central1/...`, `YDB_ACCESS_TOKEN=...` (или `YDB_SA_KEY_FILE=...`).
     - Пакет: `pip install ydb`.

  2. **PostgreSQL (`DATABASE_URL`)** (`DB_BACKEND=postgresql`)
     - Совместим с любым российским/облачным PostgreSQL (Timeweb Cloud, Selectel,
       Yandex Managed PostgreSQL) или бесплатным международным PG (Neon / Supabase).
     - Подключение: `DATABASE_URL=postgresql://user:pass@host:5432/dbname?sslmode=require`.
     - Пакет: `pip install psycopg[binary]` (или `psycopg2-binary`).

  3. **Локальный SQLite** (`DB_BACKEND=sqlite`, по умолчанию)
     - Работает мгновенно без интернета и служит быстрым локальным кэшем/резервом.
"""

from __future__ import annotations

import inspect
import json
import os
import socket
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

# Критично для Windows: встроенный C-ares DNS-резолвер grpcio часто зависает на IPv6/DNS
# для ydb.serverless.yandexcloud.net:2135 и падает с DEADLINE_EXCEEDED.
# Нативный резолвер ОС решает эту проблему сразу при импорте grpc/ydb.
os.environ.setdefault("GRPC_DNS_RESOLVER", "native")

# Преднастроенная база Yandex Cloud YDB Serverless проекта (`sql-base-face-id`)
# Внимание: здесь указаны только публичный адрес ресурса и путь базы (без токенов и паролей).
DEFAULT_YDB_NAME = "sql-base-face-id"
DEFAULT_YDB_ENDPOINT = "grpcs://ydb.serverless.yandexcloud.net:2135"
DEFAULT_YDB_DATABASE = "/ru-central1/b1gsi8ph6dfbv04cq0a0/etnfi15v3alc5ai2m3ub"
YANDEX_IAM_TOKENS_URL = "https://iam.api.cloud.yandex.net/iam/v1/tokens"

_IAM_CACHE_LOCK = threading.Lock()
_IAM_TOKEN_CACHE: Dict[Tuple[str, float], Tuple[str, float]] = {}

CLOUD_DB_PRESETS: List[Dict[str, str]] = [
    {
        "id": "yandex_ydb",
        "name": f"Yandex Cloud YDB Serverless ({DEFAULT_YDB_NAME})",
        "free_tier": "Always Free навсегда: 1M RU/мес + 1 ГБ",
        "region": "Россия · ru-central1 (152-ФЗ, без VPN)",
        "docs_url": "https://yandex.cloud/ru/services/ydb",
        "env_hint": f"YDB_ENDPOINT={DEFAULT_YDB_ENDPOINT}, YDB_DATABASE={DEFAULT_YDB_DATABASE}",
        "pip_package": "ydb",
    },
    {
        "id": "postgresql",
        "name": "PostgreSQL (DATABASE_URL: Timeweb / Selectel / Neon)",
        "free_tier": "Любой хостинг PostgreSQL по стандартной строке подключения",
        "region": "РФ / облако",
        "docs_url": "https://www.postgresql.org/",
        "env_hint": "DATABASE_URL=postgresql://user:password@host:5432/faceaccess?sslmode=require",
        "pip_package": "psycopg[binary]",
    },
    {
        "id": "sqlite",
        "name": "Локальный SQLite (автономно на сервере)",
        "free_tier": "Неограниченно локально, 0 настроек",
        "region": "Локальный диск сервера",
        "docs_url": "https://sqlite.org/",
        "env_hint": "SQLITE_PATH=backend/data/faceaccess.db",
        "pip_package": "встроен в Python",
    },
]


@dataclass(frozen=True)
class CloudDBConfig:
    backend: str
    sqlite_path: Path
    database_url: str = ""
    ydb_endpoint: str = ""
    ydb_database: str = ""
    ydb_access_token: str = ""
    ydb_sa_key_file: str = ""

    def masked_summary(self) -> Dict[str, Any]:
        def _mask_url(url: str) -> str:
            if not url:
                return ""
            if "://" in url and "@" in url:
                proto, rest = url.split("://", 1)
                creds, host = rest.rsplit("@", 1)
                user = creds.split(":", 1)[0]
                return f"{proto}://{user}:******@{host}"
            return url

        return {
            "backend": self.backend,
            "sqlite_path": str(self.sqlite_path),
            "database_url_masked": _mask_url(self.database_url),
            "database_url_configured": bool(self.database_url),
            "ydb_endpoint": self.ydb_endpoint,
            "ydb_database": self.ydb_database,
            "ydb_auth_configured": bool(self.ydb_access_token or self.ydb_sa_key_file),
            "presets": CLOUD_DB_PRESETS,
        }


def normalize_ydb_connection(endpoint: str = "", database: str = "") -> Tuple[str, str]:
    """
    Разбирает строку подключения Yandex Cloud YDB.
    Поддерживает как раздельные YDB_ENDPOINT + YDB_DATABASE, так и полную строку из консоли
    вида `grpcs://ydb.serverless.yandexcloud.net:2135/?database=/ru-central1/...`.
    """
    ep = (endpoint or "").strip()
    db = (database or "").strip()

    if ep and "?database=" in ep:
        parsed = urlsplit(ep)
        qs = parse_qs(parsed.query)
        extracted_db = (qs.get("database") or [""])[0].strip()
        clean_ep = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ep.split("?", 1)[0].rstrip("/")
        ep = clean_ep
        if extracted_db and not db:
            db = extracted_db
    elif ep.endswith("/"):
        ep = ep.rstrip("/")

    if not ep:
        ep = DEFAULT_YDB_ENDPOINT
    if not db:
        db = DEFAULT_YDB_DATABASE
    return ep, db


def detect_db_config(default_sqlite_path: Path) -> CloudDBConfig:
    backend = os.environ.get("DB_BACKEND", "sqlite").strip().lower()
    if backend not in {"sqlite", "postgresql", "yandex_ydb", "mysql"}:
        backend = "sqlite"
    ydb_ep, ydb_db = normalize_ydb_connection(
        os.environ.get("YDB_ENDPOINT", ""),
        os.environ.get("YDB_DATABASE", ""),
    )
    sa_key_file = (
        os.environ.get("YDB_SA_KEY_FILE", "").strip()
        or os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS", "").strip()
    )
    return CloudDBConfig(
        backend=backend,
        sqlite_path=Path(os.environ.get("SQLITE_PATH", str(default_sqlite_path))),
        database_url=os.environ.get("DATABASE_URL", "").strip(),
        ydb_endpoint=ydb_ep,
        ydb_database=ydb_db,
        ydb_access_token=os.environ.get("YDB_ACCESS_TOKEN", "").strip(),
        ydb_sa_key_file=sa_key_file,
    )


def _clean_pem_private_key(raw_key: str) -> str:
    """Убирает заголовочный комментарий Yandex Cloud перед `-----BEGIN ... PRIVATE KEY-----`."""
    marker = "-----BEGIN "
    idx = raw_key.find(marker)
    if idx > 0:
        return raw_key[idx:].strip()
    return raw_key.strip()


def validate_ydb_sa_key_file(key_path: Path) -> Tuple[bool, str, str]:
    """
    Проверяет JSON-ключ сервисного аккаунта Yandex Cloud (`yc iam key create --output key.json`).
    Такой ключ автоматически обновляет IAM-токены через RSA-2048 JWT навсегда (не нужно менять каждые 12 часов).
    Возвращает `(ok, service_account_id, message)`.
    """
    path = Path(key_path)
    if not path.exists() or not path.is_file():
        return False, "", f"Файл ключа не найден: {path}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, "", f"Файл не является корректным JSON: {exc}"
    if not isinstance(raw, dict):
        return False, "", "JSON-ключ должен быть объектом с полями id, service_account_id и private_key."

    key_id = str(raw.get("id", "")).strip()
    sa_id = str(raw.get("service_account_id", "")).strip()
    priv = str(raw.get("private_key", "")).strip()
    if not key_id or not sa_id or "PRIVATE KEY" not in priv:
        return (
            False,
            "",
            "Это не авторизованный ключ сервисного аккаунта Yandex Cloud (нужны поля id, service_account_id и private_key).",
        )
    return True, sa_id, f"Ключ сервисного аккаунта {sa_id} подтверждён (автообновление токена навсегда)."


def _build_https_ssl_context() -> ssl.SSLContext:
    """Создаёт SSLContext с актуальным набором корневых сертификатов (certifi при наличии)."""
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _mint_yandex_iam_token_via_https(sa_key_path: Path, timeout: float = 10.0) -> str:
    """
    Обменивает `key.json` сервисного аккаунта на свежий IAM-токен через стандартный HTTPS
    (`POST https://iam.api.cloud.yandex.net/iam/v1/tokens`) с автоматическим кэшированием
    и обновлением.

    Почему это надёжнее `ydb.iam.ServiceAccountCredentials` на Windows:
    стандартный `ydb.iam` обращается к `iam.api.cloud.yandex.net:443` по gRPC, что на Windows
    часто зависает с `DEADLINE_EXCEEDED` из-за C-ares DNS, IPv6 или системного прокси.
    Обмен через обычный HTTPS 443 занимает ~150 мс и сразу возвращает точную причину ошибки.
    """
    resolved = Path(sa_key_path).resolve()
    mtime = resolved.stat().st_mtime
    cache_key = (str(resolved), mtime)
    now = time.time()

    with _IAM_CACHE_LOCK:
        cached = _IAM_TOKEN_CACHE.get(cache_key)
        if cached and cached[1] - now > 300.0:
            return cached[0]

    raw = json.loads(resolved.read_text(encoding="utf-8"))
    key_id = str(raw.get("id", "")).strip()
    sa_id = str(raw.get("service_account_id", "")).strip()
    private_key = _clean_pem_private_key(str(raw.get("private_key", "")))
    if not key_id or not sa_id or "PRIVATE KEY" not in private_key:
        raise RuntimeError("Некорректный формат key.json (нужны поля id, service_account_id, private_key).")

    import jwt  # type: ignore

    iat = int(now)
    payload = {
        "aud": YANDEX_IAM_TOKENS_URL,
        "iss": sa_id,
        "iat": iat,
        "exp": iat + 3600,
    }
    encoded_jwt = jwt.encode(
        payload,
        private_key,
        algorithm="PS256",
        headers={"kid": key_id},
    )
    if isinstance(encoded_jwt, bytes):
        encoded_jwt = encoded_jwt.decode("ascii")

    body = json.dumps({"jwt": encoded_jwt}).encode("utf-8")
    req = urllib.request.Request(
        YANDEX_IAM_TOKENS_URL,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    ssl_ctx = _build_https_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="ignore")[:240]
        except Exception:
            pass
        raise RuntimeError(
            f"Yandex IAM отклонил key.json (HTTP {exc.code}). "
            f"Проверьте, что системное время на ПК точное и ключ не удалён в консоли Yandex Cloud. {err_body}"
        ) from exc
    except Exception as exc:
        raise RuntimeError(f"Нет связи с Yandex IAM по HTTPS ({YANDEX_IAM_TOKENS_URL}): {exc}") from exc

    iam_token = str(resp_data.get("iamToken", "")).strip()
    if not iam_token:
        raise RuntimeError("Yandex IAM не вернул iamToken — проверьте ключ сервисного аккаунта.")

    expires_at = now + 3300.0
    exp_iso = str(resp_data.get("expiresAt", "")).strip()
    if exp_iso:
        try:
            parsed_exp = datetime.fromisoformat(exp_iso.replace("Z", "+00:00"))
            expires_at = min(expires_at, parsed_exp.timestamp())
        except Exception:
            pass

    with _IAM_CACHE_LOCK:
        _IAM_TOKEN_CACHE[cache_key] = (iam_token, expires_at)
    return iam_token


def _parse_ydb_host_port(endpoint: str) -> Tuple[str, int]:
    ep = (endpoint or DEFAULT_YDB_ENDPOINT).strip()
    if "://" not in ep:
        ep = "grpcs://" + ep
    parsed = urlsplit(ep)
    host = parsed.hostname or "ydb.serverless.yandexcloud.net"
    port = parsed.port or (2135 if parsed.scheme == "grpcs" else 2136)
    return host, port


def _preflight_tcp_check(endpoint: str, timeout: float = 5.0) -> None:
    """Быстрая проверка TCP-доступности хоста/порта YDB (2135) до запуска gRPC."""
    host, port = _parse_ydb_host_port(endpoint)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return
    except Exception as exc:
        raise RuntimeError(
            f"Не удалось установить TCP-соединение с {host}:{port} ({exc}). "
            f"Порт {port} заблокирован брандмауэром, роутером, антивирусом или активным VPN/прокси — "
            "откройте исходящий TCP-порт 2135 или отключите VPN."
        ) from exc


def _read_sa_id_safe(sa_key_path: str) -> str:
    if not sa_key_path:
        return ""
    try:
        raw = json.loads(Path(sa_key_path).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return str(raw.get("service_account_id", "")).strip()
    except Exception:
        pass
    return ""


def _exchange_yandex_oauth_to_iam(oauth_token: str, timeout: float = 10.0) -> str:
    """Если пользователь вставил OAuth-токен (`y0_...`), автоматически меняет его на IAM-токен (`t1...`)."""
    body = json.dumps({"yandexPassportOauthToken": oauth_token.strip()}).encode("utf-8")
    req = urllib.request.Request(
        YANDEX_IAM_TOKENS_URL,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    ssl_ctx = _build_https_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Не удалось обменять OAuth-токен на IAM-токен Yandex Cloud: {exc}") from exc
    iam_token = str(resp_data.get("iamToken", "")).strip()
    if not iam_token:
        raise RuntimeError("Yandex IAM не вернул iamToken по OAuth-токену.")
    return iam_token


def _resolve_ydb_credentials(ydb_mod: Any, cfg: CloudDBConfig) -> Any:
    """Возвращает готовые credentials для YDB с приоритетом HTTPS-обмена `key.json`."""
    sa_path = (
        cfg.ydb_sa_key_file
        or os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS", "").strip()
        or os.environ.get("YDB_SA_KEY_FILE", "").strip()
    )
    if sa_path and Path(sa_path).exists():
        resolved_sa = str(Path(sa_path).resolve())
        os.environ["YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS"] = resolved_sa
        os.environ.pop("YDB_ACCESS_TOKEN_CREDENTIALS", None)
        # Приоритет 1: обмен key.json -> IAM-токен через надёжный HTTPS (обходит gRPC IAM таймауты на Windows)
        try:
            iam_token = _mint_yandex_iam_token_via_https(Path(resolved_sa))
            return ydb_mod.AccessTokenCredentials(iam_token)
        except ImportError:
            # Если pyjwt не установлен — пробуем встроенный ydb.iam
            try:
                import ydb.iam as ydb_iam  # type: ignore

                return ydb_iam.ServiceAccountCredentials.from_file(resolved_sa)
            except ImportError:
                return ydb_mod.credentials_from_env_variables()
    if cfg.ydb_access_token:
        tok = cfg.ydb_access_token.strip()
        if tok.startswith("y0_"):
            tok = _exchange_yandex_oauth_to_iam(tok)
        os.environ["YDB_ACCESS_TOKEN_CREDENTIALS"] = tok
        return ydb_mod.AccessTokenCredentials(tok)
    return ydb_mod.credentials_from_env_variables()


def _load_ydb_root_cert_candidates(ydb_mod: Any) -> List[Tuple[str, Optional[bytes]]]:
    """Возвращает варианты корневых TLS-сертификатов: официальный YDB, certifi и системный."""
    candidates: List[Tuple[str, Optional[bytes]]] = []
    if hasattr(ydb_mod, "load_ydb_root_certificate"):
        try:
            ydb_pem = ydb_mod.load_ydb_root_certificate()
            if ydb_pem:
                candidates.append(("ydb_bundle", ydb_pem))
        except Exception:
            pass
    try:
        import certifi  # type: ignore

        certifi_pem = Path(certifi.where()).read_bytes()
        if certifi_pem:
            candidates.append(("certifi", certifi_pem))
    except Exception:
        pass
    candidates.append(("system_default", None))
    return candidates


def _build_ydb_driver_config(
    ydb_mod: Any,
    cfg: CloudDBConfig,
    *,
    credentials: Any = None,
    root_certificates: Any = "__auto__",
) -> Any:
    """
    Собирает официальный `ydb.DriverConfig` для Yandex Cloud YDB Serverless:
    - Отключает перехват порта 2135 системным HTTP-прокси (`grpc.enable_http_proxy=0`).
    - Подключает постоянный ключ сервисного аккаунта `key.json` (через HTTPS-обмен на IAM-токен).
    - Передаёт `root_certificates` (YDB / certifi / system) для стабильного TLS на Windows.
    """
    creds = credentials if credentials is not None else _resolve_ydb_credentials(ydb_mod, cfg)

    root_certs = root_certificates
    if root_certificates == "__auto__":
        root_certs = None
        if hasattr(ydb_mod, "load_ydb_root_certificate"):
            try:
                root_certs = ydb_mod.load_ydb_root_certificate()
            except Exception:
                root_certs = None

    grpc_opts = [
        ("grpc.enable_http_proxy", 0),
        ("grpc.keepalive_time_ms", 30000),
        ("grpc.keepalive_timeout_ms", 10000),
        ("grpc.http2.max_pings_without_data", 0),
    ]

    kwargs: Dict[str, Any] = {
        "credentials": creds,
        "root_certificates": root_certs,
    }
    try:
        sig = inspect.signature(ydb_mod.DriverConfig)
        if "grpc_options" in sig.parameters:
            kwargs["grpc_options"] = grpc_opts
        elif "channel_options" in sig.parameters:
            kwargs["channel_options"] = grpc_opts
    except Exception:
        pass

    return ydb_mod.DriverConfig(
        cfg.ydb_endpoint,
        cfg.ydb_database,
        **kwargs,
    )


def _format_ydb_error_ru(raw_error: str, endpoint: str, *, sa_id: str = "", database: str = "") -> str:
    low = raw_error.lower()
    short_raw = " ".join(str(raw_error or "").split())[:180]
    sa_hint = f" (сервисный аккаунт {sa_id})" if sa_id else ""
    db_hint = f" для базы {database}" if database else ""
    if "permission_denied" in low or "unauthorized" in low or "unauthenticated" in low or "access denied" in low:
        return (
            f"Нет прав доступа к YDB{sa_hint}{db_hint}. "
            "Откройте консоль Yandex Cloud -> YDB -> база «sql-base-face-id» -> вкладка «Права доступа» "
            "(или Каталог -> Права доступа) -> Назначить роли -> выберите этот сервисный аккаунт "
            f"и выдайте роль «ydb.editor» или «ydb.admin». Ответ сервера: {short_raw}"
        )
    if "deadline_exceeded" in low or "timeout" in low or "failed to establish connection" in low:
        return (
            f"Нет ответа gRPC от {endpoint} за 20с (DEADLINE_EXCEEDED). "
            "Обычно это значит: 1) активен VPN/прокси или антивирус проверяет TLS на порту 2135, "
            "2) провайдер/роутер режет gRPC на порту 2135. Попробуйте отключить VPN или проверить доступ к порту 2135."
        )
    return raw_error


def _connect_yandex_ydb(cfg: CloudDBConfig):
    """
    Создаёт и ожидает готовность драйвера Yandex Cloud YDB Serverless:
    1) Проверяет TCP-доступность хоста и порта 2135 (5с).
    2) Получает свежий IAM-токен из `key.json` через HTTPS (мгновенная диагностика ключа).
    3) Пробует подключиться по gRPC с отключённым HTTP-прокси и автоподбором TLS-сертификатов.
    """
    os.environ.setdefault("GRPC_DNS_RESOLVER", "native")
    import ydb  # type: ignore

    ep, db = normalize_ydb_connection(cfg.ydb_endpoint, cfg.ydb_database)
    norm_cfg = CloudDBConfig(
        backend=cfg.backend,
        sqlite_path=cfg.sqlite_path,
        database_url=cfg.database_url,
        ydb_endpoint=ep,
        ydb_database=db,
        ydb_access_token=cfg.ydb_access_token,
        ydb_sa_key_file=cfg.ydb_sa_key_file,
    )
    sa_id = _read_sa_id_safe(
        norm_cfg.ydb_sa_key_file or os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS", "")
    )

    # Шаг 1: Быстрая проверка TCP порта 2135 до долгого ожидания gRPC
    _preflight_tcp_check(ep, timeout=5.0)

    # Шаг 2: Получаем токен авторизации (для key.json — через HTTPS 443, не через gRPC!)
    creds = _resolve_ydb_credentials(ydb, norm_cfg)

    # Шаг 3: Пробуем подключиться к YDB (сначала системный/YDB TLS, затем certifi fallback при TLS-сбое)
    cert_candidates = _load_ydb_root_cert_candidates(ydb)
    last_details = ""
    for idx, (cert_name, root_certs) in enumerate(cert_candidates):
        wait_sec = 18 if idx == 0 else 10
        driver_config = _build_ydb_driver_config(
            ydb,
            norm_cfg,
            credentials=creds,
            root_certificates=root_certs,
        )
        driver = ydb.Driver(driver_config)
        try:
            try:
                driver.wait(timeout=wait_sec, fail_fast=True)
            except TypeError:
                driver.wait(timeout=wait_sec)
            return driver
        except Exception as exc:
            details = ""
            try:
                details = str(driver.discovery_debug_details() or "").strip()
            except Exception:
                pass
            try:
                driver.stop()
            except Exception:
                pass
            combined = f"{exc} | {details}".strip(" |")
            last_details = combined or f"{cert_name}: {exc}"
            low = combined.lower()
            # При ошибке прав доступа перебирать сертификаты бессмысленно — сразу сообщаем точно
            if "permission_denied" in low or "unauthenticated" in low or "unauthorized" in low or "access denied" in low:
                raise RuntimeError(_format_ydb_error_ru(combined, ep, sa_id=sa_id, database=db)) from exc
            # Если первая попытка с ydb_bundle не удалась — пробуем certifi / system_default
            continue

    raise RuntimeError(_format_ydb_error_ru(last_details, ep, sa_id=sa_id, database=db))


def _connect_postgresql(cfg: CloudDBConfig):
    """Подключается к PostgreSQL через `psycopg` (v3) или `psycopg2`."""
    try:
        import psycopg  # type: ignore

        return psycopg.connect(cfg.database_url, connect_timeout=6)
    except ImportError:
        import psycopg2  # type: ignore

        return psycopg2.connect(cfg.database_url, connect_timeout=6)


def test_cloud_connection(cfg: CloudDBConfig) -> Dict[str, Any]:
    """Проверяет соединение с выбранной базой данных и возвращает понятный статус на русском."""
    if cfg.backend == "sqlite":
        try:
            cfg.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(cfg.sqlite_path))
            conn.execute("SELECT 1").fetchone()
            conn.close()
            return {
                "ok": True,
                "backend": "sqlite",
                "message": f"Локальная SQLite готова: {cfg.sqlite_path.name}",
            }
        except Exception as exc:
            return {"ok": False, "backend": "sqlite", "message": f"Ошибка SQLite: {exc}"}

    if cfg.backend == "yandex_ydb":
        ep, db = normalize_ydb_connection(cfg.ydb_endpoint, cfg.ydb_database)
        if not ep or not db:
            return {
                "ok": False,
                "backend": "yandex_ydb",
                "message": "Укажите YDB_ENDPOINT и YDB_DATABASE в .env или в «Настройки и БД -> Ввести ключи».",
            }
        if not cfg.ydb_access_token and not cfg.ydb_sa_key_file and not os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS"):
            return {
                "ok": False,
                "backend": "yandex_ydb",
                "message": (
                    f"База {DEFAULT_YDB_NAME} выбрана ({db}), но не указан ключ доступа. "
                    "Нажмите «Ввести ключи» и вставьте IAM-токен или путь к authorized_key.json."
                ),
            }
        if cfg.ydb_sa_key_file and not Path(cfg.ydb_sa_key_file).exists():
            return {
                "ok": False,
                "backend": "yandex_ydb",
                "message": f"Файл ключа сервисного аккаунта не найден: {cfg.ydb_sa_key_file}",
            }
        sa_id = _read_sa_id_safe(
            cfg.ydb_sa_key_file or os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS", "")
        )
        try:
            normalized_cfg = CloudDBConfig(
                backend=cfg.backend,
                sqlite_path=cfg.sqlite_path,
                database_url=cfg.database_url,
                ydb_endpoint=ep,
                ydb_database=db,
                ydb_access_token=cfg.ydb_access_token,
                ydb_sa_key_file=cfg.ydb_sa_key_file,
            )
            driver = _connect_yandex_ydb(normalized_cfg)
            try:
                with ydb_session_pool(driver) as pool:
                    pool.retry_operation_sync(lambda s: s.transaction().execute("SELECT 1;", commit_tx=True))
            finally:
                driver.stop()
            return {
                "ok": True,
                "backend": "yandex_ydb",
                "message": f"Успешное подключение к Yandex Cloud YDB ({DEFAULT_YDB_NAME})!",
            }
        except ImportError as exc:
            return {
                "ok": False,
                "backend": "yandex_ydb",
                "message": f"Не хватает драйвера Yandex YDB ({exc}). Нажмите «Пакеты» или выполните: pip install \"ydb[yc]\" pyjwt cryptography",
            }
        except Exception as exc:
            err_txt = str(exc)
            if "cryptography" in err_txt.lower() or "jwt" in err_txt.lower():
                return {
                    "ok": False,
                    "backend": "yandex_ydb",
                    "message": "Для key.json нужны пакеты pyjwt и cryptography. Нажмите «Пакеты» или: pip install \"ydb[yc]\" pyjwt cryptography",
                }
            formatted = _format_ydb_error_ru(err_txt, ep, sa_id=sa_id, database=db)
            return {"ok": False, "backend": "yandex_ydb", "message": f"Ошибка Yandex YDB: {formatted}"}

    if cfg.backend == "postgresql":
        if not cfg.database_url:
            return {
                "ok": False,
                "backend": "postgresql",
                "message": "Укажите DATABASE_URL=postgresql://... в .env или вкладке Секреты.",
            }
        try:
            conn = _connect_postgresql(cfg)
            cur = conn.cursor()
            cur.execute("SELECT version();")
            ver = cur.fetchone()
            cur.close()
            conn.close()
            short_ver = str(ver[0]).split(",")[0] if ver else "PostgreSQL"
            return {
                "ok": True,
                "backend": "postgresql",
                "message": f"Подключено к облачному PostgreSQL ({short_ver})!",
            }
        except ImportError:
            return {
                "ok": False,
                "backend": "postgresql",
                "message": "Не установлен драйвер PostgreSQL. Выполните: pip install psycopg[binary]",
            }
        except Exception as exc:
            return {"ok": False, "backend": "postgresql", "message": f"Ошибка PostgreSQL: {exc}"}

    return {"ok": False, "backend": cfg.backend, "message": f"Неизвестный тип БД: {cfg.backend}"}


class _SessionPoolCtx:
    def __init__(self, driver: Any) -> None:
        self.driver = driver
        self.pool: Any = None

    def __enter__(self):
        import ydb  # type: ignore

        self.pool = ydb.SessionPool(self.driver)
        return self.pool

    def __exit__(self, exc_type, exc, tb):
        if self.pool is not None:
            self.pool.stop()


def ydb_session_pool(driver: Any) -> _SessionPoolCtx:
    return _SessionPoolCtx(driver)


def sync_snapshot_to_cloud(cfg: CloudDBConfig, snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """
    Отправляет актуальный снимок таблиц (люди, посещения, камеры, аудит) в облачную БД
    (Yandex Cloud YDB Serverless или PostgreSQL), сохраняя локальный SQLite как быстрый кэш.
    """
    payload_str = json.dumps(snapshot, ensure_ascii=False)
    now_iso = datetime.now(timezone.utc).isoformat()

    if cfg.backend == "sqlite":
        return {"ok": True, "backend": "sqlite", "message": "Данные уже сохранены в локальной SQLite."}

    if cfg.backend == "yandex_ydb":
        ep, db = normalize_ydb_connection(cfg.ydb_endpoint, cfg.ydb_database)
        if not cfg.ydb_access_token and not cfg.ydb_sa_key_file and not os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS"):
            return {
                "ok": False,
                "backend": "yandex_ydb",
                "message": f"Укажите IAM-токен или authorized_key.json для базы {DEFAULT_YDB_NAME} («Ввести ключи»).",
            }
        try:
            import ydb  # type: ignore

            normalized_cfg = CloudDBConfig(
                backend=cfg.backend,
                sqlite_path=cfg.sqlite_path,
                database_url=cfg.database_url,
                ydb_endpoint=ep,
                ydb_database=db,
                ydb_access_token=cfg.ydb_access_token,
                ydb_sa_key_file=cfg.ydb_sa_key_file,
            )
            driver = _connect_yandex_ydb(normalized_cfg)
            table_path = f"{db.rstrip('/')}/faceaccess_snapshots"
            with ydb_session_pool(driver) as pool:
                def _ensure_table(session):
                    try:
                        session.create_table(
                            table_path,
                            ydb.TableDescription()
                            .with_column(ydb.Column("snapshot_key", ydb.OptionalType(ydb.PrimitiveType.Utf8)))
                            .with_column(ydb.Column("updated_at", ydb.OptionalType(ydb.PrimitiveType.Utf8)))
                            .with_column(ydb.Column("payload_json", ydb.OptionalType(ydb.PrimitiveType.Utf8)))
                            .with_primary_key("snapshot_key"),
                        )
                    except Exception:
                        pass

                pool.retry_operation_sync(_ensure_table)

                def _upsert(session):
                    query = """
                        DECLARE $k AS Utf8;
                        DECLARE $ts AS Utf8;
                        DECLARE $payload AS Utf8;
                        UPSERT INTO faceaccess_snapshots (snapshot_key, updated_at, payload_json)
                        VALUES ($k, $ts, $payload);
                    """
                    prepared = session.prepare(query)
                    session.transaction(ydb.SerializableReadWrite()).execute(
                        prepared,
                        {"$k": "latest", "$ts": now_iso, "$payload": payload_str},
                        commit_tx=True,
                    )

                pool.retry_operation_sync(_upsert)
            driver.stop()
            return {"ok": True, "backend": "yandex_ydb", "message": "Снимок базы синхронизирован с Yandex Cloud YDB!"}
        except Exception as exc:
            return {"ok": False, "backend": "yandex_ydb", "message": f"Синхронизация YDB не удалась: {exc}"}

    if cfg.backend == "postgresql":
        if not cfg.database_url:
            return {"ok": False, "backend": "postgresql", "message": "Не задан DATABASE_URL."}
        try:
            conn = _connect_postgresql(cfg)
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS faceaccess_snapshots (
                    snapshot_key TEXT PRIMARY KEY,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                INSERT INTO faceaccess_snapshots (snapshot_key, updated_at, payload_json)
                VALUES (%s, %s, %s)
                ON CONFLICT (snapshot_key)
                DO UPDATE SET updated_at = EXCLUDED.updated_at, payload_json = EXCLUDED.payload_json;
                """,
                ("latest", now_iso, payload_str),
            )
            conn.commit()
            cur.close()
            conn.close()
            return {"ok": True, "backend": "postgresql", "message": "Снимок базы синхронизирован с PostgreSQL!"}
        except Exception as exc:
            return {"ok": False, "backend": "postgresql", "message": f"Синхронизация PostgreSQL не удалась: {exc}"}

    return {"ok": False, "backend": cfg.backend, "message": "Неподдерживаемый облачный провайдер."}
