"""
Мониторинг здоровья системы (`modules/monitoring/health.py`).
Собирает загрузку CPU %, RAM (МБ и %), свободное место на диске, статус ML и БД.
Работает и с `psutil`, и с резервными системными API Windows/Linux без внешних зависимостей.
"""

from __future__ import annotations

import ctypes
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any, Dict


def _fallback_memory_mb() -> tuple[int, int, float]:
    """Читает ОЗУ через WinAPI или /proc/meminfo, если psutil не установлен."""
    try:
        if os.name == "nt":
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_mb = int(stat.ullTotalPhys // (1024 * 1024))
                avail_mb = int(stat.ullAvailPhys // (1024 * 1024))
                used_mb = max(0, total_mb - avail_mb)
                return used_mb, total_mb, float(stat.dwMemoryLoad)
        elif Path("/proc/meminfo").exists():
            info: Dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
            total_mb = info.get("MemTotal", 0) // 1024
            avail_mb = info.get("MemAvailable", info.get("MemFree", 0)) // 1024
            used_mb = max(0, total_mb - avail_mb)
            pct = round((used_mb / total_mb) * 100.0, 1) if total_mb > 0 else 0.0
            return used_mb, total_mb, pct
    except Exception:
        pass
    return 0, 0, 0.0


def collect_system_health(
    repo_root: Path,
    cv2_ok: bool = False,
    ml_ok: bool = False,
    ml_module: str = "none",
    db_backend: str = "sqlite",
    web_running: bool = False,
    web_url: str = "http://127.0.0.1:5000",
) -> Dict[str, Any]:
    cpu_pct = 0.0
    ram_used_mb = 0
    ram_total_mb = 0
    ram_pct = 0.0

    try:
        import psutil  # type: ignore

        cpu_pct = round(float(psutil.cpu_percent(interval=0.05)), 1)
        vm = psutil.virtual_memory()
        ram_used_mb = int(vm.used // (1024 * 1024))
        ram_total_mb = int(vm.total // (1024 * 1024))
        ram_pct = round(float(vm.percent), 1)
    except Exception:
        ram_used_mb, ram_total_mb, ram_pct = _fallback_memory_mb()
        try:
            if hasattr(os, "getloadavg"):
                load1 = os.getloadavg()[0]
                cores = max(1, os.cpu_count() or 1)
                cpu_pct = round(min(100.0, (load1 / cores) * 100.0), 1)
        except Exception:
            cpu_pct = 0.0

    disk_free_gb = 0.0
    try:
        usage = shutil.disk_usage(str(repo_root))
        disk_free_gb = round(usage.free / (1024**3), 1)
    except Exception:
        pass

    return {
        "cpu_pct": cpu_pct,
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
        "ram_pct": ram_pct,
        "disk_free_gb": disk_free_gb,
        "cv2_ok": cv2_ok,
        "ml_ok": ml_ok,
        "ml_status": f"{ml_module} (готов)" if ml_ok else ("OpenCV 200d (готов)" if cv2_ok else "Требуется OpenCV"),
        "db_backend": db_backend,
        "web_running": web_running,
        "web_url": web_url,
        "python_version": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
        "pid": os.getpid(),
    }
