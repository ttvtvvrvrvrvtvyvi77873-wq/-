"""
Резервное копирование базы данных (`modules/database/backup.py`).
Используется локальной C++ консолью администратора (Control Plane) для 1-клик бэкапов.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List


def create_local_backup(
    backup_dir: Path,
    sqlite_path: Path,
    snapshot_payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Создаёт одновременно JSON-снимок и копию файла SQLite с временной меткой."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_file = backup_dir / f"faceaccess_backup_{stamp}.json"
    full_payload = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "version": "5.0.0",
        **snapshot_payload,
    }
    json_file.write_text(json.dumps(full_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    db_copy_path = ""
    if sqlite_path.exists() and sqlite_path.is_file():
        db_copy = backup_dir / f"faceaccess_db_{stamp}.db"
        shutil.copy2(sqlite_path, db_copy)
        db_copy_path = str(db_copy)

    return {
        "ok": True,
        "json_path": str(json_file),
        "db_copy_path": db_copy_path,
        "size_kb": max(1, round(json_file.stat().st_size / 1024, 1)),
        "timestamp": stamp,
    }


def list_local_backups(backup_dir: Path, limit: int = 20) -> List[Dict[str, Any]]:
    if not backup_dir.exists():
        return []
    files = sorted(backup_dir.glob("faceaccess_backup_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: List[Dict[str, Any]] = []
    for f in files[:limit]:
        st = f.stat()
        out.append(
            {
                "name": f.name,
                "path": str(f),
                "size_kb": max(1, round(st.st_size / 1024, 1)),
                "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    return out
