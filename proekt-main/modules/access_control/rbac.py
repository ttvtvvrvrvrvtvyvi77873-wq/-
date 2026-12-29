"""
Совместимый интерфейс RBAC для динамической модели Cerberus.

Единственный источник истины для ролей и разрешений — таблицы roles,
permissions и role_permissions в backend.db. Здесь намеренно нет списка
предопределённых бизнес-ролей.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

# Совместимость старых импортов: Role — строковый тип, а не фиксированный Enum.
Role = str
ROLE_DEFINITIONS: Dict[str, Dict[str, object]] = {}


def normalize_role(role: str) -> str:
    """Нормализует динамический код роли, не ограничивая его фиксированным списком."""
    clean = str(role or "employee").strip().lower()
    if clean and clean.isascii() and all(ch.isalnum() or ch in "_-" for ch in clean):
        return clean
    return "employee"


def get_role_label(role: str, database: Optional[Any] = None) -> str:
    if database is not None:
        return database.role_label(normalize_role(role)) or normalize_role(role)
    return normalize_role(role)


def get_allowed_pages(role: str, database: Optional[Any] = None) -> List[str]:
    if database is not None:
        return database.pages_for_role(normalize_role(role)) or ["profile"]
    return ["profile"]


def get_role_permissions(role: str, database: Optional[Any] = None) -> List[str]:
    if database is not None:
        return database.permissions_for_role(normalize_role(role))
    return []


def default_landing_page(role: str, database: Optional[Any] = None) -> str:
    if database is not None:
        return database.landing_for_role(normalize_role(role)) or "index.html"
    return "index.html"


def can_access_page(role: str, page: str, database: Optional[Any] = None) -> bool:
    return page in get_allowed_pages(role, database)


def can_perform_action(role: str, permission: str, database: Optional[Any] = None) -> bool:
    """Проверяет право по БД; без DB действует fail-closed."""
    if database is None:
        return False
    return permission in set(database.permissions_for_role(normalize_role(role)))


def is_self_scoped_role(role: str, database: Optional[Any] = None) -> bool:
    if database is not None:
        return database.role_is_self_scoped(normalize_role(role))
    return True
