"""
Расписание по дням недели и группам (`modules/database/schedules.py`).
======================================================================

Убирает путаницу с единым временем прихода:
- Для каждой категории и учебной/рабочей группы задаётся отдельный график на каждый день недели (Пн–Вс):
  * Школьники  — по умолчанию 08:30–15:30 (Пн–Пт)
  * Сотрудники — по умолчанию 08:00–18:00 (Пн–Пт)
  * Охранник   — по умолчанию 08:00–19:00 (Пн–Вс)
  * Начальник  — по умолчанию 08:00–16:00 (Пн–Пт)
  * Персонал   — по умолчанию 08:00–17:00 (Пн–Пт)
- Если в базе появляется любая новая группа (например, «10 класс», «11Б», «Бухгалтерия»),
  она автоматически появляется во вкладке «Расписание» со статусом `needs_setup = True`
  («Требует настройки») и рекомендованным шаблоном времени.
"""

from __future__ import annotations

import copy
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

WEEKDAYS: Tuple[Tuple[str, str, str], ...] = (
    ("mon", "Понедельник", "Пн"),
    ("tue", "Вторник", "Вт"),
    ("wed", "Среда", "Ср"),
    ("thu", "Четверг", "Чт"),
    ("fri", "Пятница", "Пт"),
    ("sat", "Суббота", "Сб"),
    ("sun", "Воскресенье", "Вс"),
)

WEEKDAY_KEYS: Tuple[str, ...] = tuple(k for k, _, _ in WEEKDAYS)
WEEKDAY_LABELS: Dict[str, str] = {k: full for k, full, _ in WEEKDAYS}
WEEKDAY_SHORT: Dict[str, str] = {k: short for k, _, short in WEEKDAYS}

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_CLASS_NUMBER_RE = re.compile(r"(?:^|\s)(?:[1-9]|1[0-2])\s*[а-яa-z]?(?:\s|$)", re.IGNORECASE)

IGNORED_AUTO_GROUPS = {"", "гость", "гости", "все", "все группы", "неизвестный"}


def _make_week(
    start: str,
    end: str,
    *,
    work_days: Tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri"),
) -> Dict[str, Dict[str, Any]]:
    active = set(work_days)
    return {
        key: {
            "enabled": key in active,
            "start": start,
            "end": end,
        }
        for key in WEEKDAY_KEYS
    }


CORE_GROUP_ORDER: Tuple[str, ...] = (
    "Школьники",
    "Сотрудники",
    "Охранник",
    "Начальник",
    "Персонал",
)

DEFAULT_CATEGORY_SCHEDULES: Dict[str, Dict[str, Any]] = {
    "Школьники": {
        "group_name": "Школьники",
        "category": "students",
        "description": "Ученики и школьные классы (обычно 08:30–15:30)",
        "is_core": True,
        "configured": True,
        "grace_minutes": 0,
        "days": _make_week("08:30", "15:30", work_days=("mon", "tue", "wed", "thu", "fri")),
    },
    "Сотрудники": {
        "group_name": "Сотрудники",
        "category": "employee",
        "description": "Основной штат сотрудников (обычно 08:00–18:00)",
        "is_core": True,
        "configured": True,
        "grace_minutes": 0,
        "days": _make_week("08:00", "18:00", work_days=("mon", "tue", "wed", "thu", "fri")),
    },
    "Охранник": {
        "group_name": "Охранник",
        "category": "security",
        "description": "Служба охраны и КПП (обычно 08:00–19:00)",
        "is_core": True,
        "configured": True,
        "grace_minutes": 0,
        "days": _make_week("08:00", "19:00", work_days=WEEKDAY_KEYS),
    },
    "Начальник": {
        "group_name": "Начальник",
        "category": "manager",
        "description": "Руководство и администрация (обычно 08:00–16:00)",
        "is_core": True,
        "configured": True,
        "grace_minutes": 0,
        "days": _make_week("08:00", "16:00", work_days=("mon", "tue", "wed", "thu", "fri")),
    },
    "Персонал": {
        "group_name": "Персонал",
        "category": "staff",
        "description": "Хозяйственный и технический персонал (08:00–17:00)",
        "is_core": True,
        "configured": True,
        "grace_minutes": 0,
        "days": _make_week("08:00", "17:00", work_days=("mon", "tue", "wed", "thu", "fri")),
    },
}


def validate_hhmm(value: Any, fallback: str = "08:30") -> str:
    """Нормализует время в строгий формат `HH:MM` (00:00..23:59)."""
    text = str(value or "").strip()
    m = _HHMM_RE.match(text)
    if not m:
        return fallback
    hh = int(m.group(1))
    mm = int(m.group(2))
    return f"{hh:02d}:{mm:02d}"


def hhmm_to_minutes(hhmm: str) -> int:
    clean = validate_hhmm(hhmm, "08:30")
    hh, mm = clean.split(":")
    return int(hh) * 60 + int(mm)


def infer_base_category(group_name: str, user_role: str = "") -> str:
    """Подбирает ближайший базовый шаблон расписания для группы или роли."""
    low = str(group_name or "").strip().lower()
    role = str(user_role or "").strip().lower()

    if any(tok in low for tok in ("школ", "учен", "класс", "лице", "гимназ", "студент", "группа ")):
        return "Школьники"
    if _CLASS_NUMBER_RE.search(low) and not any(tok in low for tok in ("кпп", "кам", "этаж", "каб")):
        return "Школьники"
    if any(tok in low for tok in ("охран", "кпп", "вахт", "безопас", "пост", "security")):
        return "Охранник"
    if any(tok in low for tok in ("начальн", "директ", "руковод", "завуч", "админ", "manager")):
        return "Начальник"
    if any(tok in low for tok in ("персонал", "убор", "техн", "столов", "повар", "хоз", "staff")):
        return "Персонал"
    if any(tok in low for tok in ("сотруд", "учител", "препод", "педагог", "офис", "бухг", "отдел", "employee")):
        return "Сотрудники"

    role_map = {
        "security": "Охранник",
        "manager": "Начальник",
        "admin": "Начальник",
        "staff": "Персонал",
        "employee": "Сотрудники",
    }
    return role_map.get(role, "Сотрудники")


