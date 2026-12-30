"""
Веб-сервер Data Plane с RBAC и разделением плоскостей (`backend/app.py`, v5.0).
===============================================================================

Двухуровневая архитектура Cerberus v5.0 (152-ФЗ, принцип наименьших привилегий):
  1. **Control Plane (`Cerberus.exe` — локальная C++ консоль администратора)**:
     Работает ТОЛЬКО на сервере. Вкл/выкл веб-сервера, подтверждение заявок на аккаунты
     с назначением роли, управление камерами и зонами, ключи AES-256/HMAC, пароли БД,
     бэкапы и полный аудит-лог.
  2. **Data Plane (этот Flask-сервер + `frontend/`)**:
     Удалённый браузерный портал для сотрудников. На сайте НЕТ инфраструктурных кнопок
     и НЕТ административных API-мутаций (они заблокированы с кодом 403 Control Plane Only).
     Доступ к функциям определяется исключительно назначенными разрешениями RBAC; названия ролей не имеют привилегированного смысла.
"""

from __future__ import annotations

import csv
import hmac
import html
import io
import ipaddress
import json
import logging
import mimetypes
import os
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urlparse

_ROOT = Path(__file__).resolve().parent.parent
for _candidate in (_ROOT, _ROOT / "face_recognition_module"):
    if _candidate.exists() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from modules.access_control import (
    CONTROL_PLANE_ONLY_MESSAGE,
    assert_account_can_login,
    can_perform_action,
)
from modules.database import (
    CLOUD_DB_PRESETS,
    DEFAULT_CATEGORY_SCHEDULES,
    RetentionScheduler,
    detect_db_config,
    ensure_retention_settings_file,
    load_retention_settings,
    resolve_settings_path,
    serialize_weekdays_meta,
)

from .config import BackendConfig, get_config
from .db import Database

logger = logging.getLogger("backend.app")

# Гарантируем корректные MIME-типы на Windows (в реестре Windows .js иногда отдаётся как text/plain!)
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/manifest+json", ".json")
mimetypes.add_type("image/svg+xml", ".svg")


# ============================================================================
# ЧИСТЫЕ ФУНКЦИИ ДЛЯ РАСЧЁТОВ И ЭКСПОРТА
# ============================================================================

def _parse_hhmm_to_minutes(hhmm: str) -> Optional[int]:
    try:
        h, m = hhmm.strip().split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return None


def _minutes_to_hhmm(total_minutes: float) -> str:
    mins = max(0, int(round(total_minutes)))
    return f"{(mins // 60) % 24:02d}:{mins % 60:02d}"


def compute_dashboard_stats(
    people: Sequence[Dict[str, Any]],
    attendance_rows: Sequence[Dict[str, Any]],
    today_str: Optional[str] = None,
) -> Dict[str, Any]:
    today = today_str or date.today().isoformat()
    active_people = [p for p in people if p.get("active", True)]
    total_people = len(active_people)

    today_rows = [r for r in attendance_rows if r.get("date") == today]
    unique_today = {r["name"] for r in today_rows}
    came_today = len(unique_today)
    late_today = sum(1 for r in today_rows if r.get("status") == "Опоздал")
    in_building = sum(1 for r in today_rows if r.get("check_out") in (None, "", "—"))
    absent_today = max(0, total_people - came_today)

    in_minutes = [m for r in today_rows if (m := _parse_hhmm_to_minutes(str(r.get("check_in", "")))) is not None]
    avg_time = _minutes_to_hhmm(sum(in_minutes) / len(in_minutes)) if in_minutes else "—"

    base_day = date.fromisoformat(today)
    weekday_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    weekly_series = []
    prev_weekly_series = []
    for offset in range(6, -1, -1):
        d = base_day - timedelta(days=offset)
        d_iso = d.isoformat()
        day_rows = [r for r in attendance_rows if r.get("date") == d_iso]
        weekly_series.append(
            {
                "date": d_iso,
                "label": weekday_names[d.weekday()],
                "present": sum(1 for r in day_rows if r.get("status") in {"Присутствует", "Вышел", "Зашёл"}),
                "late": sum(1 for r in day_rows if r.get("status") == "Опоздал"),
                "total": len(day_rows),
            }
        )
        prev_d = base_day - timedelta(days=offset + 7)
        prev_iso = prev_d.isoformat()
        prev_rows = [r for r in attendance_rows if r.get("date") == prev_iso]
        prev_weekly_series.append(
            {
                "date": prev_iso,
                "label": weekday_names[prev_d.weekday()],
                "present": sum(1 for r in prev_rows if r.get("status") in {"Присутствует", "Вышел", "Зашёл"}),
                "late": sum(1 for r in prev_rows if r.get("status") == "Опоздал"),
                "total": len(prev_rows),
            }
        )

    monthly_series = []
    for offset in range(13, -1, -1):
        d = base_day - timedelta(days=offset)
        d_iso = d.isoformat()
        day_rows = [r for r in attendance_rows if r.get("date") == d_iso]
        monthly_series.append(
            {
                "date": d_iso,
                "label": d.strftime("%d.%m"),
                "total": len(day_rows),
                "late": sum(1 for r in day_rows if r.get("status") == "Опоздал"),
            }
        )

    hour_counts: Dict[int, int] = {h: 0 for h in range(7, 14)}
    for r in attendance_rows:
        mins = _parse_hhmm_to_minutes(str(r.get("check_in", "")))
        if mins is not None:
            hr = mins // 60
            if hr in hour_counts:
                hour_counts[hr] += 1
    peak_hours = [{"hour": f"{h:02d}:00", "count": hour_counts[h]} for h in range(7, 14)]

    sorted_early = sorted(
        today_rows,
        key=lambda r: _parse_hhmm_to_minutes(str(r.get("check_in", "23:59"))) or 9999,
    )[:5]
    early_birds = [
        {"name": r["name"], "group": r["group"], "check_in": r["check_in"], "status": r["status"]}
        for r in sorted_early
    ]

    status_pie = {
        "present": max(0, came_today - late_today),
        "late": late_today,
        "absent": absent_today,
    }

    return {
        "mode": "organization",
        "date": today,
        "kpi": {
            "total_people": total_people,
            "came_today": came_today,
            "late_today": late_today,
            "absent_today": absent_today,
            "avg_check_in": avg_time,
            "in_building": in_building,
            "attendance_pct": round((came_today / total_people) * 100.0, 1) if total_people > 0 else 0.0,
        },
        "weekly_series": weekly_series,
        "prev_weekly_series": prev_weekly_series,
        "monthly_series": monthly_series,
        "status_pie": status_pie,
        "peak_hours": peak_hours,
        "early_birds": early_birds,
        "today_attendance": today_rows,
    }


def compute_analytics_payload(
    people: Sequence[Dict[str, Any]],
    attendance_rows: Sequence[Dict[str, Any]],
    work_start_hour: int = 8,
    work_start_minute: int = 30,
) -> Dict[str, Any]:
    active_people = [p for p in people if p.get("active", True)]
    total_active = max(1, len(active_people))

    by_day: Dict[str, int] = defaultdict(int)
    by_person: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_month: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for row in attendance_rows:
        d_str = str(row.get("date", ""))
        if len(d_str) >= 10:
            by_day[d_str] += 1
            by_month[d_str[:7]].append(row)
        by_person[str(row.get("name", ""))].append(row)

    recent_days = sorted(by_day.keys())[-7:]
    if recent_days:
        avg_daily = sum(by_day[d] for d in recent_days) / len(recent_days)
        forecast_pct = min(100.0, round((avg_daily / total_active) * 100.0, 1))
        forecast_count = int(round(avg_daily))
    else:
        forecast_pct = 0.0
        forecast_count = 0

    early_threshold = work_start_hour * 60 + work_start_minute - 15
    larks: List[str] = []
    owls: List[str] = []
    unstable: List[str] = []
    anomalies: List[Dict[str, Any]] = []

    for name, rows in by_person.items():
        mins_list = [m for r in rows if (m := _parse_hhmm_to_minutes(str(r.get("check_in", "")))) is not None]
        late_cnt = sum(1 for r in rows if r.get("status") == "Опоздал")
        late_ratio = late_cnt / max(1, len(rows))

        if mins_list:
            avg_m = sum(mins_list) / len(mins_list)
            spread = max(mins_list) - min(mins_list)
            if avg_m <= early_threshold and late_cnt == 0:
                larks.append(name)
            elif late_ratio >= 0.3:
                owls.append(name)
            elif spread >= 35:
                unstable.append(name)
            else:
                larks.append(name)

        if late_cnt >= 2:
            anomalies.append(
                {
                    "severity": "warning",
                    "person": name,
                    "title": f"Систематические опоздания ({late_cnt} раз)",
                    "details": f"Доля опозданий: {round(late_ratio * 100)}%",
                }
            )

    monthly_dynamics = []
    for ym in sorted(by_month.keys())[-7:]:
        m_rows = by_month[ym]
        late_m = sum(1 for r in m_rows if r.get("status") == "Опоздал")
        monthly_dynamics.append(
            {
                "month": ym,
                "total_visits": len(m_rows),
                "late_visits": late_m,
                "on_time_pct": round(((len(m_rows) - late_m) / max(1, len(m_rows))) * 100.0, 1),
            }
        )

    group_counts = Counter(str(r.get("group", "Без группы")) for r in attendance_rows)
    group_comparison = [{"group": g, "visits": c} for g, c in group_counts.most_common(8)]

    return {
        "forecast_tomorrow": {
            "expected_count": forecast_count,
            "expected_pct": forecast_pct,
            "basis_days": len(recent_days),
        },
        "clusters": {
            "larks": {"label": "Жаворонки", "count": len(larks), "members": larks[:10]},
            "owls": {"label": "Совы", "count": len(owls), "members": owls[:10]},
            "unstable": {"label": "Нестабильные", "count": len(unstable), "members": unstable[:10]},
        },
        "anomalies": anomalies[:20],
        "monthly_dynamics": monthly_dynamics,
        "group_comparison": group_comparison,
    }


