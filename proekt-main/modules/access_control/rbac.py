"""
Матрица ролевого доступа RBAC (`modules/access_control/rbac.py`).
================================================================

Роли сотрудников на веб-портале (Data Plane — принцип наименьших привилегий):
- `manager`  (Начальник)  — дашборд, аналитика, отчёты, уведомления, свой профиль.
- `security` (Охранник)   — камеры, журнал проходов, база людей (только просмотр), уведомления, свой профиль.
- `employee` (Сотрудник)  — ТОЛЬКО свои проходы и опоздания + свой профиль (смена своего пароля).
- `staff`    (Персонал / Уборщица) — ТОЛЬКО статус «Вовремя / Опоздал(а) сегодня» + свой профиль.

Примечание: роль `admin` работает локально в C++ консоли администратора (`FaceAccess.exe`).
Если старый аккаунт имеет роль `admin` или `operator` при входе в веб-портал, его веб-права
автоматически ограничиваются уровнем Data Plane (без инфраструктурных кнопок).
"""

from __future__ import annotations

from enum import Enum
from typing import Dict, List, Set


class Role(str, Enum):
    MANAGER = "manager"
    SECURITY = "security"
    EMPLOYEE = "employee"
    STAFF = "staff"
    ADMIN_LOCAL = "admin"


ROLE_DEFINITIONS: Dict[str, Dict[str, object]] = {
    "manager": {
        "label": "Начальник",
        "description": "Аналитика, сводный дашборд, расписание групп, отчёты и уведомления",
        "landing": "index.html",
        "pages": ["dashboard", "schedule", "analytics", "reports", "notifications", "profile"],
        "permissions": {
            "dashboard:read",
            "schedule:read",
            "schedule:write",
            "analytics:read",
            "reports:read",
            "reports:generate",
            "attendance:read_all",
            "attendance:export",
            "people:read",
            "notifications:read",
            "profile:self",
        },
        "self_scoped": False,
    },
    "security": {
        "label": "Охранник",
        "description": "Камеры в реальном времени, журнал проходов, расписание и просмотр базы людей",
        "landing": "camera.html",
        "pages": ["camera", "attendance", "people", "schedule", "notifications", "profile"],
        "permissions": {
            "camera:view",
            "camera:recognize",
            "attendance:read_all",
            "attendance:checkout",
            "attendance:export",
            "people:read",
            "schedule:read",
            "notifications:read",
            "profile:self",
        },
        "self_scoped": False,
    },
    "employee": {
        "label": "Сотрудник",
        "description": "Только личная история проходов и опозданий",
        "landing": "index.html",
        "pages": ["dashboard", "attendance", "profile"],
        "permissions": {
            "dashboard:self",
            "attendance:read_self",
            "profile:self",
        },
        "self_scoped": True,
    },
    "staff": {
        "label": "Персонал",
        "description": "Минимальный экран: только статус «Вовремя / Опоздал(а)» сегодня",
        "landing": "index.html",
        "pages": ["dashboard", "profile"],
        "permissions": {
            "dashboard:self",
            "attendance:read_self",
            "profile:self",
        },
        "self_scoped": True,
    },
    # Совместимость со старыми записями admin/operator при работе на веб-портале (без админ-мутаций инфраструктуры!)
    "admin": {
        "label": "Руководитель (Веб-режим)",
        "description": "Просмотр всех рабочих разделов на сайте; настройка сервера — только в FaceAccess.exe",
        "landing": "index.html",
        "pages": ["dashboard", "camera", "attendance", "people", "schedule", "analytics", "reports", "notifications", "profile"],
        "permissions": {
            "dashboard:read",
            "camera:view",
            "camera:recognize",
            "attendance:read_all",
            "attendance:checkout",
            "attendance:export",
            "people:read",
            "schedule:read",
            "schedule:write",
            "analytics:read",
            "reports:read",
            "reports:generate",
            "notifications:read",
            "profile:self",
            "roles:manage",
        },
        "self_scoped": False,
    },
}

_LEGACY_ALIASES = {
    "operator": "security",
    "guard": "security",
    "boss": "manager",
    "chief": "manager",
    "cleaner": "staff",
    "worker": "employee",
    "pending": "employee",
}


def normalize_role(role: str) -> str:
    clean = str(role or "employee").strip().lower()
    if clean in ROLE_DEFINITIONS:
        return clean
    aliased = _LEGACY_ALIASES.get(clean)
    if aliased:
        return aliased
    if clean and all(ch.isalnum() or ch in "_-" for ch in clean):
        return clean
    return "employee"


def get_role_label(role: str) -> str:
    norm = normalize_role(role)
    spec = ROLE_DEFINITIONS.get(norm)
    return str(spec["label"]) if spec else norm


def get_allowed_pages(role: str) -> List[str]:
    norm = normalize_role(role)
    spec = ROLE_DEFINITIONS.get(norm)
    if not spec:
        return ["profile"]
    return list(spec["pages"])  # type: ignore[arg-type]


def get_role_permissions(role: str) -> List[str]:
    norm = normalize_role(role)
    spec = ROLE_DEFINITIONS.get(norm)
    if not spec:
        return []
    perms: Set[str] = spec["permissions"]  # type: ignore[assignment]
    return sorted(perms)


def default_landing_page(role: str) -> str:
    norm = normalize_role(role)
    spec = ROLE_DEFINITIONS.get(norm)
    return str(spec["landing"]) if spec else "index.html"


def can_access_page(role: str, page: str) -> bool:
    return page in get_allowed_pages(role)


def can_perform_action(role: str, permission: str) -> bool:
    return permission in set(get_role_permissions(role))


def is_self_scoped_role(role: str) -> bool:
    norm = normalize_role(role)
    spec = ROLE_DEFINITIONS.get(norm)
    return bool(spec["self_scoped"]) if spec else True
