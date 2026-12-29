"""Проверка и автоматическая установка обязательных ML-зависимостей Cerberus."""

from __future__ import annotations

import importlib.util
from importlib.metadata import PackageNotFoundError, version
import os
import subprocess
import sys
from typing import Callable, Optional

REQUIRED_PACKAGES = (
    "deepface==0.0.93",
    "tensorflow==2.16.2",
    "tf-keras==2.16.0",
)
REQUIRED_MODULES = ("deepface", "tensorflow", "tf_keras")
REQUIRED_DISTRIBUTIONS = {
    "deepface": "0.0.93",
    "tensorflow": "2.16.2",
    "tf-keras": "2.16.0",
}


def _installed_version(distribution: str) -> Optional[str]:
    try:
        return version(distribution)
    except PackageNotFoundError:
        return None


def ensure_required_ml_dependencies(
    log_callback: Optional[Callable[[str], None]] = None,
) -> None:
    """Устанавливает DeepFace/TensorFlow в текущий Python только при их отсутствии."""
    if sys.version_info[:2] not in ((3, 10), (3, 11)):
        raise RuntimeError(
            f"Нужен Python 3.10 или 3.11; обнаружен "
            f"{sys.version_info.major}.{sys.version_info.minor}."
        )

    missing = [
        distribution
        for distribution, expected in REQUIRED_DISTRIBUTIONS.items()
        if _installed_version(distribution) != expected
    ]
    if not missing:
        return

    if log_callback:
        log_callback(
            "Устанавливаются обязательные DeepFace/TensorFlow зависимости "
            "(загрузка может занять несколько минут)..."
        )

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    command = [
        sys.executable, "-m", "pip", "install", "--prefer-binary",
        "--disable-pip-version-check", "--progress-bar", "off",
        *REQUIRED_PACKAGES,
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        bufsize=1,
    )
    assert process.stdout is not None
    for line in process.stdout:
        clean = line.strip()
        if clean and log_callback:
            log_callback("[pip] " + clean)

    return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(f"pip завершился с кодом {return_code}.")

    importlib.invalidate_caches()
    missing_after = [
        f"{name}=={expected} (установлено: {_installed_version(name) or 'нет'})"
        for name, expected in REQUIRED_DISTRIBUTIONS.items()
        if _installed_version(name) != expected
    ]
    missing_modules = [
        name for name in REQUIRED_MODULES
        if importlib.util.find_spec(name) is None
    ]
    if missing_after or missing_modules:
        raise RuntimeError(
            "После установки не прошла проверка: "
            + ", ".join(missing_after + missing_modules)
        )

    if log_callback:
        log_callback("DeepFace/TensorFlow установлены и готовы к запуску.")