def build_csv_bytes(headers: Sequence[str], rows: Sequence[Sequence[Any]], excel_bom: bool = False) -> bytes:
    buf = io.StringIO()
    if excel_bom:
        buf.write("\ufeff")
    writer = csv.writer(buf, delimiter=";" if excel_bom else ",")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["" if v is None else str(v) for v in row])
    return buf.getvalue().encode("utf-8")


def build_printable_html_report(title: str, headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    safe_title = html.escape(title)
    th_cells = "".join(f"<th>{html.escape(str(h))}</th>" for h in headers)
    tr_rows = []
    for row in rows:
        tds = "".join(f"<td>{html.escape('' if v is None else str(v))}</td>" for v in row)
        tr_rows.append(f"<tr>{tds}</tr>")
    body_rows = "\n".join(tr_rows) or f"<tr><td colspan='{len(headers)}'>Нет данных за период</td></tr>"
    return (
        "<!DOCTYPE html><html lang='ru'><head><meta charset='utf-8'>"
        f"<title>{safe_title}</title>"
        "<style>body{font-family:system-ui,sans-serif;padding:24px;color:#0f172a;}"
        "h1{font-size:20px;margin-bottom:12px;}table{width:100%;border-collapse:collapse;font-size:13px;}"
        "th,td{border:1px solid #cbd5e1;padding:8px 10px;text-align:left;}th{background:#f1f5f9;}</style>"
        f"</head><body><h1>{safe_title}</h1>"
        f"<table><thead><tr>{th_cells}</tr></thead><tbody>{body_rows}</tbody></table>"
        "</body></html>"
    )


def safe_resolve_static(base_dir: Path, requested_path: str) -> Optional[Path]:
    """Защита от Path Traversal (`../../etc/passwd`): отдаёт файлы строго внутри `frontend/`."""
    clean = requested_path.lstrip("/") or "index.html"
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / clean).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError:
        return None
    if candidate.is_file():
        return candidate
    return None


def is_private_lan_ip(ip_str: str) -> bool:
    """
    Проверяет, относится ли клиент к тому же Wi-Fi / локальной сети (RFC1918 / loopback / link-local).
    Внешние публичные интернет-адреса отклоняются.
    """
    raw = str(ip_str or "").strip()
    if not raw:
        return True
    if raw.lower() == "localhost":
        return True
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(raw)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return bool(addr.is_loopback or addr.is_private or addr.is_link_local)
    except ValueError:
        return False


def _is_origin_allowed(origin: str, cfg: BackendConfig, same_host_origin: str, network_mode: bool) -> bool:
    if not origin:
        return False
    if origin in cfg.cors_allowed_origins or origin == same_host_origin:
        return True
    if network_mode:
        try:
            host = urlparse(origin).hostname or ""
            return is_private_lan_ip(host)
        except Exception:
            return False
    return False


# ============================================================================
# ФАБРИКА FLASK-ПРИЛОЖЕНИЯ (`create_app`)
# ============================================================================

