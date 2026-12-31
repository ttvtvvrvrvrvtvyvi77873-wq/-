"""
Разделение плоскости управления (Control Plane) и плоскости данных (Data Plane)
(`modules/access_control/plane_guard.py`).

Ключевой принцип безопасности (как в банковских СКУД и 152-ФЗ):
- Все критичные административные операции (настройка камер, управление аккаунтами и ролями,
  ключи шифрования AES/HMAC, пароли БД, восстановление бэкапов, экстренная очистка базы)
  ЗАПРЕЩЕНЫ на веб-портале и доступны ТОЛЬКО локально в C++ консоли `Cerberus.exe`.
- Даже при компрометации веб-сервера или учётной записи злоумышленник физически не сможет
  изменить инфраструктуру, камеры, секреты или права доступа.
"""

from __future__ import annotations

from enum import Enum
from typing import Dict, Optional, Tuple


class AccountStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    BLOCKED = "blocked"
    DECLINED = "declined"


CONTROL_PLANE_ONLY_MESSAGE = (
    "Доступ запрещён политикой безопасности (разделение Control Plane / Data Plane). "
    "Эта операция доступна ТОЛЬКО локально на сервере в C++ консоли администратора Cerberus.exe."
)

# Список операций, физически заблокированных в Data Plane (веб-портале)
CONTROL_PLANE_ONLY_OPERATIONS = {
    "settings:write",
    "cameras:write",
    "users:manage",
    "secrets:manage",
    "backup:restore",
    "emergency:purge",
    "attendance:bulk_delete",
    "people:write",
    "people:delete",
    "notifications:clear",
    "notifications:templates_write",
    "database:configure",
}


def is_control_plane_only_operation(operation: str) -> bool:
    return operation in CONTROL_PLANE_ONLY_OPERATIONS


def assert_account_can_login(user: Optional[Dict[str, object]]) -> Tuple[bool, str, int]:
    """
    Проверяет статус подтверждения учётной записи (подтверждается локально в Cerberus.exe).
    Возвращает `(ok, error_message, http_status)`.
    """
    if user is None:
        return False, "Неверный email или пароль", 401
    status = str(user.get("account_status", AccountStatus.APPROVED.value)).strip().lower()
    if status == AccountStatus.PENDING.value:
        return (
            False,
            "Заявка на доступ ожидает подтверждения администратором в локальном приложении Cerberus.exe.",
            403,
        )
    if status == AccountStatus.BLOCKED.value:
        return (
            False,
            "Учётная запись заблокирована администратором в локальной консоли Cerberus.exe.",
            403,
        )
    if status == AccountStatus.DECLINED.value:
        return (
            False,
            "Предыдущая заявка отклонена. Вы можете отправить новую заявку с тем же email.",
            403,
        )
    return True, "", 200
