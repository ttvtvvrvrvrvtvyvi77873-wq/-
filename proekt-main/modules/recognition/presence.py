"""
Учёт присутствия («Зашёл» / «Ушёл») с защитой от двойных срабатываний (`modules/recognition/presence.py`).
"""

from __future__ import annotations

import threading
import time
from typing import Dict, Tuple


class PresenceTracker:
    """Отслеживает кулдауны и вычисляет действие: 1-й проход -> 'Зашёл', 2-й -> 'Ушёл'."""

    def __init__(self, person_cooldown_sec: float = 12.0, unknown_cooldown_sec: float = 20.0) -> None:
        self.person_cooldown_sec = float(person_cooldown_sec)
        self.unknown_cooldown_sec = float(unknown_cooldown_sec)
        self._last_seen_ts: Dict[str, float] = {}
        self._lock = threading.Lock()

    def should_record(self, key: str, is_unknown: bool = False, force: bool = False, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else now_ts
        cooldown = self.unknown_cooldown_sec if is_unknown else self.person_cooldown_sec
        with self._lock:
            if force or now - self._last_seen_ts.get(key, 0.0) > cooldown:
                self._last_seen_ts[key] = now
                return True
            return False

    @staticmethod
    def next_state(currently_inside: bool) -> Tuple[bool, str]:
        new_inside = not bool(currently_inside)
        return new_inside, ("Зашёл" if new_inside else "Ушёл")
