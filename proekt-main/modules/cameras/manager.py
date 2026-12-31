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


def probe_local_cameras(max_index: int = 16) -> List[int]:
    """Открывает индексы 0..max_index и возвращает те, с которых реально читается кадр."""
    import os

    try:
        import cv2
    except Exception:
        return []
    found: List[int] = []
    backend = cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_ANY
    upper = max(0, int(max_index))
    for index in range(upper + 1):
        cap = None
        try:
            cap = cv2.VideoCapture(index, backend)
            if cap is not None and cap.isOpened():
                ok, frame = cap.read()
                if ok and frame is not None:
                    found.append(index)
        except Exception:
            pass
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
    return found
