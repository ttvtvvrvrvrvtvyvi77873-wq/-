"""
Управление камерами и зонами контроля доступа (`modules/cameras/manager.py`).
Добавление, удаление и настройка зон камер доступны ТОЛЬКО из локальной C++ консоли (Control Plane).
"""

from __future__ import annotations

from typing import Any, Dict, List


class CameraRegistry:
    """Обёртка над таблицей `cameras` в общей базе данных."""

    def __init__(self, database: Any) -> None:
        self.db = database

    def list_cameras(self) -> List[Dict[str, Any]]:
        return self.db.list_cameras()

    def add_camera(self, name: str, zone: str, source: str = "0") -> Dict[str, Any]:
        clean_name = name.strip() or "Камера проходной"
        clean_zone = zone.strip() or "Главный вход"
        clean_source = str(source).strip() or "0"
        return self.db.upsert_camera(name=clean_name, zone=clean_zone, source=clean_source, active=True)

    def delete_camera(self, cam_id: int) -> bool:
        return self.db.delete_camera(int(cam_id))
