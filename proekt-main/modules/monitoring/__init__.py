"""Модуль мониторинга здоровья сервера (`modules/monitoring/`)."""

from .health import collect_system_health

__all__ = ["collect_system_health"]