def create_app(
    config: Optional[BackendConfig] = None,
    db: Optional[Database] = None,
    ml: Optional[Any] = None,
):
    from flask import Flask, Response, g, jsonify, request, send_file

    try:
        from face_recognizer import get_openapi_spec
    except Exception:
        def get_openapi_spec() -> Dict[str, Any]:
            return {"openapi": "3.0.3", "info": {"title": "Cerberus Data Plane API", "version": "5.0.0"}}

    cfg = config or get_config()
    database = db or Database(cfg.sqlite_path)

    if ml is None:
        from .ml_service import MLService

        ml_service = MLService(cfg, database)
    else:
        ml_service = ml

    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = cfg.max_upload_mb * 1024 * 1024
    app.config["JSON_AS_ASCII"] = False

    app.extensions["cerberus_config"] = cfg
    app.extensions["cerberus_db"] = database
    app.extensions["cerberus_ml"] = ml_service

    # Автоудаление устаревших данных БД по настройкам из `cerberus_settings.json` (по умолчанию 7 дней)
    retention_settings_path = ensure_retention_settings_file(resolve_settings_path(_ROOT))
    retention_desktop_dir = Path(
        os.environ.get("FACEACCESS_DESKTOP_DATA_DIR") or str(_ROOT / "desktop_data")
    ).resolve()
    retention_scheduler = RetentionScheduler(
        database,
        retention_settings_path,
        journal_photos_dir=(retention_desktop_dir / "journal_photos").resolve(),
        backup_dir=(retention_desktop_dir / "backups").resolve(),
        on_cleanup=lambda res: (
            logger.info(
                "Автоочистка БД (%s дн., до %s): удалено записей=%s (посещений=%s, увед.=%s, сессий=%s)",
                res.get("retention_days"),
                res.get("cutoff_date"),
                res.get("total_deleted"),
                res.get("deleted_attendance"),
                res.get("deleted_notifications"),
                res.get("deleted_sessions"),
            )
            if res.get("total_deleted", 0) > 0
            else None
        ),
    )
    retention_scheduler.start()
    app.extensions["cerberus_retention"] = retention_scheduler
    app.extensions["cerberus_settings_path"] = retention_settings_path

    def _web_access_mode() -> str:
        raw = os.environ.get("WEB_ACCESS_MODE", "").strip().lower()
        if raw in ("public", "all", "internet", "network"):
            return "public"
        if raw in ("lan", "wifi"):
            return "lan"
        if raw == "local":
            return "local"
        return "lan" if cfg.host in ("0.0.0.0", "::") else "local"

    session_cookie_name = "cerberus_session"

    def _request_is_secure() -> bool:
        if request.is_secure:
            return True
        trust_proxy = os.environ.get("CERBERUS_TRUST_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}
        forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
        return trust_proxy and forwarded_proto == "https"

    def _cookie_is_secure() -> bool:
        configured = os.environ.get("CERBERUS_COOKIE_SECURE", "").strip().lower()
        return configured in {"1", "true", "yes", "on"} or _request_is_secure() or (
            os.environ.get("CERBERUS_REQUIRE_HTTPS", "").strip().lower() in {"1", "true", "yes", "on"}
        )

    def _client_ip() -> str:
        trust_proxy = os.environ.get("CERBERUS_TRUST_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}
        if trust_proxy:
            forwarded = request.headers.get("X-Forwarded-For", "").split(",", 1)[0].strip()
            try:
                return str(ipaddress.ip_address(forwarded))
            except ValueError:
                pass
        return request.remote_addr or "unknown"

    @app.after_request
    def _apply_cors_and_security_headers(response):
        origin = request.headers.get("Origin", "")
        mode = _web_access_mode()
        same_host_origin = request.host_url.rstrip("/")
        if _is_origin_allowed(origin, cfg, same_host_origin, mode in ("lan", "public")):
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Admin-Token, X-Cerberus-Request"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if response.status_code == 401 and request.cookies.get(session_cookie_name) and not request.headers.get("Authorization", "").lower().startswith("bearer "):
            response.delete_cookie(session_cookie_name, path="/", secure=_cookie_is_secure(), httponly=True, samesite="Strict")
        if _request_is_secure():
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.before_request
    def _enforce_wifi_lan_and_options():
        remote = request.remote_addr or ""
        mode = _web_access_mode()
        if remote and mode != "public":
            if mode == "lan":
                if not is_private_lan_ip(remote):
                    return jsonify({"error": "Доступ разрешён только устройствам из одной Wi-Fi / локальной сети."}), 403
            else:
                try:
                    addr = ipaddress.ip_address(remote)
                    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                        addr = addr.ipv4_mapped
                    if not addr.is_loopback:
                        return jsonify({"error": "Веб-портал работает в режиме «Только этот ПК» (127.0.0.1)."}), 403
                except ValueError:
                    pass
        if os.environ.get("CERBERUS_REQUIRE_HTTPS", "").strip().lower() in {"1", "true", "yes", "on"} and not _request_is_secure():
            return jsonify({"error": "Для веб-портала обязательно HTTPS-соединение.", "code": "https_required"}), 426
        if request.method == "OPTIONS":
            return Response(status=204)
        if (
            request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and request.cookies.get(session_cookie_name)
            and not request.headers.get("Authorization", "").lower().startswith("bearer ")
            and request.path not in {"/api/auth/login", "/api/auth/request-access"}
        ):
            origin = request.headers.get("Origin", "").rstrip("/")
            if not origin or origin != request.host_url.rstrip("/"):
                return jsonify({"error": "Запрос отклонён проверкой CSRF Origin.", "code": "csrf_rejected"}), 403
        return None

    def _extract_bearer_token() -> str:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return request.cookies.get(session_cookie_name, "").strip()

    def _control_plane_forbidden():
        return (
            jsonify(
                {
                    "error": CONTROL_PLANE_ONLY_MESSAGE,
                    "control_plane_only": True,
                    "plane": "data_plane",
                }
            ),
            403,
        )

    def require_auth(permission: Optional[str] = None) -> Callable:
        """
        Проверяет Bearer-токен, статус аккаунта (`approved`) и разрешение RBAC.
        При блокировке аккаунта в Cerberus.exe немедленно возвращает `code: account_blocked`.
        """

        def decorator(fn: Callable) -> Callable:
            @wraps(fn)
            def wrapper(*args, **kwargs):
                token = _extract_bearer_token()
                user, reason = database.inspect_token_status(token)
                if reason == "blocked":
                    return (
                        jsonify(
                            {
                                "error": "Ваш аккаунт заблокирован администратором в Cerberus.exe.",
                                "code": "account_blocked",
                                "blocked": True,
                            }
                        ),
                        401,
                    )
                if reason == "pending":
                    return (
                        jsonify(
                            {
                                "error": "Заявка на доступ ожидает подтверждения администратором в Cerberus.exe.",
                                "code": "account_pending",
                            }
                        ),
                        401,
                    )
                if user is None:
                    return (
                        jsonify(
                            {
                                "error": "Требуется вход в систему (Authorization: Bearer <token>)",
                                "code": "unauthorized",
                            }
                        ),
                        401,
                    )
                granted = set(user.get("permissions") or [])
                if permission and permission not in granted and not (
                    permission == "dashboard:read" and "dashboard:self" in granted
                ):
                    return (
                        jsonify(
                            {
                                "error": f"Недостаточно прав для роли «{user['role_label']}» (принцип наименьших привилегий).",
                                "required_permission": permission,
                                "role": user["role"],
                            }
                        ),
                        403,
                    )
                g.current_user = user
                g.current_token = token
                return fn(*args, **kwargs)

            return wrapper

        return decorator

    # ------------------------------------------------------------------
    # 0. ЗДОРОВЬЕ СЕРВЕРА И ОПИСАНИЕ ДВУХУРОВНЕВОЙ АРХИТЕКТУРЫ
    # ------------------------------------------------------------------
    @app.get("/api/health")
    def api_health():
        web_mode = _web_access_mode()
        return jsonify(
            {
                "status": "ok",
                "service": "Cerberus Data Plane",
                "version": "5.0.0",
                "plane": "data_plane",
                "control_plane": "Cerberus.exe (local C++17 Admin Console)",
                "web_access_mode": web_mode,
                "db_backend": cfg.db_backend,
                "ydb_name": "sql-base-face-id",
                "ydb_database": cfg.ydb_database,
                "ydb_auth_configured": bool(cfg.ydb_sa_key_file or cfg.ydb_access_token),
                "aes_encryption_enabled": cfg.use_aes_encryption,
                "integrations": {
                    "yandex_ydb_configured": cfg.db_backend == "yandex_ydb" and bool(cfg.ydb_database),
                    "postgresql_configured": cfg.db_backend == "postgresql" and bool(cfg.database_url),
                    "mysql_configured": cfg.db_backend == "mysql" and bool(cfg.mysql_user),
                    "max_bot_configured": bool(cfg.max_bot_token),
                    "telegram_configured": bool(cfg.telegram_bot_token and cfg.telegram_chat_id),
                    "smtp_configured": bool(cfg.smtp_host and cfg.smtp_user),
                    "onnx_configured": bool(cfg.onnx_model_path),
                },
            }
        )

    @app.get("/api/system/architecture")
    def api_architecture():
        return jsonify(
            {
                "version": "5.0.0",
                "architecture": "Control Plane / Data Plane Separation + RBAC (152-FZ)",
                "control_plane": {
                    "component": "Cerberus.exe (C++17 + Python ML Worker)",
                    "exposure": "Локально на сервере (недоступен из интернета)",
                    "capabilities": [
                        "Включение / выключение веб-сервера одной кнопкой",
                        "Подтверждение заявок на аккаунты сайта и назначение ролей RBAC",
                        "Управление камерами и зонами (добавить / удалить)",
                        "Хранилище секретов (AES-256, HMAC, пароли облачной БД)",
                        "Мониторинг здоровья (CPU, RAM, диск, ML, БД)",
                        "Бэкап базы данных в 1 клик и аудит-лог 152-ФЗ",
                    ],
                },
                "data_plane": {
                    "component": "Веб-портал сотрудников (Flask + Bootstrap 5)",
                    "exposure": "Удалённый доступ по сети / браузеру",
                    "admin_mutations_allowed": False,
                    "roles": {
                        r["name"]: {"label": r["label"], "description": r["description"], "pages": r["pages"]}
                        for r in database.list_roles()
                    },
                },
                "cloud_db": {
                    "active_backend": cfg.db_backend,
                    "presets": CLOUD_DB_PRESETS,
                },
            }
        )

    # ------------------------------------------------------------------
    # 1. АВТОРИЗАЦИЯ, ЗАЯВКИ НА ДОСТУП И СВОЙ ПРОФИЛЬ
    # ------------------------------------------------------------------
    @app.get("/api/auth/status")
    def api_auth_status():
        return jsonify(
            {
                "needs_setup": False,
                "plane": "data_plane",
                "registration_mode": "approval_required_in_launcher",
            }
        )

    @app.post("/api/auth/setup-admin")
    def api_setup_admin():
        """Отключено: вход без регистрации и подтверждения в Cerberus.exe запрещён."""
        return (
            jsonify(
                {
                    "error": "Вход без регистрации отключён. Подайте заявку во вкладке «Заявка на доступ» и подтвердите аккаунт в локальном приложении Cerberus.exe.",
                    "control_plane_only": True,
                }
            ),
            403,
        )

    @app.post("/api/auth/request-access")
    def api_request_access():
        """
        Сотрудник отправляет заявку на доступ к веб-порталу.
        Аккаунт создаётся в статусе `pending` — вход откроется ТОЛЬКО после подтверждения
        и назначения роли администратором в локальном C++ приложении Cerberus.exe!
        """
        payload = request.get_json(silent=True) or {}
        first_name = str(payload.get("first_name", "")).strip()
        last_name = str(payload.get("last_name", "")).strip()
        email = str(payload.get("email", "")).strip().lower()
        password = str(payload.get("password", ""))
        requested_role = str(payload.get("requested_role", "")).strip()
        requested_permissions = payload.get("requested_permissions", [])
        if not isinstance(requested_permissions, list) or len(requested_permissions) > 64:
            return jsonify({"error": "Некорректный список запрашиваемых разрешений."}), 400
        allowed_permissions = {item["code"] for item in database.list_permissions()}
        requested_permissions = list(dict.fromkeys(str(x).strip() for x in requested_permissions if str(x).strip()))
        unknown_permissions = sorted(set(requested_permissions) - allowed_permissions)
        if unknown_permissions:
            return jsonify({"error": "Неизвестные разрешения в заявке.", "unknown": unknown_permissions}), 400
        if len(requested_role) > 80:
            return jsonify({"error": "Название желаемой роли слишком длинное."}), 400

        if not first_name:
            return jsonify({"error": "Укажите ваше имя"}), 400
        if not email or "@" not in email:
            return jsonify({"error": "Укажите корректный email"}), 400
        if len(password) < 8:
            return jsonify({"error": "Пароль должен быть не короче 8 символов"}), 400

        try:
            user = database.request_user_access(
                first_name=first_name,
                last_name=last_name,
                email=email,
                password=password,
                requested_role=requested_role,
                requested_permissions=requested_permissions,
                phone=str(payload.get("phone", "")),
                linked_person_name="",
            )
        except Exception:
            return jsonify({"error": "Пользователь с таким email уже существует"}), 409

        database.log_admin_action(
            email,
            f"Заявка на доступ к сайту (желаемая роль: {requested_role or 'не указана'}) — ожидает подтверждения в Control Plane",
            "bi-person-plus",
            "warning",
        )
        return (
            jsonify(
                {
                    "ok": True,
                    "status": "pending",
                    "user": user,
                    "request": user,
                    "message": "Заявка отправлена! Администратор подтвердит ваш аккаунт и назначит роль в приложении Cerberus.exe.",
                }
            ),
            201,
        )

    @app.post("/api/auth/login")
    def api_login():
        payload = request.get_json(silent=True) or {}
        email = str(payload.get("email", "")).strip()
        password = str(payload.get("password", ""))
        remember = bool(payload.get("remember", False))
        client_ip = _client_ip()
        if database.is_login_rate_limited(email, client_ip):
            response = jsonify({"error": "Слишком много неудачных попыток входа. Повторите через 15 минут.", "code": "rate_limited"})
            response.headers["Retry-After"] = "900"
            return response, 429
        user = database.authenticate_user(email, password)
        if user is None:
            database.record_login_failure(email, client_ip)
        else:
            database.clear_login_failures(email, client_ip)
        # A local Control Plane account intentionally has no Data Plane role.
        # It must never acquire a web session merely because its account is approved.
        if user is not None and str(user.get("account_status", "")).lower() == "approved" and not str(user.get("role") or "").strip():
            return jsonify({
                "error": "Эта учётная запись предназначена только для локального Control Plane.",
                "code": "control_plane_only",
                "control_plane_only": True,
            }), 403
        ok, err_msg, code = assert_account_can_login(user)
        if not ok or user is None:
            status_val = str(user.get("account_status", "")).strip().lower() if user else ""
            err_payload: Dict[str, Any] = {"error": err_msg}
            if status_val == "blocked":
                err_payload["code"] = "account_blocked"
                err_payload["blocked"] = True
            elif status_val == "pending":
                err_payload["code"] = "account_pending"
            return jsonify(err_payload), code
        token = database.create_session(user["id"], remember=remember)
        database.log_admin_action(
            user["email"],
            f"Вход в веб-портал (роль: {user['role_label']})",
            "bi-box-arrow-in-right",
            "primary",
        )
        response = jsonify({"user": user})
        response.set_cookie(
            session_cookie_name, token,
            max_age=14 * 24 * 60 * 60 if remember else None,
            httponly=True, secure=_cookie_is_secure(), samesite="Strict", path="/",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/auth/logout")
    @require_auth()
    def api_logout():
        database.delete_session(g.current_token)
        response = jsonify({"ok": True})
        response.delete_cookie(session_cookie_name, path="/", secure=_cookie_is_secure(), httponly=True, samesite="Strict")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/auth/me")
    @require_auth()
    def api_me():
        return jsonify({"user": g.current_user})

    @app.put("/api/profile")
    @require_auth(permission="profile:self")
    def api_update_profile():
        payload = request.get_json(silent=True) or {}
        updated = database.update_user_profile(
            user_id=g.current_user["id"],
            first_name=str(payload.get("first_name", g.current_user["first_name"])),
            last_name=str(payload.get("last_name", g.current_user["last_name"])),
            email=str(payload.get("email", g.current_user["email"])),
            phone=str(payload.get("phone", g.current_user["phone"])),
        )
        database.log_admin_action(g.current_user["email"], "Обновил личные данные профиля", "bi-person-check", "info")
        return jsonify({"user": updated})

    @app.post("/api/auth/change-password")
    @require_auth(permission="profile:self")
    def api_change_password():
        """Сотрудник может менять ТОЛЬКО пароль своего собственного аккаунта."""
        payload = request.get_json(silent=True) or {}
        old_pw = str(payload.get("old_password", ""))
        new_pw = str(payload.get("new_password", ""))
        if len(new_pw) < 8:
            return jsonify({"error": "Новый пароль должен быть не короче 8 символов"}), 400
        ok = database.change_user_password(g.current_user["id"], old_pw, new_pw, current_token=g.current_token)
        if not ok:
            return jsonify({"error": "Старый пароль введён неверно"}), 400
        database.log_admin_action(g.current_user["email"], "Сменил пароль своей учётной записи", "bi-key-fill", "warning")
        return jsonify({"ok": True})

    @app.get("/api/profile/audit")
    @require_auth(permission="profile:self")
    def api_profile_audit():
        # Профиль даёт доступ только к собственным событиям; флаг self_scoped не является ACL.
        email = g.current_user["email"].lower()
        all_items = [
            a for a in database.list_admin_actions(limit=200)
            if str(a.get("user_email", "")).lower() == email
        ]
        return jsonify({"items": all_items[:30]})

    # ------------------------------------------------------------------
    # 2. ПЕРСОНАЛЬНЫЙ КАБИНЕТ (Сотрудник / Персонал) И ГЛАВНЫЙ ДАШБОРД
    # ------------------------------------------------------------------
    @app.get("/api/my-attendance")
    @require_auth()
    def api_my_attendance():
        permissions = set(g.current_user.get("permissions") or [])
        if not ({"attendance:read_self", "attendance:read_all", "dashboard:self", "dashboard:read"} & permissions):
            return jsonify({"error": "Недостаточно прав для просмотра личной посещаемости."}), 403
        person_name = g.current_user.get("linked_person_name") or g.current_user.get("full_name") or ""
        summary = database.get_personal_attendance_summary(person_name)
        summary["role"] = g.current_user["role"]
        summary["role_label"] = g.current_user["role_label"]
        return jsonify({"summary": summary, **summary})

    @app.get("/api/dashboard")
    @require_auth(permission="dashboard:read")
    def api_dashboard():
        user = g.current_user
        user_permissions = set(user.get("permissions") or [])
        if "dashboard:self" in user_permissions and "dashboard:read" not in user_permissions:
            person_name = user.get("linked_person_name") or user.get("full_name") or ""
            summary = database.get_personal_attendance_summary(person_name)
            return jsonify(
                {
                    "mode": "self",
                    "role": user["role"],
                    "role_label": user["role_label"],
                    "my_summary": summary,
                    "today_attendance": summary["history"],
                }
            )

        people = database.list_people()
        rows = database.list_attendance(limit=2000)
        stats = compute_dashboard_stats(people, rows)
        stats["cameras"] = database.list_cameras()
        stats["unread_notifications"] = sum(1 for n in database.list_notifications() if not n["read"])
        return jsonify(stats)

    # ------------------------------------------------------------------
    # 3. КАМЕРЫ И МОНИТОРИНГ ПРОХОДОВ (`security` — Охранник)
    # ------------------------------------------------------------------
    def _extract_frame_from_request():
        from .ml_service import decode_base64_image, decode_image_bytes

        for field in ("image", "photo", "file"):
            if field in request.files:
                return decode_image_bytes(request.files[field].read())
        payload = request.get_json(silent=True) or {}
        b64 = payload.get("image_base64") or payload.get("photo_base64") or ""
        if b64:
            return decode_base64_image(str(b64))
        return None

    # ------------------------------------------------------------------
    # 3.1 МОСТ ЖИВЫХ КАМЕР И ФОТО-СИНХРОНИЗАЦИИ (Cerberus.exe <-> Веб-портал)
    # ------------------------------------------------------------------
    desktop_data_dir = Path(
        os.environ.get("FACEACCESS_DESKTOP_DATA_DIR") or str(_ROOT / "desktop_data")
    ).resolve()
    live_bridge_dir = (desktop_data_dir / "live_bridge").resolve()
    def _desktop_live_paths(camera_id: str) -> tuple[Path, Path]:
        safe_id = "".join(ch for ch in str(camera_id or "0") if ch.isalnum() or ch in "_-") or "0"
        return (
            live_bridge_dir / f"live_web_{safe_id}.jpg",
            live_bridge_dir / f"live_web_meta_{safe_id}.json",
        )
    journal_photos_dir = (desktop_data_dir / "journal_photos").resolve()
    web_inbox_dir = (desktop_data_dir / "web_inbox").resolve()
    def _resolve_requested_camera_id(raw_id: Any) -> Optional[str]:
        configured = database.list_cameras()
        if not configured:
            return "0"
        requested = str(raw_id or "").strip()
        if not requested:
            return str(configured[0]["id"])
        for cam in configured:
            camera_id = str(cam["id"])
            if requested in {camera_id, str(cam.get("name", "")).strip(), f"cam-{camera_id}"}:
                return camera_id
        return None

    _web_snap_lock = threading.Lock()
    _web_snap_seq = 0
    _web_snap_last_by_key: Dict[str, float] = {}

    def _encode_web_snapshot_jpeg(frame: Any, result: Dict[str, Any], raw_jpeg: Optional[bytes] = None) -> Optional[bytes]:
        if frame is not None:
            try:
                import cv2  # type: ignore

                h, w = frame.shape[:2]
                out_img = frame
                box = result.get("box")
                if isinstance(box, dict) and all(k in box for k in ("x", "y", "w", "h")):
                    bx = int(box["x"])
                    by = int(box["y"])
                    bw = max(1, int(box["w"]))
                    bh = max(1, int(box["h"]))
                    mx = int(bw * 0.45)
                    my = int(bh * 0.45)
                    x1 = max(0, bx - mx)
                    y1 = max(0, by - my)
                    x2 = min(w, bx + bw + mx)
                    y2 = min(h, by + bh + my)
                    crop = frame[y1:y2, x1:x2]
                    if crop.size > 0:
                        out_img = cv2.resize(crop, (256, 256), interpolation=cv2.INTER_AREA)
                elif w > 640:
                    new_h = max(1, int(round(h * (640.0 / float(w)))))
                    out_img = cv2.resize(frame, (640, new_h), interpolation=cv2.INTER_AREA)
                ok_enc, buf = cv2.imencode(".jpg", out_img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
                if ok_enc:
                    return buf.tobytes()
            except Exception:
                pass
        if raw_jpeg:
            return raw_jpeg
        return None

    def _publish_web_snapshot_to_desktop(
        frame: Any,
        result: Dict[str, Any],
        camera_id: str,
        *,
        manual: bool = False,
        raw_jpeg: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        """
        Сохраняет фото-снимок с веб-портала в `desktop_data/journal_photos/` и отправляет
        событие в `desktop_data/web_inbox/`, чтобы Cerberus.exe мгновенно показал фото в журнале.
        """
        nonlocal _web_snap_seq
        status_raw = str(result.get("status", "")).strip().lower()
        matched = bool(result.get("matched")) or status_raw == "matched"
        is_unknown = status_raw == "unknown"

        if not manual and not matched and not is_unknown:
            return {"synced_to_desktop": False, "snapshot_url": ""}

        person_name = str(result.get("name") or "").strip() if matched else (
            "Неизвестный посетитель" if is_unknown else "Снимок с веб-портала"
        )
        dedup_key = f"{camera_id}|{person_name.lower()}|{status_raw}"
        now_ts = time.time()
        with _web_snap_lock:
            last_ts = _web_snap_last_by_key.get(dedup_key, 0.0)
            if not manual and (now_ts - last_ts < 6.0):
                return {"synced_to_desktop": False, "snapshot_url": ""}
            _web_snap_last_by_key[dedup_key] = now_ts
            _web_snap_seq += 1
            seq = _web_snap_seq

        jpeg_data = _encode_web_snapshot_jpeg(frame, result, raw_jpeg=raw_jpeg)
        if not jpeg_data:
            return {"synced_to_desktop": False, "snapshot_url": ""}

        try:
            journal_photos_dir.mkdir(parents=True, exist_ok=True)
            web_inbox_dir.mkdir(parents=True, exist_ok=True)
            ts_ms = int(now_ts * 1000)
            snap_name = f"web_{ts_ms}_{seq}.jpg"
            snap_path = journal_photos_dir / snap_name
            tmp_snap = journal_photos_dir / f".{snap_name}.tmp"
            tmp_snap.write_bytes(jpeg_data)
            os.replace(tmp_snap, snap_path)

            conf_raw = float(result.get("confidence", 0.0) or 0.0)
            conf_pct = int(round(conf_raw * 100.0)) if conf_raw <= 1.0 else int(round(conf_raw))
            conf_pct = max(0, min(100, conf_pct))
            att_info = result.get("attendance") if isinstance(result.get("attendance"), dict) else {}
            group_name = str(att_info.get("group") or ("Гость" if is_unknown else "Веб-портал")).strip()
            entry_status = "Зашёл" if matched else ("Неизвестный" if is_unknown else "Снимок с сайта")
            now_dt = datetime.now()

            evt_payload = {
                "type": "journal_snapshot",
                "source": "web_portal",
                "name": person_name,
                "group": group_name,
                "status": entry_status,
                "confidence_pct": conf_pct,
                "latency_ms": int(round(float(result.get("latency_ms", 0) or 0))),
                "camera_id": str(camera_id or "Веб-портал").strip(),
                "photo_path": str(snap_path),
                "date": now_dt.strftime("%Y-%m-%d"),
                "time": now_dt.strftime("%H:%M:%S"),
            }
            evt_path = web_inbox_dir / f"evt_{ts_ms}_{seq}.json"
            tmp_evt = web_inbox_dir / f".evt_{ts_ms}_{seq}.json.tmp"
            tmp_evt.write_text(json.dumps(evt_payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_evt, evt_path)

            snap_url = f"/api/camera/snapshot/{snap_name}"
            if (
                ml_service.recent_camera_events
                and isinstance(ml_service.recent_camera_events[0], dict)
                and (matched or is_unknown)
            ):
                ml_service.recent_camera_events[0]["snapshot_url"] = snap_url
                ml_service.recent_camera_events[0]["synced_to_desktop"] = True
            elif manual:
                ml_service.recent_camera_events.insert(
                    0,
                    {
                        "matched": matched,
                        "name": person_name,
                        "status": entry_status,
                        "confidence": conf_pct / 100.0,
                        "camera_id": str(camera_id or "Веб-портал").strip(),
                        "time": f"{now_dt.strftime('%Y-%m-%d')} {now_dt.strftime('%H:%M:%S')}",
                        "snapshot_url": snap_url,
                        "synced_to_desktop": True,
                    },
                )
                del ml_service.recent_camera_events[30:]
            return {"synced_to_desktop": True, "snapshot_url": snap_url, "snapshot_path": str(snap_path)}
        except Exception as exc:
            logger.warning("Не удалось отправить фото-снимок в Cerberus.exe: %s", exc)
            return {"synced_to_desktop": False, "snapshot_url": ""}

    @app.post("/api/camera/recognize")
    @require_auth(permission="camera:recognize")
    def api_camera_recognize():
        frame = _extract_frame_from_request()
        if frame is None:
            return jsonify({"error": "Не передано изображение (`image` или `image_base64`)"}), 400
        payload = request.get_json(silent=True) or {}
        camera_id = _resolve_requested_camera_id(request.form.get("camera_id") or payload.get("camera_id"))
        if camera_id is None:
            return jsonify({"error": "Камера не найдена."}), 404
        with_extras = str(request.form.get("with_extras") or payload.get("with_extras") or "false").lower() in {
            "1",
            "true",
            "yes",
        }
        manual = str(request.form.get("manual") or payload.get("manual") or "false").lower() in {
            "1",
            "true",
            "yes",
        }
        result = ml_service.recognize_frame(frame, camera_id=camera_id, with_extras=with_extras)
        if result.get("status") != "rate_limited":
            sync_info = _publish_web_snapshot_to_desktop(frame, result, camera_id, manual=manual)
            result["synced_to_desktop"] = bool(sync_info["synced_to_desktop"])
            if sync_info["snapshot_url"]:
                result["snapshot_url"] = sync_info["snapshot_url"]
        status_code = 429 if result.get("status") == "rate_limited" else 200
        return jsonify(result), status_code

    class _ServerCameraBridge:
        """
        Отдаёт сайту плавный HD-видеопоток камеры (~25-30 FPS, 1280x720) без браузерного getUserMedia:
          1) Приоритет 1: если камера запущена в Cerberus.exe, читает свежий HD JPEG из live_bridge.
          2) Приоритет 2: если Cerberus.exe не держит камеру, открывает выбранную камеру из реестра
             напрямую через серверный OpenCV (работает по HTTP на любых устройствах в Wi-Fi!).
        """

        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._running = False
            self._stop_requested = threading.Event()
            self._thread: Optional[threading.Thread] = None
            self._capture: Any = None
            self._latest_jpeg: Optional[bytes] = None
            self._latest_ts: float = 0.0
            self._frame_seq: int = 0
            self._frame_width: int = 1280
            self._frame_height: int = 720
            self._camera_label: str = ""
            self._camera_source: str = "0"
            self._last_error: str = ""

        def read_desktop_meta(self, requested_id: str = "0") -> Optional[Dict[str, Any]]:
            frame_path, meta_path = _desktop_live_paths(requested_id)
            try:
                if not meta_path.exists():
                    return None
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict) or str(meta.get("camera_id", requested_id)) != str(requested_id):
                    return None
                age = time.time() - float(meta.get("updated_at", 0.0))
                if meta.get("active") and age < 5.0 and frame_path.exists():
                    meta["age_sec"] = round(max(0.0, age), 2)
                    return meta
            except Exception:
                pass
            return None

        def get_state(self, requested_id: str = "0") -> Dict[str, Any]:
            configured = database.list_cameras()
            frame_path, _ = _desktop_live_paths(requested_id)
            desktop = self.read_desktop_meta(requested_id)
            if desktop is not None:
                return {
                    "active": True,
                    "source": "desktop_app",
                    "camera_id": str(requested_id),
                    "camera_index": desktop.get("camera_index", 0),
                    "camera_label": desktop.get("camera_label") or "Камера Cerberus.exe",
                    "frame_width": int(desktop.get("frame_width", 1280) or 1280),
                    "frame_height": int(desktop.get("frame_height", 720) or 720),
                    "faces": int(desktop.get("faces", 0)),
                    "matched_name": str(desktop.get("matched_name", "")),
                    "matched_action": str(desktop.get("matched_action", "")),
                    "confidence_pct": int(desktop.get("confidence_pct", 0)),
                    "latency_ms": int(desktop.get("latency_ms", 0)),
                    "has_frame": frame_path.exists(),
                    "configured_cameras": configured,
                }
            with self._lock:
                thread_active = self._thread is not None and self._thread.is_alive()
                srv_active = self._running or thread_active
                has_jpeg = self._latest_jpeg is not None and (time.time() - self._latest_ts < 5.0)
                lbl = self._camera_label or "Серверная камера"
                err = self._last_error
                fw = self._frame_width
                fh = self._frame_height
            return {
                "active": srv_active,
                "source": "server_opencv" if srv_active else "idle",
                "camera_index": self._camera_source,
                "camera_label": lbl if srv_active else "",
                "frame_width": fw if srv_active else 0,
                "frame_height": fh if srv_active else 0,
                "faces": 0,
                "matched_name": "",
                "matched_action": "",
                "confidence_pct": 0,
                "latency_ms": 0,
                "has_frame": has_jpeg,
                "last_error": err,
                "configured_cameras": configured,
            }

        def get_latest_jpeg(self, requested_id: str = "0") -> Optional[bytes]:
            jpeg_bytes, _, _ = self.get_latest_jpeg_with_etag("", requested_id)
            return jpeg_bytes

        def get_latest_jpeg_with_etag(self, client_etag: str = "", requested_id: str = "0") -> tuple[Optional[bytes], str, bool]:
            """
            Возвращает `(jpeg_bytes, etag, not_modified)`.
            Если кадр не менялся с прошлого запроса (`If-None-Match == etag`),
            возвращает `(None, etag, True)` без повторного чтения и передачи байтов!
            """
            clean_client = str(client_etag or "").strip()
            frame_path, _ = _desktop_live_paths(requested_id)
            if self.read_desktop_meta(requested_id) is not None:
                try:
                    st = frame_path.stat()
                    etag = f'"{st.st_mtime_ns}-{st.st_size}"'
                    if clean_client and clean_client == etag:
                        return None, etag, True
                    return frame_path.read_bytes(), etag, False
                except Exception:
                    return None, "", False
            with self._lock:
                if self._latest_jpeg and (time.time() - self._latest_ts < 6.0):
                    etag = f'"srv-{self._frame_seq}"'
                    if clean_client and clean_client == etag:
                        return None, etag, True
                    return self._latest_jpeg, etag, False
            return None, "", False

        def _resolve_allowed_camera(self, requested_id: str) -> tuple[str, str]:
            """
            Выбирает камеру СТРОГО из реестра камер, настроенных администратором в Cerberus.exe
            (защита от произвольных путей/URL из браузера).
            """
            configured = database.list_cameras()
            req = str(requested_id or "").strip()
            for cam in configured:
                if req and (
                    str(cam.get("id")) == req
                    or str(cam.get("name", "")).strip() == req
                    or f"cam-{cam.get('id')}" == req
                ):
                    src = str(cam.get("source", "0")).strip() or "0"
                    lbl = f"{cam.get('name', 'Камера')} ({cam.get('zone', 'Проходная')})"
                    return src, lbl
            if configured:
                return "", ""
            return "0", "Камера #0"

        def start(self, requested_id: str = "") -> Dict[str, Any]:
            # Если Cerberus.exe уже транслирует камеру — подключаемся к его потоку, не ломая DirectShow!
            desktop = self.read_desktop_meta(requested_id)
            if desktop is not None:
                return {
                    "ok": True,
                    "active": True,
                    "source": "desktop_app",
                    "camera_label": desktop.get("camera_label") or "Камера Cerberus.exe",
                    "message": "Подключено к живому HD-потоку из приложения Cerberus.exe",
                }

            src, lbl = self._resolve_allowed_camera(requested_id)
            if not src:
                return {"ok": False, "active": False, "source": "unavailable", "message": "Камера не найдена в Control Plane."}
            if not self.stop():
                return {
                    "ok": False,
                    "active": False,
                    "source": "stopping",
                    "message": "Предыдущая сессия камеры ещё завершает чтение. Повторите запуск через несколько секунд.",
                }

            try:
                import cv2  # type: ignore
            except Exception:
                return {
                    "ok": False,
                    "active": False,
                    "source": "unavailable",
                    "message": "Запустите камеру в приложении Cerberus.exe — поток появится здесь автоматически.",
                }

            src_arg: Any = int(src) if src.isdigit() else src
            backend = cv2.CAP_DSHOW if (os.name == "nt" and isinstance(src_arg, int)) else cv2.CAP_ANY
            cap = cv2.VideoCapture(src_arg, backend)
            if not cap.isOpened():
                cap = cv2.VideoCapture(src_arg)
            if not cap.isOpened():
                with self._lock:
                    self._last_error = f"Камера «{lbl}» сейчас неактивна на сервере."
                return {
                    "ok": False,
                    "active": False,
                    "source": "unavailable",
                    "message": f"Камера «{lbl}» не запущена. Включите её в Cerberus.exe — видеопоток появится здесь автоматически.",
                }

            camera_count = max(1, len(database.list_cameras()))
            target_w, target_h = (1280, 720) if camera_count <= 4 else ((960, 540) if camera_count <= 12 else (640, 360))
            target_fps = 10 if camera_count <= 4 else (6 if camera_count <= 12 else 4)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, target_w)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, target_h)
            cap.set(cv2.CAP_PROP_FPS, target_fps)
            if hasattr(cv2, "CAP_PROP_BUFFERSIZE"):
                try:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                except Exception:
                    pass
            actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1280)
            actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 720)

            with self._lock:
                self._stop_requested.clear()
                self._running = True
                self._camera_source = src
                self._camera_label = lbl
                self._frame_width = actual_w
                self._frame_height = actual_h
                self._last_error = ""

            def _capture_loop() -> None:
                try:
                    while True:
                        with self._lock:
                            if not self._running or self._stop_requested.is_set():
                                break
                        # Если админ запустил камеру в Cerberus.exe — уступаем устройство ему
                        if self.read_desktop_meta(requested_id) is not None:
                            break
                        with self._lock:
                            if not self._running:
                                break
                            ok, frame = cap.read()
                        if self._stop_requested.is_set():
                            break
                        if not ok or frame is None:
                            time.sleep(0.03)
                            continue
                        ok_enc, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
                        if ok_enc:
                            with self._lock:
                                self._latest_jpeg = buf.tobytes()
                                self._latest_ts = time.time()
                                self._frame_seq += 1
                                self._frame_height, self._frame_width = frame.shape[:2]
                        time.sleep(0.03)
                finally:
                    with self._lock:
                        try:
                            cap.release()
                        except Exception:
                            pass
                        # An older capture session must never clear the state
                        # of a newer session started after stop/restart.
                        if self._capture is cap:
                            self._capture = None
                            self._running = False

            t = threading.Thread(target=_capture_loop, daemon=True)
            with self._lock:
                self._capture = cap
                self._thread = t
                self._running = True
            t.start()
            return {
                "ok": True,
                "active": True,
                "source": "server_opencv",
                "camera_label": lbl,
                "message": f"Запущен серверный HD-видеопоток: {lbl}",
            }

        def stop(self) -> bool:
            # The capture loop holds this lock only while calling cap.read().
            # Bound the wait and never start a replacement session while the
            # previous thread may still own the old capture.
            self._stop_requested.set()
            acquired = self._lock.acquire(timeout=1.0)
            if not acquired:
                # Do not publish an idle state while the worker still owns the
                # capture lock. The event asks it to exit as soon as read() returns.
                t = self._thread
                if t is not None and t.is_alive() and t is not threading.current_thread():
                    t.join(timeout=5.0)
                stopped = t is None or not t.is_alive()
                if stopped:
                    with self._lock:
                        if self._thread is t:
                            self._thread = None
                            self._running = False
                return stopped
            try:
                self._running = False
                t = self._thread
                cap = self._capture
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    self._capture = None
            finally:
                self._lock.release()
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=5.0)
            stopped = t is None or not t.is_alive()
            if stopped:
                with self._lock:
                    if self._thread is t:
                        self._thread = None
            return stopped

    _camera_bridges: Dict[str, _ServerCameraBridge] = {}
    _camera_bridges_lock = threading.Lock()

    def _camera_bridge_for(camera_id: str) -> _ServerCameraBridge:
        key = str(camera_id or "0").strip() or "0"
        with _camera_bridges_lock:
            bridge = _camera_bridges.get(key)
            if bridge is None:
                bridge = _ServerCameraBridge()
                _camera_bridges[key] = bridge
            return bridge

    @app.get("/api/camera/live-state")
    @require_auth(permission="camera:view")
    def api_camera_live_state():
        camera_id = _resolve_requested_camera_id(request.args.get("camera_id"))
        if camera_id is None:
            return jsonify({"error": "Камера не найдена."}), 404
        return jsonify(_camera_bridge_for(camera_id).get_state(camera_id))

    @app.get("/api/camera/live-frame")
    @require_auth(permission="camera:view")
    def api_camera_live_frame():
        camera_id = _resolve_requested_camera_id(request.args.get("camera_id"))
        if camera_id is None:
            return jsonify({"error": "Камера не найдена."}), 404
        client_etag = request.headers.get("If-None-Match", "")
        jpeg_bytes, etag, not_modified = _camera_bridge_for(camera_id).get_latest_jpeg_with_etag(client_etag, camera_id)
        if not_modified:
            return Response(
                b"",
                status=304,
                headers={
                    "ETag": etag,
                    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                },
            )
        if not jpeg_bytes:
            return Response(b"", status=204)
        return Response(
            jpeg_bytes,
            mimetype="image/jpeg",
            headers={
                "ETag": etag,
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            },
        )

    @app.get("/api/camera/snapshot/<path:filename>")
    @require_auth(permission="camera:view")
    def api_camera_snapshot_file(filename: str):
        clean_name = Path(filename).name
        if not clean_name or clean_name != filename or Path(clean_name).suffix.lower() not in {".jpg", ".jpeg", ".png"}:
            return jsonify({"error": "Некорректное имя файла снимка"}), 400
        try:
            candidate = (journal_photos_dir / clean_name).resolve()
            candidate.relative_to(journal_photos_dir)
        except Exception:
            return jsonify({"error": "Доступ к файлу запрещён"}), 403
        if not candidate.is_file():
            return jsonify({"error": "Снимок не найден"}), 404
        mime, _ = mimetypes.guess_type(str(candidate))
        resp = send_file(candidate, mimetype=mime or "image/jpeg")
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp

    @app.post("/api/camera/server-start")
    @require_auth(permission="camera:recognize")
    def api_camera_server_start():
        payload = request.get_json(silent=True) or {}
        cam_id = _resolve_requested_camera_id(payload.get("camera_id"))
        if cam_id is None:
            return jsonify({"ok": False, "active": False, "message": "Камера не найдена."}), 404
        return jsonify(_camera_bridge_for(cam_id).start(cam_id))

    @app.post("/api/camera/server-stop")
    @require_auth(permission="camera:recognize")
    def api_camera_server_stop():
        payload = request.get_json(silent=True) or {}
        cam_id = _resolve_requested_camera_id(payload.get("camera_id"))
        if cam_id is None:
            return jsonify({"error": "Камера не найдена."}), 404
        bridge = _camera_bridge_for(cam_id)
        stopped = bridge.stop()
        state = bridge.get_state(cam_id)
        if not stopped:
            return jsonify({
                "ok": False,
                "state": state,
                "message": "Камера ещё завершает чтение. Повторите остановку позже.",
            }), 409
        return jsonify({"ok": True, "state": state})

    @app.post("/api/camera/server-snap")
    @require_auth(permission="camera:recognize")
    def api_camera_server_snap():
        payload = request.get_json(silent=True) or {}
        cam_id = _resolve_requested_camera_id(payload.get("camera_id"))
        if cam_id is None:
            return jsonify({"error": "Камера не найдена."}), 404
        bridge = _camera_bridge_for(cam_id)
        jpeg_bytes = bridge.get_latest_jpeg(cam_id)
        if not jpeg_bytes:
            return jsonify({"status": "no_frame", "error": "Нет активного кадра камеры"}), 200
        from .ml_service import decode_image_bytes

        frame = decode_image_bytes(jpeg_bytes)
        state = bridge.get_state(cam_id)
        if frame is not None:
            result = ml_service.recognize_frame(frame, camera_id=cam_id, with_extras=True)
        else:
            result = {"status": "snapshot_saved", "matched": False, "camera_id": cam_id}
        # Всегда отправляем снимок в Cerberus.exe, чтобы фото с веб-портала появлялось в журнале приложения!
        sync_info = _publish_web_snapshot_to_desktop(frame, result, cam_id, manual=True, raw_jpeg=jpeg_bytes)
        result["synced_to_desktop"] = bool(sync_info["synced_to_desktop"])
        if sync_info["snapshot_url"]:
            result["snapshot_url"] = sync_info["snapshot_url"]
        return jsonify(result), 200

    @app.get("/api/camera/log")
    @require_auth(permission="camera:view")
    def api_camera_log():
        events = list(ml_service.recent_camera_events)
        # Дополняем событиями, записанными в общую БД из настольного Cerberus.exe
        if len(events) < 20:
            att_rows = database.list_attendance(limit=20)
            for row in att_rows:
                name = str(row.get("name", "")).strip()
                is_unknown = "неизвестн" in name.lower() or str(row.get("status", "")).lower() == "неизвестный"
                conf_val = float(row.get("confidence", 0.0) or 0.0)
                if conf_val > 1.0:
                    conf_val = conf_val / 100.0
                events.append(
                    {
                        "matched": not is_unknown,
                        "name": name or "Неизвестное лицо",
                        "status": str(row.get("status", "Присутствует")),
                        "confidence": conf_val,
                        "camera_id": str(row.get("camera_id") or "Cerberus.exe"),
                        "time": f"{row.get('date', '')} {row.get('check_in', '')}".strip(),
                    }
                )
        return jsonify({"events": events[:25]})

    @app.get("/api/cameras")
    @app.get("/api/cameras/grid")
    @require_auth(permission="camera:view")
    def api_cameras_grid():
        grid = ml_service.get_cameras_grid()
        configured = database.list_cameras()
        allowed_ids = {str(cam["id"]) for cam in configured} if configured else {"0"}
        with _camera_bridges_lock:
            stale_ids = [key for key in _camera_bridges if key not in allowed_ids]
            stale_bridges = [_camera_bridges.pop(key) for key in stale_ids]
        for stale_bridge in stale_bridges:
            stale_bridge.stop()
        live_streams = {
            str(cam["id"]): _camera_bridge_for(str(cam["id"])).get_state(str(cam["id"]))
            for cam in configured
        }
        live = next(iter(live_streams.values()), _camera_bridge_for("0").get_state("0"))
        return jsonify({**grid, "configured_cameras": configured, "live_stream": live, "live_streams": live_streams})

    @app.post("/api/cameras")
    @app.put("/api/cameras/<int:camera_id>")
    @app.delete("/api/cameras/<int:camera_id>")
    @require_auth()
    def api_cameras_mutate_blocked(camera_id: int = 0):
        return _control_plane_forbidden()

    @app.post("/api/cameras/heartbeat")
    @require_auth(permission="camera:view")
    def api_camera_heartbeat():
        payload = request.get_json(silent=True) or {}
        cam_id = _resolve_requested_camera_id(payload.get("camera_id"))
        if cam_id is None:
            return jsonify({"error": "Камера не найдена."}), 404
        ml_service.health.heartbeat(cam_id)
        return jsonify({"ok": True, "camera_id": cam_id})

    @app.get("/api/permissions/public")
    def api_permissions_public():
        return jsonify({"permissions": database.list_permissions()})

    @app.route("/api/permissions", methods=["GET"])
    @app.route("/api/roles", methods=["GET", "POST"])
    @app.route("/api/roles/<string:role_name>", methods=["PUT", "DELETE"])
    def api_roles_control_plane_only(role_name: str = ""):
        return _control_plane_forbidden()

    @app.get("/api/reid/map")
    @require_auth(permission="camera:view")
    def api_reid_map():
        return jsonify(ml_service.get_reid_map())

    # ------------------------------------------------------------------
    # 4. ЖУРНАЛ ПОСЕЩЕНИЙ — область видимости определяется разрешениями RBAC
    # ------------------------------------------------------------------
    @app.get("/api/attendance")
    @require_auth()
    def api_attendance_list():
        user = g.current_user
        permissions = set(user.get("permissions") or [])
        can_read_all = "attendance:read_all" in permissions
        can_read_self = "attendance:read_self" in permissions
        if not (can_read_all or can_read_self):
            return jsonify({"error": "Недостаточно прав для чтения журнала посещений."}), 403
        exact_name = None if can_read_all else (
            user.get("linked_person_name") or user.get("full_name") or "__none__"
        )
        rows = database.list_attendance(
            event_date=request.args.get("date") or None,
            date_from=request.args.get("date_from") or None,
            date_to=request.args.get("date_to") or None,
            search=None if exact_name else (request.args.get("search") or None),
            group_name=None if exact_name else (request.args.get("group") or None),
            status=request.args.get("status") or None,
            exact_person_name=exact_name,
            limit=int(request.args.get("limit", 500)),
        )
        return jsonify({"items": rows, "total": len(rows), "self_scoped": bool(exact_name)})

    @app.post("/api/attendance/<int:attendance_id>/checkout")
    @require_auth(permission="attendance:checkout")
    def api_attendance_checkout(attendance_id: int):
        updated = database.mark_checkout(attendance_id)
        if updated is None:
            return jsonify({"error": "Запись посещения не найдена"}), 404
        return jsonify({"item": updated})

    @app.post("/api/attendance/bulk-delete")
    @require_auth()
    def api_attendance_bulk_delete():
        return _control_plane_forbidden()

    @app.get("/api/attendance/export")
    @require_auth(permission="attendance:export")
    def api_attendance_export():
        fmt = request.args.get("format", "csv").strip().lower()
        permissions = set(g.current_user.get("permissions") or [])
        if "attendance:read_all" not in permissions and "attendance:read_self" not in permissions:
            return jsonify({"error": "Недостаточно прав для экспорта журнала посещений."}), 403
        exact_name = None if "attendance:read_all" in permissions else (
            g.current_user.get("linked_person_name") or g.current_user.get("full_name") or "__none__"
        )
        rows = database.list_attendance(
            event_date=request.args.get("date") or None,
            date_from=request.args.get("date_from") or None,
            date_to=request.args.get("date_to") or None,
            search=None if exact_name else (request.args.get("search") or None),
            group_name=None if exact_name else (request.args.get("group") or None),
            status=request.args.get("status") or None,
            exact_person_name=exact_name,
            limit=5000,
        )
        headers = ["Дата", "ФИО", "Группа", "Вход", "Выход", "Статус", "Камера", "Уверенность"]
        table = [
            [r["date"], r["name"], r["group"], r["check_in"], r["check_out"], r["status"], r["camera_id"], r["confidence"]]
            for r in rows
        ]
        if fmt == "pdf":
            html_doc = build_printable_html_report("Журнал посещений Cerberus", headers, table)
            return Response(html_doc, mimetype="text/html; charset=utf-8")
        excel_mode = fmt in {"excel", "xlsx"}
        raw = build_csv_bytes(headers, table, excel_bom=excel_mode)
        filename = "attendance_excel.csv" if excel_mode else "attendance.csv"
        return Response(
            raw,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    # ------------------------------------------------------------------
    # 5. БАЗА ЛЮДЕЙ (на сайте — ТОЛЬКО чтение для Охранника/Начальника;
    #    добавление/удаление биометрии — строго локально в Cerberus.exe!)
    # ------------------------------------------------------------------
    @app.get("/api/people")
    @require_auth(permission="people:read")
    def api_people_list():
        active_param = request.args.get("active")
        active_filter = None
        if active_param in {"true", "1"}:
            active_filter = True
        elif active_param in {"false", "0"}:
            active_filter = False
        items = database.list_people(
            group_name=request.args.get("group") or None,
            active=active_filter,
            search=request.args.get("search") or None,
        )
        for item in items:
            raw_p = str(item.get("photo_path") or "").strip()
            has_valid_photo = False
            if raw_p:
                try:
                    cand = Path(raw_p).resolve()
                    cand.relative_to(desktop_data_dir)
                    has_valid_photo = cand.is_file()
                except Exception:
                    has_valid_photo = False
            item["has_photo"] = has_valid_photo
            item["photo_url"] = f"/api/people/{item['id']}/photo" if has_valid_photo else ""
        return jsonify({"items": items, "total": len(items), "read_only_web": True})

    @app.get("/api/people/<int:person_id>/photo")
    @require_auth(permission="people:read")
    def api_person_photo(person_id: int):
        person = next((p for p in database.list_people() if int(p["id"]) == int(person_id)), None)
        if person is None:
            return jsonify({"error": "Сотрудник не найден"}), 404
        raw_p = str(person.get("photo_path") or "").strip()
        if not raw_p:
            return jsonify({"error": "Фото отсутствует"}), 404
        try:
            cand = Path(raw_p).resolve()
            cand.relative_to(desktop_data_dir)
        except Exception:
            return jsonify({"error": "Доступ к файлу запрещён"}), 403
        if not cand.is_file():
            return jsonify({"error": "Файл фото не найден"}), 404
        mime, _ = mimetypes.guess_type(str(cand))
        resp = send_file(cand, mimetype=mime or "image/jpeg")
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp

    @app.post("/api/people")
    @app.put("/api/people/<int:person_id>")
    @app.delete("/api/people/<int:person_id>")
    @app.post("/api/guests")
    @require_auth()
    def api_people_mutate_blocked(person_id: int = 0):
        return _control_plane_forbidden()

    @app.get("/api/people/export")
    @require_auth(permission="people:read")
    def api_people_export():
        items = database.list_people()
        headers = ["ID", "Имя", "Фамилия", "Группа", "Email", "Телефон", "Активен", "Гость", "Эталонов фото"]
        rows = [
            [p["id"], p["first_name"], p["last_name"], p["group_name"], p["email"], p["phone"], p["active"], p["is_guest"], p["reference_count"]]
            for p in items
        ]
        raw = build_csv_bytes(headers, rows, excel_bom=True)
        return Response(
            raw,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=people_export.csv"},
        )

    @app.get("/api/people/export-mysql")
    @require_auth()
    def api_people_export_mysql():
        return _control_plane_forbidden()

    # ------------------------------------------------------------------
    # 6. АНАЛИТИКА И ОТЧЁТЫ — доступ проверяется по RBAC-разрешениям
    # ------------------------------------------------------------------
    @app.get("/api/analytics")
    @require_auth(permission="analytics:read")
    def api_analytics():
        people = database.list_people()
        rows = database.list_attendance(limit=5000)
        analytics = compute_analytics_payload(
            people,
            rows,
            work_start_hour=cfg.work_start_hour,
            work_start_minute=cfg.work_start_minute,
        )
        analytics["spatial_reid"] = ml_service.get_reid_map()
        return jsonify(analytics)

    @app.get("/api/reports")
    @require_auth(permission="reports:read")
    def api_reports_list():
        return jsonify({"items": database.list_reports()})

    @app.post("/api/reports/generate")
    @require_auth(permission="reports:generate")
    def api_reports_generate():
        payload = request.get_json(silent=True) or {}
        date_from = str(payload.get("date_from") or (date.today() - timedelta(days=7)).isoformat())
        date_to = str(payload.get("date_to") or date.today().isoformat())
        report_type = str(payload.get("report_type") or "summary")
        group_name = str(payload.get("group") or "Все группы")
        status_filter = payload.get("status") or None

        rows = database.list_attendance(
            date_from=date_from,
            date_to=date_to,
            group_name=group_name,
            status=status_filter,
            limit=5000,
        )
        late_count = sum(1 for r in rows if r.get("status") == "Опоздал")
        total_people = max(1, len(database.list_people(group_name=group_name, active=True)))
        unique_names = len({r["name"] for r in rows})
        attendance_pct = min(100.0, round((unique_names / total_people) * 100.0, 1))
        title = str(payload.get("title") or f"Отчёт ({report_type}) {date_from} — {date_to}")

        report = database.save_report(
            title=title,
            report_type=report_type,
            date_from=date_from,
            date_to=date_to,
            group_name=group_name,
            rows=rows,
            attendance_pct=attendance_pct,
            late_count=late_count,
        )
        database.log_admin_action(g.current_user["email"], f"Сформировал отчёт: {title}", "bi-file-earmark-bar-graph", "primary")
        return jsonify({"report": report}), 201

    @app.get("/api/reports/<int:report_id>/download")
    @require_auth(permission="reports:read")
    def api_reports_download(report_id: int):
        report = database.get_report(report_id)
        if report is None:
            return jsonify({"error": "Отчёт не найден"}), 404
        fmt = request.args.get("format", "csv").strip().lower()
        headers = ["Дата", "ФИО", "Группа", "Вход", "Выход", "Статус", "Камера"]
        table = [
            [r["date"], r["name"], r["group"], r["check_in"], r["check_out"], r["status"], r["camera_id"]]
            for r in report["rows"]
        ]
        if fmt == "pdf":
            return Response(build_printable_html_report(report["title"], headers, table), mimetype="text/html; charset=utf-8")
        excel_mode = fmt in {"excel", "xlsx"}
        raw = build_csv_bytes(headers, table, excel_bom=excel_mode)
        return Response(
            raw,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename=report_{report_id}.csv"},
        )

    # ------------------------------------------------------------------
    # 7. УВЕДОМЛЕНИЯ (чтение для Начальника/Охранника; изменение шаблонов — только Control Plane)
    # ------------------------------------------------------------------
    @app.get("/api/notifications")
    @require_auth(permission="notifications:read")
    def api_notifications_list():
        items = database.list_notifications(
            notif_type=request.args.get("type", "all"),
            search=request.args.get("search", ""),
        )
        unread = sum(1 for n in items if not n["read"])
        return jsonify({"items": items, "unread": unread})

    @app.post("/api/notifications/read-all")
    @require_auth(permission="notifications:read")
    def api_notifications_read_all():
        updated = database.mark_all_notifications_read()
        return jsonify({"marked_read": updated})

    @app.delete("/api/notifications")
    @app.put("/api/notifications/templates")
    @require_auth()
    def api_notifications_admin_blocked():
        return _control_plane_forbidden()

    @app.get("/api/notifications/templates")
    @require_auth(permission="notifications:read")
    def api_notifications_templates_get():
        return jsonify({"templates": database.get_all_settings().get("notification_templates", {})})

    # ------------------------------------------------------------------
    # 7.5 РАСПИСАНИЕ ПО ДНЯМ НЕДЕЛИ И ГРУППАМ (`schedule.html`)
    # ------------------------------------------------------------------
    def _build_schedules_response(user: Dict[str, Any]) -> Dict[str, Any]:
        items = database.list_schedules()
        unconfigured = [it["group_name"] for it in items if it.get("needs_setup")]
        presets = [
            {
                "name": name,
                "description": str(tpl.get("description", "")),
                "category": str(tpl.get("category", "employee")),
                "days": tpl["days"],
            }
            for name, tpl in DEFAULT_CATEGORY_SCHEDULES.items()
        ]
        return {
            "items": items,
            "unconfigured_groups": unconfigured,
            "unconfigured_count": len(unconfigured),
            "weekdays": serialize_weekdays_meta(),
            "presets": presets,
            "can_edit": "schedule:write" in set(user.get("permissions") or []),
        }

    @app.get("/api/schedules")
    @require_auth(permission="schedule:read")
    def api_schedules_list():
        return jsonify(_build_schedules_response(g.current_user))

    @app.post("/api/schedules/save")
    @require_auth(permission="schedule:write")
    def api_schedules_save():
        payload = request.get_json(silent=True) or {}
        group_name = str(payload.get("group_name") or "").strip()
        if not group_name:
            return jsonify({"error": "Укажите название группы (например, «10 класс»)."}), 400
        days = payload.get("days")
        if not isinstance(days, dict):
            return jsonify({"error": "Передайте расписание по дням недели (days)."}), 400
        try:
            saved = database.upsert_schedule(
                group_name,
                days,
                category=payload.get("category"),
                description=payload.get("description"),
                grace_minutes=int(payload.get("grace_minutes", 0) or 0),
                configured=bool(payload.get("configured", True)),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        database.log_admin_action(
            g.current_user["email"],
            f"Обновил(а) расписание группы «{saved['group_name']}»",
            "bi-calendar-week-fill",
            "primary",
        )
        resp = _build_schedules_response(g.current_user)
        resp["item"] = saved
        return jsonify(resp)

    @app.put("/api/schedules/<path:group_name>")
    @require_auth(permission="schedule:write")
    def api_schedules_update(group_name: str):
        payload = request.get_json(silent=True) or {}
        days = payload.get("days")
        if not isinstance(days, dict):
            return jsonify({"error": "Передайте расписание по дням недели (days)."}), 400
        try:
            saved = database.upsert_schedule(
                group_name,
                days,
                category=payload.get("category"),
                description=payload.get("description"),
                grace_minutes=int(payload.get("grace_minutes", 0) or 0),
                configured=bool(payload.get("configured", True)),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        database.log_admin_action(
            g.current_user["email"],
            f"Сохранил(а) расписание для «{saved['group_name']}»",
            "bi-calendar-check-fill",
            "success",
        )
        resp = _build_schedules_response(g.current_user)
        resp["item"] = saved
        return jsonify(resp)

    @app.post("/api/schedules/reset")
    @require_auth(permission="schedule:write")
    def api_schedules_reset():
        payload = request.get_json(silent=True) or {}
        group_name = str(payload.get("group_name") or "").strip()
        preset_name = str(payload.get("preset_name") or "Сотрудники").strip()
        if not group_name:
            return jsonify({"error": "Укажите название группы."}), 400
        try:
            saved = database.reset_schedule_from_preset(group_name, preset_name)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        database.log_admin_action(
            g.current_user["email"],
            f"Применил(а) шаблон «{preset_name}» к расписанию «{saved['group_name']}»",
            "bi-arrow-counterclockwise",
            "info",
        )
        resp = _build_schedules_response(g.current_user)
        resp["item"] = saved
        return jsonify(resp)

    @app.delete("/api/schedules/<path:group_name>")
    @require_auth(permission="schedule:write")
    def api_schedules_delete(group_name: str):
        try:
            deleted = database.delete_schedule(group_name)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not deleted:
            return jsonify({"error": "Группа не найдена"}), 404
        database.log_admin_action(
            g.current_user["email"],
            f"Удалил(а) расписание группы «{group_name}»",
            "bi-trash-fill",
            "warning",
        )
        return jsonify(_build_schedules_response(g.current_user))

    # ------------------------------------------------------------------
    # 8. АДМИНИСТРАТИВНЫЕ МАРШРУТЫ — ФИЗИЧЕСКИ ЗАБЛОКИРОВАНЫ В DATA PLANE (403)
    # ------------------------------------------------------------------
    @app.get("/api/settings")
    @require_auth(permission="camera:view")
    def api_settings_get():
        ret = load_retention_settings(retention_settings_path)
        return jsonify(
            {
                "settings": database.get_all_settings(),
                "retention": ret.to_public_dict(),
                "read_only": True,
                "control_plane_note": CONTROL_PLANE_ONLY_MESSAGE,
            }
        )

    @app.put("/api/settings")
    @app.get("/api/backup/export")
    @app.post("/api/backup/restore")
    @app.get("/api/users")
    @app.post("/api/users")
    @app.delete("/api/users/<int:user_id>")
    @app.get("/api/audit")
    @app.delete("/api/camera/log")
    @app.post("/api/emergency/purge")
    @require_auth()
    def api_control_plane_blocked(user_id: int = 0):
        return _control_plane_forbidden()

    @app.get("/api/system/about")
    @require_auth()
    def api_system_about():
        all_rows = database.list_attendance(limit=10000)
        confs = [float(r["confidence"]) for r in all_rows if r.get("confidence")]
        avg_conf_pct = round((sum(confs) / len(confs)) * 100.0, 1) if confs else 0.0
        web_mode = _web_access_mode()
        # Читаем актуальную выбранную БД из .env / окружения, чтобы переключение в Cerberus.exe отражалось сразу
        env_file = _ROOT / ".env"
        if env_file.exists():
            try:
                for line in env_file.read_text(encoding="utf-8").splitlines():
                    s = line.strip()
                    if s.startswith("DB_BACKEND="):
                        val = s.split("=", 1)[1].strip().strip('"').strip("'").lower()
                        if val in ("sqlite", "postgresql", "yandex_ydb"):
                            os.environ["DB_BACKEND"] = val
            except Exception:
                pass
        live_db = detect_db_config(cfg.sqlite_path)
        live_retention = load_retention_settings(retention_settings_path)
        payload_about: Dict[str, Any] = {
            "app_name": "Cerberus",
            "version": "5.0.0",
            "plane": "Data Plane (Web Portal)",
            "web_access_mode": web_mode,
            "ml_version": "face_recognizer 5.0",
            "db_backend": live_db.backend,
            "retention": live_retention.to_public_dict(),
            "aes_encryption": cfg.use_aes_encryption,
            "people_count": len(database.list_people()),
            "total_attendance": len(all_rows),
            "avg_confidence_pct": avg_conf_pct,
            "metrics": ml_service.get_metrics(),
        }
        if live_db.backend == "yandex_ydb":
            payload_about["ydb_name"] = "sql-base-face-id"
            payload_about["ydb_database"] = live_db.ydb_database
            payload_about["ydb_auth_configured"] = bool(live_db.ydb_sa_key_file or live_db.ydb_access_token)
            payload_about["ydb_sa_key_used"] = bool(live_db.ydb_sa_key_file)
        return jsonify(payload_about)

    @app.get("/api/metrics")
    @require_auth(permission="analytics:read")
    def api_metrics():
        return jsonify(ml_service.get_metrics())

    @app.get("/api/openapi.json")
    def api_openapi():
        return jsonify(get_openapi_spec())

    @app.get("/api/pwa/sync")
    @require_auth()
    def api_pwa_sync():
        # Offline bundle may contain face embeddings and audit material; it is not a web export API.
        return _control_plane_forbidden()

    @app.post("/api/bot/max/webhook")
    def api_max_bot_webhook():
        expected_secret = os.environ.get("MAX_BOT_TOKEN", "").strip()
        provided_secret = request.headers.get("X-Max-Bot-Token", "").strip()
        if not expected_secret or not hmac.compare_digest(provided_secret, expected_secret):
            return jsonify({"error": "Неверный или не настроенный MAX_BOT_TOKEN"}), 403
        payload = request.get_json(silent=True) or {}
        reply = ml_service.bot_router.handle_command(
            chat_id=str(payload.get("chat_id", "")),
            text=str(payload.get("text", "")),
            admin_token=str(payload.get("admin_token", "")),
        )
        return jsonify({"reply": reply})

    # ------------------------------------------------------------------
    # 9. НАДЁЖНАЯ РАЗДАЧА СТАТИКИ ФРОНТЕНДА (`css/`, `js/`, `*.html`, `manifest.json`)
    # ------------------------------------------------------------------
    @app.get("/")
    @app.get("/<path:req_path>")
    def serve_frontend(req_path: str = "index.html"):
        if req_path.startswith("api/"):
            return jsonify({"error": "API маршрут не найден"}), 404

        resolved = safe_resolve_static(cfg.frontend_dir, req_path)
        if resolved is not None:
            mime, _ = mimetypes.guess_type(str(resolved))
            resp = send_file(resolved, mimetype=mime or "application/octet-stream")
            if resolved.suffix.lower() in {".js", ".css", ".html"}:
                resp.headers["Cache-Control"] = "no-cache"
            return resp

        not_found_page = safe_resolve_static(cfg.frontend_dir, "404.html")
        if not_found_page is not None:
            return send_file(not_found_page, mimetype="text/html; charset=utf-8"), 404
        return jsonify({"error": f"Файл фронтенда '{req_path}' не найден в {cfg.frontend_dir}"}), 404

    return app
