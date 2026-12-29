"""
Модуль контроля доступа и разделения плоскостей (`modules/access_control/`).
Реализует RBAC (принцип наименьших привилегий, 152-ФЗ) и границу Control Plane / Data Plane.
"""

from .plane_guard import (
    CONTROL_PLANE_ONLY_MESSAGE,
    AccountStatus,
    assert_account_can_login,
    is_control_plane_only_operation,
)
# Совместимость импортов; фактические роли и права загружаются из БД.
from .rbac import (
    ROLE_DEFINITIONS,
    Role,
    can_access_page,
    can_perform_action,
    default_landing_page,
    get_allowed_pages,
    get_role_label,
    get_role_permissions,
    is_self_scoped_role,
    normalize_role,
)

__all__ = [
    "Role",
    "AccountStatus",
    "ROLE_DEFINITIONS",
    "CONTROL_PLANE_ONLY_MESSAGE",
    "normalize_role",
    "get_role_label",
    "get_allowed_pages",
    "get_role_permissions",
    "default_landing_page",
    "can_access_page",
    "can_perform_action",
    "is_self_scoped_role",
    "is_control_plane_only_operation",
    "assert_account_can_login",
]