def normalize_week_days(
    raw_days: Optional[Dict[str, Any]],
    fallback_days: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Проверяет и нормализует расписание по всем 7 дням недели (`mon`..`sun`)."""
    fb = fallback_days or DEFAULT_CATEGORY_SCHEDULES["Сотрудники"]["days"]
    src = raw_days if isinstance(raw_days, dict) else {}
    out: Dict[str, Dict[str, Any]] = {}
    for key in WEEKDAY_KEYS:
        fb_day = fb.get(key, {"enabled": key in ("mon", "tue", "wed", "thu", "fri"), "start": "08:00", "end": "18:00"})
        item = src.get(key) if isinstance(src.get(key), dict) else {}
        enabled = bool(item.get("enabled", fb_day.get("enabled", True)))
        start = validate_hhmm(item.get("start"), str(fb_day.get("start", "08:00")))
        end = validate_hhmm(item.get("end"), str(fb_day.get("end", "18:00")))
        if enabled and hhmm_to_minutes(end) <= hhmm_to_minutes(start):
            raise ValueError(
                f"Некорректный интервал для «{WEEKDAY_LABELS[key]}»: "
                f"время окончания ({end}) должно быть позже начала ({start})."
            )
        out[key] = {"enabled": enabled, "start": start, "end": end}
    return out


def build_default_core_schedules() -> List[Dict[str, Any]]:
    """Возвращает 5 базовых расписаний в фиксированном порядке."""
    return [copy.deepcopy(DEFAULT_CATEGORY_SCHEDULES[name]) for name in CORE_GROUP_ORDER]


def build_unconfigured_group_schedule(group_name: str) -> Dict[str, Any]:
    """Создаёт заготовку расписания для новой группы (например, «10 класс») с флагом `configured=False`."""
    clean = str(group_name or "").strip()
    base = infer_base_category(clean)
    tpl = copy.deepcopy(DEFAULT_CATEGORY_SCHEDULES[base])
    return {
        "group_name": clean,
        "category": tpl["category"],
        "description": f"Новая группа «{clean}» (шаблон: {base}) — проверьте и сохраните расписание",
        "is_core": False,
        "configured": False,
        "grace_minutes": int(tpl.get("grace_minutes", 0)),
        "days": tpl["days"],
    }


def is_trackable_group_name(group_name: str) -> bool:
    clean = str(group_name or "").strip()
    if not clean:
        return False
    return clean.lower() not in IGNORED_AUTO_GROUPS


def weekday_key_from_dt(dt: datetime) -> str:
    idx = int(dt.weekday())
    if 0 <= idx < len(WEEKDAY_KEYS):
        return WEEKDAY_KEYS[idx]
    return "mon"


def evaluate_arrival_against_schedule(
    schedule: Dict[str, Any],
    event_dt: datetime,
) -> Dict[str, Any]:
    """
    Сравнивает время прихода `event_dt` с расписанием группы на конкретный день недели.

    Возвращает:
    - `status`: `"Присутствует"` или `"Опоздал"`
    - `is_late`: bool
    - `is_day_off`: bool
    - `late_minutes`: int
    - `expected_start`, `expected_end`: `"HH:MM"`
    - `weekday_key`, `weekday_label`, `schedule_group`, `needs_setup`
    """
    day_key = weekday_key_from_dt(event_dt)
    days = schedule.get("days") if isinstance(schedule.get("days"), dict) else {}
    day_cfg = days.get(day_key) or {"enabled": True, "start": "08:30", "end": "17:00"}
    enabled = bool(day_cfg.get("enabled", True))
    expected_start = validate_hhmm(day_cfg.get("start"), "08:30")
    expected_end = validate_hhmm(day_cfg.get("end"), "17:00")
    grace = max(0, min(180, int(schedule.get("grace_minutes", 0) or 0)))

    arrival_min = event_dt.hour * 60 + event_dt.minute
    start_min = hhmm_to_minutes(expected_start)

    if not enabled:
        return {
            "status": "Присутствует",
            "is_late": False,
            "is_day_off": True,
            "late_minutes": 0,
            "expected_start": expected_start,
            "expected_end": expected_end,
            "weekday_key": day_key,
            "weekday_label": WEEKDAY_LABELS[day_key],
            "schedule_group": str(schedule.get("group_name", "")),
            "needs_setup": not bool(schedule.get("configured", True)),
        }

    is_late = arrival_min > (start_min + grace)
    late_minutes = max(0, arrival_min - start_min) if is_late else 0
    return {
        "status": "Опоздал" if is_late else "Присутствует",
        "is_late": is_late,
        "is_day_off": False,
        "late_minutes": late_minutes,
        "expected_start": expected_start,
        "expected_end": expected_end,
        "weekday_key": day_key,
        "weekday_label": WEEKDAY_LABELS[day_key],
        "schedule_group": str(schedule.get("group_name", "")),
        "needs_setup": not bool(schedule.get("configured", True)),
    }


def serialize_weekdays_meta() -> List[Dict[str, str]]:
    return [
        {"key": key, "label": full, "short": short}
        for key, full, short in WEEKDAYS
    ]
