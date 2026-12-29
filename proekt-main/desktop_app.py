"""
Временный настольный пульт Cerberus (`desktop_app.py`).
=========================================================

Зачем нужен этот файл (простыми словами, как для детского сада):
Пока сайт и облачная база данных ещё допиливаются, не хочется смотреть на голую
чёрную консоль. Этот скрипт открывает обычное удобное окно на рабочем столе:
- Слева — живое видео с веб-камеры с зелёными/красными рамками и русскими именами
  прямо поверх видео (без «???» и без зависаний).
- Справа — три вкладки:
    1. «События (Live)» — кто и во сколько прошёл, процент уверенности, опоздание,
       эмоция + кнопка «Сохранить/открыть CSV для Excel».
    2. «База людей» — список всех людей в `faces_db.json`, добавление нового человека
       прямо с камеры ИЛИ из файла `.jpg/.png`, удаление.
    3. «Статистика и настройки» — сколько людей в базе, кто пришёл сегодня, задержка ML,
       переключатели эмоций/liveness и выбор модели.

Работает ПОЛНОСТЬЮ АВТОНОМНО:
- НЕ нужен сайт (`frontend/`).
- НЕ нужна база данных (MySQL/SQLite) — лица лежат в `faces_db.json` (или AES `.enc`),
  а журнал проходов пишется в обычный `attendance_log.csv` (открывается в Excel).
- НЕ нужно ставить PyQt/Electron — используется встроенный в Python `tkinter`.

Запуск:
    python desktop_app.py
"""

from __future__ import annotations

import csv
import hashlib
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Чтобы Python находил `face_recognizer` и в корне, и внутри `face_recognition_module/`
_ROOT = Path(__file__).resolve().parent
for _candidate in (_ROOT, _ROOT / "face_recognition_module"):
    if _candidate.exists() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))


# ============================================================================
# ЧИСТЫЕ ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ (легко тестировать отдельно от GUI)
# ============================================================================

def is_late_time(dt: datetime, start_hour: int = 8, start_minute: int = 30) -> bool:
    """Возвращает True, если время входа позже начала рабочего дня (по умолчанию 08:30)."""
    return (dt.hour > start_hour) or (dt.hour == start_hour and dt.minute > start_minute)


def append_attendance_csv(
    csv_path: Path,
    timestamp_str: str,
    person_name: str,
    status: str,
    confidence_pct: float,
    emotion: str = "",
    camera_label: str = "cam-0",
) -> None:
    """
    Дописывает одну строчку о проходе в CSV-файл с UTF-8 BOM (`;` разделитель),
    чтобы русский Excel открывал таблицу ровно по колонкам и без кракозябр.
    """
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not csv_path.exists() or csv_path.stat().st_size == 0
    encoding = "utf-8-sig" if is_new else "utf-8"
    with csv_path.open("a", encoding=encoding, newline="") as f:
        writer = csv.writer(f, delimiter=";")
        if is_new:
            writer.writerow(["Дата и время", "ФИО", "Статус", "Уверенность %", "Эмоция", "Камера"])
        writer.writerow([timestamp_str, person_name, status, f"{confidence_pct:.1f}", emotion, camera_label])


def bgr_to_ppm_bytes(bgr_frame: Any) -> bytes:
    """
    Резервный конвертер кадра OpenCV (BGR numpy array) в байты формата PPM (P6),
    который `tkinter.PhotoImage` понимает из коробки даже БЕЗ библиотеки Pillow!
    """
    h, w = bgr_frame.shape[:2]
    rgb_bytes = bgr_frame[:, :, ::-1].tobytes()
    header = f"P6 {w} {h} 255\n".encode("ascii")
    return header + rgb_bytes


def format_event_row(
    dt: datetime,
    matched: bool,
    name: Optional[str],
    confidence: float,
    emotion: str = "",
    start_hour: int = 8,
    start_minute: int = 30,
) -> Tuple[str, str, str, str, str]:
    """Готовит 5 колонок для таблицы событий в окне: (Время, Имя, Статус, Точность, Эмоция)."""
    time_str = dt.strftime("%H:%M:%S")
    conf_str = f"{round(confidence * 100, 1)}%"
    if not matched or not name:
        return (time_str, "Неизвестное лицо", "Тревога", conf_str, emotion or "—")
    status = "Опоздал" if is_late_time(dt, start_hour, start_minute) else "Вовремя"
    return (time_str, name, status, conf_str, emotion or "—")


# ============================================================================
# ГЛАВНОЕ ДИАЛОГОВОЕ ОКНО (Tkinter + OpenCV + face_recognizer)
# ============================================================================

class CerberusDesktopApp:
    """Удобное временное настольное окно, где всё видно сразу без браузера и консоли."""

    def __init__(self, db_path: Optional[Path] = None, csv_path: Optional[Path] = None) -> None:
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk

        import cv2
        import numpy as np

        from face_recognizer import (
            add_person,
            analyze_emotion,
            delete_person,
            find_person,
            list_people,
            liveness_check,
            load_database,
            save_database,
        )

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.simpledialog = simpledialog
        self.cv2 = cv2
        self.np = np

        self._ml_add_person = add_person
        self._ml_find_person = find_person
        self._ml_delete_person = delete_person
        self._ml_list_people = list_people
        self._ml_analyze_emotion = analyze_emotion
        self._ml_liveness_check = liveness_check
        self._ml_load_db = load_database
        self._ml_save_db = save_database

        # Проверяем, есть ли Pillow (если есть — картинка рисуется ещё быстрее)
        try:
            from PIL import Image, ImageTk  # type: ignore

            self._pil_image = Image
            self._pil_imagetk = ImageTk
        except Exception:
            self._pil_image = None
            self._pil_imagetk = None

        # Файлы локального хранения (в папке `desktop_data/` рядом со скриптом)
        data_dir = _ROOT / "desktop_data"
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path or (data_dir / "faces_db.json")
        self.csv_path = csv_path or (data_dir / "attendance_log.csv")

        self.faces_db: Dict[str, Any] = self._ml_load_db(self.db_path)

        # Потокобезопасное состояние между камерой и окном
        self._running = False
        self._worker_thread: Optional[threading.Thread] = None
        self._frame_lock = threading.Lock()
        self._latest_frame: Any = None
        self._latest_result: Optional[Dict[str, Any]] = None
        self._event_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._last_seen_by_name: Dict[str, float] = {}
        self._emotion_cache: Dict[Tuple[str, str], Tuple[float, str]] = {}
        self._presence_last_seen: Dict[str, float] = {}
        self._present_names: set[str] = set()
        self._speech_queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._speech_thread = threading.Thread(target=self._speech_worker, daemon=True)
        self._speech_thread.start()

        # Счётчики за сегодня
        self._came_today: set[str] = set()
        self._late_today: set[str] = set()
        self._unknown_count = 0
        self._last_latency_ms = 0.0
        self._tk_photo_ref: Any = None

        # Создаём главное окно
        self.root = tk.Tk()
        self.root.title("Cerberus Desktop — Живой пульт распознавания (без сайта и БД)")
        self.root.geometry("1220x740")
        self.root.minsize(1020, 640)
        self.root.configure(bg="#f1f5f9")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # Настройки UI
        self.var_camera_idx = tk.IntVar(value=0)
        self.var_model_name = tk.StringVar(value="ArcFace")
        self.var_with_emotion = tk.BooleanVar(value=True)
        self.var_with_liveness = tk.BooleanVar(value=False)
        self.var_voice_greeting = tk.BooleanVar(value=False)
        self.var_voice_goodbye = tk.BooleanVar(value=False)
        self.var_dedup_sec = tk.IntVar(value=15)
        self.var_start_time = tk.StringVar(value="08:30")

        self._build_ui()
        self._refresh_people_list()
        self._refresh_stats()
        self._ui_tick()

    # ------------------------------------------------------------------
    # ПОСТРОЕНИЕ ИНТЕРФЕЙСА ОКНА
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        tk = self.tk
        ttk = self.ttk

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        # Верхняя панель управления
        top = tk.Frame(self.root, bg="#0f172a", padx=14, pady=10)
        top.pack(fill=tk.X)

        tk.Label(
            top,
            text="Cerberus Desktop",
            fg="#ffffff",
            bg="#0f172a",
            font=("Segoe UI", 14, "bold"),
        ).pack(side=tk.LEFT)

        tk.Label(
            top,
            text="  ·  Временный пульт без сайта и SQL (JSON + Excel CSV)",
            fg="#94a3b8",
            bg="#0f172a",
            font=("Segoe UI", 10),
        ).pack(side=tk.LEFT)

        self.lbl_status = tk.Label(
            top,
            text="● Камера выключена",
            fg="#fbbf24",
            bg="#0f172a",
            font=("Segoe UI", 10, "bold"),
        )
        self.lbl_status.pack(side=tk.RIGHT)

        # Основная рабочая область (левая колонка — видео, правая — вкладки)
        main = tk.Frame(self.root, bg="#f1f5f9", padx=12, pady=12)
        main.pack(fill=tk.BOTH, expand=True)

        # --- ЛЕВАЯ КОЛОНКА: ВИДЕО + КНОПКИ ---
        left = tk.Frame(main, bg="#ffffff", bd=1, relief=tk.SOLID)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 10))

        cam_bar = tk.Frame(left, bg="#f8fafc", padx=10, pady=8)
        cam_bar.pack(fill=tk.X)

        self.btn_start = tk.Button(
            cam_bar,
            text="▶ Запустить камеру",
            command=self.start_camera,
            bg="#2563eb",
            fg="#ffffff",
            activebackground="#1d4ed8",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
        )
        self.btn_start.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_stop = tk.Button(
            cam_bar,
            text="⏹ Остановить",
            command=self.stop_camera,
            state=tk.DISABLED,
            bg="#e2e8f0",
            fg="#0f172a",
            relief=tk.FLAT,
            padx=10,
            pady=6,
            font=("Segoe UI", 10),
            cursor="hand2",
        )
        self.btn_stop.pack(side=tk.LEFT, padx=(0, 10))

        tk.Label(cam_bar, text="Камера:", bg="#f8fafc", fg="#334155", font=("Segoe UI", 9)).pack(side=tk.LEFT)
        ttk.Spinbox(cam_bar, from_=0, to=5, width=3, textvariable=self.var_camera_idx).pack(side=tk.LEFT, padx=(4, 10))

        tk.Label(cam_bar, text="Модель:", bg="#f8fafc", fg="#334155", font=("Segoe UI", 9)).pack(side=tk.LEFT)
        ttk.Combobox(
            cam_bar,
            textvariable=self.var_model_name,
            values=["ArcFace", "Facenet512", "SFace", "VGG-Face"],
            state="readonly",
            width=11,
        ).pack(side=tk.LEFT, padx=4)

        # Холст видео (поверх него рисуются рамки и чёткие русские подписи!)
        self.video_canvas = tk.Canvas(left, bg="#0b1120", highlightthickness=0, width=680, height=480)
        self.video_canvas.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self.video_canvas.create_text(
            340,
            240,
            text="Нажмите «▶ Запустить камеру»\nили добавьте человека из фото ниже",
            fill="#94a3b8",
            font=("Segoe UI", 13),
            justify=tk.CENTER,
            tags="placeholder",
        )

        # Нижняя панель быстрых действий под видео
        bottom_bar = tk.Frame(left, bg="#f8fafc", padx=10, pady=10)
        bottom_bar.pack(fill=tk.X)

        tk.Button(
            bottom_bar,
            text="➕ Запомнить лицо с камеры",
            command=self.add_person_from_camera,
            bg="#16a34a",
            fg="#ffffff",
            relief=tk.FLAT,
            padx=12,
            pady=7,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            bottom_bar,
            text="Добавить человека из фото",
            command=self.add_person_from_file,
            bg="#0ea5e9",
            fg="#ffffff",
            relief=tk.FLAT,
            padx=12,
            pady=7,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
        ).pack(side=tk.LEFT)

        self.lbl_last_detect = tk.Label(
            bottom_bar,
            text="Ожидание...",
            bg="#f8fafc",
            fg="#475569",
            font=("Segoe UI", 10, "bold"),
        )
        self.lbl_last_detect.pack(side=tk.RIGHT)

        # --- ПРАВАЯ КОЛОНКА: 3 ВКЛАДКИ ---
        right = tk.Frame(main, bg="#f1f5f9", width=450)
        right.pack(side=tk.RIGHT, fill=tk.BOTH)
        right.pack_propagate(False)

        self.notebook = ttk.Notebook(right)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        # Вкладка 1: Живой лог событий
        tab_log = tk.Frame(self.notebook, bg="#ffffff", padx=8, pady=8)
        self.notebook.add(tab_log, text="События (Live)")

        cols = ("time", "name", "status", "conf", "emo")
        self.log_tree = ttk.Treeview(tab_log, columns=cols, show="headings", height=18)
        self.log_tree.heading("time", text="Время")
        self.log_tree.heading("name", text="Человек")
        self.log_tree.heading("status", text="Статус")
        self.log_tree.heading("conf", text="Точность")
        self.log_tree.heading("emo", text="Эмоция")
        self.log_tree.column("time", width=65, anchor=tk.CENTER)
        self.log_tree.column("name", width=135)
        self.log_tree.column("status", width=75, anchor=tk.CENTER)
        self.log_tree.column("conf", width=65, anchor=tk.CENTER)
        self.log_tree.column("emo", width=70, anchor=tk.CENTER)
        self.log_tree.pack(fill=tk.BOTH, expand=True)

        log_btns = tk.Frame(tab_log, bg="#ffffff", pady=8)
        log_btns.pack(fill=tk.X)
        tk.Button(
            log_btns,
            text="Показать путь к Excel CSV",
            command=self._show_csv_path,
            bg="#f1f5f9",
            relief=tk.GROOVE,
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT)
        tk.Button(
            log_btns,
            text="Очистить таблицу",
            command=lambda: self.log_tree.delete(*self.log_tree.get_children()),
            bg="#fee2e2",
            fg="#991b1b",
            relief=tk.FLAT,
            padx=8,
            pady=4,
        ).pack(side=tk.RIGHT)

        # Вкладка 2: База людей (faces_db.json)
        tab_people = tk.Frame(self.notebook, bg="#ffffff", padx=8, pady=8)
        self.notebook.add(tab_people, text="База людей")

        self.people_tree = ttk.Treeview(tab_people, columns=("name", "refs"), show="headings", height=18)
        self.people_tree.heading("name", text="ФИО в базе ML")
        self.people_tree.heading("refs", text="Фото-эталонов")
        self.people_tree.column("name", width=270)
        self.people_tree.column("refs", width=110, anchor=tk.CENTER)
        self.people_tree.pack(fill=tk.BOTH, expand=True)

        p_btns = tk.Frame(tab_people, bg="#ffffff", pady=8)
        p_btns.pack(fill=tk.X)
        tk.Button(
            p_btns,
            text="➕ Из файла",
            command=self.add_person_from_file,
            bg="#2563eb",
            fg="#ffffff",
            relief=tk.FLAT,
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            p_btns,
            text="Удалить выбранного",
            command=self.delete_selected_person,
            bg="#dc2626",
            fg="#ffffff",
            relief=tk.FLAT,
            padx=10,
            pady=5,
        ).pack(side=tk.RIGHT)

        # Вкладка 3: Статистика и настройки
        tab_stats = tk.Frame(self.notebook, bg="#ffffff", padx=12, pady=12)
        self.notebook.add(tab_stats, text="⚙️ Статистика")

        self.lbl_stat_db = tk.Label(tab_stats, text="Людей в базе: 0", bg="#ffffff", font=("Segoe UI", 11, "bold"), anchor="w")
        self.lbl_stat_db.pack(fill=tk.X, pady=3)
        self.lbl_stat_came = tk.Label(tab_stats, text="Пришли сегодня: 0", bg="#ffffff", fg="#15803d", font=("Segoe UI", 11, "bold"), anchor="w")
        self.lbl_stat_came.pack(fill=tk.X, pady=3)
        self.lbl_stat_late = tk.Label(tab_stats, text="Опоздали сегодня: 0", bg="#ffffff", fg="#b45309", font=("Segoe UI", 11, "bold"), anchor="w")
        self.lbl_stat_late.pack(fill=tk.X, pady=3)
        self.lbl_stat_unk = tk.Label(tab_stats, text="Неизвестных лиц: 0", bg="#ffffff", fg="#b91c1c", font=("Segoe UI", 11, "bold"), anchor="w")
        self.lbl_stat_unk.pack(fill=tk.X, pady=3)
        self.lbl_stat_lat = tk.Label(tab_stats, text="Задержка ML: —", bg="#ffffff", fg="#334155", font=("Segoe UI", 10), anchor="w")
        self.lbl_stat_lat.pack(fill=tk.X, pady=(3, 14))

        ttk.Separator(tab_stats, orient="horizontal").pack(fill=tk.X, pady=8)

        tk.Checkbutton(
            tab_stats,
            text="Определять эмоции (чуть медленнее на CPU)",
            variable=self.var_with_emotion,
            bg="#ffffff",
            anchor="w",
        ).pack(fill=tk.X, pady=3)
        tk.Checkbutton(
            tab_stats,
            text="Проверка живости (liveness check)",
            variable=self.var_with_liveness,
            bg="#ffffff",
            anchor="w",
        ).pack(fill=tk.X, pady=3)
        ttk.Separator(tab_stats, orient="horizontal").pack(fill=tk.X, pady=8)
        tk.Label(tab_stats, text="Голосовые уведомления", bg="#ffffff", font=("Segoe UI", 10, "bold"), anchor="w").pack(fill=tk.X, pady=(2, 4))
        tk.Checkbutton(
            tab_stats,
            text="Говорить при появлении: «Здравствуйте, имя»",
            variable=self.var_voice_greeting,
            bg="#ffffff",
            anchor="w",
        ).pack(fill=tk.X, pady=3)
        tk.Checkbutton(
            tab_stats,
            text="Говорить после ухода из зоны камеры: «До свидания, имя»",
            variable=self.var_voice_goodbye,
            bg="#ffffff",
            anchor="w",
        ).pack(fill=tk.X, pady=3)
        tk.Label(
            tab_stats,
            text="Уход фиксируется, если лицо не появляется в кадре 8 секунд. Для точного контроля выхода камера должна смотреть на проход.",
            bg="#ffffff",
            fg="#64748b",
            justify=tk.LEFT,
            wraplength=390,
        ).pack(fill=tk.X, pady=(2, 6))

        row_t = tk.Frame(tab_stats, bg="#ffffff", pady=6)
        row_t.pack(fill=tk.X)
        tk.Label(row_t, text="Начало дня (после — «Опоздал»):", bg="#ffffff").pack(side=tk.LEFT)
        tk.Entry(row_t, textvariable=self.var_start_time, width=8).pack(side=tk.RIGHT)

        row_d = tk.Frame(tab_stats, bg="#ffffff", pady=6)
        row_d.pack(fill=tk.X)
        tk.Label(row_d, text="Анти-спам одного лица (сек):", bg="#ffffff").pack(side=tk.LEFT)
        ttk.Spinbox(row_d, from_=3, to=120, width=6, textvariable=self.var_dedup_sec).pack(side=tk.RIGHT)

        tk.Label(
            tab_stats,
            text=f"\nФайлы сохраняются локально:\n• База лиц: {self.db_path}\n• Лог Excel: {self.csv_path}",
            bg="#f8fafc",
            fg="#475569",
            justify=tk.LEFT,
            padx=8,
            pady=8,
            font=("Consolas", 8),
        ).pack(fill=tk.X, pady=(16, 0))

    def _speech_worker(self) -> None:
        """Озвучивает события в отдельном потоке, не блокируя интерфейс камеры."""
        try:
            import pyttsx3  # type: ignore[import-untyped]
            engine = pyttsx3.init()
        except Exception:
            return
        while True:
            phrase = self._speech_queue.get()
            if phrase is None:
                self._speech_queue.task_done()
                return
            try:
                engine.say(phrase)
                engine.runAndWait()
            except Exception:
                pass
            finally:
                self._speech_queue.task_done()

    def _queue_speech(self, phrase: str, enabled: bool) -> None:
        if enabled and phrase.strip():
            self._speech_queue.put(phrase)

    # ------------------------------------------------------------------
    # РАБОТА КАМЕРЫ В ФОНОВОМ ПОТОКЕ (ОКНО НЕ ЗАВИСАЕТ!)
    # ------------------------------------------------------------------
    def start_camera(self) -> None:
        if self._running:
            return
        self._running = True
        self.btn_start.config(state=self.tk.DISABLED)
        self.btn_stop.config(state=self.tk.NORMAL)
        self.lbl_status.config(text="● Камера запущена (ML Live)", fg="#4ade80")
        self._worker_thread = threading.Thread(target=self._camera_worker, daemon=True)
        self._worker_thread.start()

    def stop_camera(self) -> None:
        self._running = False
        self.btn_start.config(state=self.tk.NORMAL)
        self.btn_stop.config(state=self.tk.DISABLED)
        self.lbl_status.config(text="● Камера выключена", fg="#fbbf24")

    def _camera_worker(self) -> None:
        cam_idx = int(self.var_camera_idx.get())
        cap = self.cv2.VideoCapture(cam_idx)
        if not cap.isOpened():
            self._event_queue.put({"type": "error", "message": f"Не удалось открыть камеру #{cam_idx}. Попробуйте другой индекс."})
            self._running = False
            return

        last_ml_ts = 0.0
        try:
            while self._running:
                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.05)
                    continue

                with self._frame_lock:
                    self._latest_frame = frame.copy()

                now = time.monotonic()
                # Прогоняем ML каждые 0.65 сек, чтобы видео шло плавно 30 FPS!
                if now - last_ml_ts >= 0.65:
                    last_ml_ts = now
                    t0 = time.perf_counter()
                    model = self.var_model_name.get()
                    res = self._ml_find_person(frame, self.faces_db, model_name=model, camera_id=f"cam-{cam_idx}")
                    latency_ms = (time.perf_counter() - t0) * 1000.0

                    emotion_str = ""
                    if res.status == "matched" and res.box is not None and self.var_with_emotion.get():
                        x, y, w, h = res.box.to_tuple()
                        crop = frame[max(0, y):max(0, y + h), max(0, x):max(0, x + w)]
                        crop_hash = hashlib.sha256(crop.tobytes()).hexdigest() if crop.size else ""
                        cache_key = (f"cam-{cam_idx}", crop_hash or str(res.name))
                        cached = self._emotion_cache.get(cache_key)
                        now_emotion = time.monotonic()
                        if cached and now_emotion - cached[0] < 2.0:
                            emotion_str = cached[1]
                        else:
                            emo = self._ml_analyze_emotion(
                                frame, camera_id=f"cam-{cam_idx}", face_box=res.box
                            )
                            emotion_str = emo.dominant_emotion if emo and emo.available else ""
                            self._emotion_cache[cache_key] = (now_emotion, emotion_str)
                        if len(self._emotion_cache) > 128:
                            oldest = min(self._emotion_cache, key=lambda key: self._emotion_cache[key][0])
                            self._emotion_cache.pop(oldest, None)
                    live_note = ""
                    if res.status in {"matched", "unknown"} and self.var_with_liveness.get():
                        lv = self._ml_liveness_check(frame, camera_id=f"cam-{cam_idx}")
                        if lv and not lv.is_live:
                            live_note = "SPOOF?"

                    box_tuple = (res.box.x, res.box.y, res.box.w, res.box.h) if res.box else None
                    result_dict = {
                        "type": "recognition",
                        "matched": bool(res.matched),
                        "name": res.name,
                        "confidence": float(res.confidence),
                        "status": str(res.status),
                        "box": box_tuple,
                        "emotion": emotion_str or live_note,
                        "latency_ms": latency_ms,
                        "camera_label": f"cam-{cam_idx}",
                    }
                    with self._frame_lock:
                        self._latest_result = result_dict
                    if res.status in {"matched", "unknown"}:
                        self._event_queue.put(result_dict)

                time.sleep(0.02)
        finally:
            cap.release()

    # ------------------------------------------------------------------
    # ОБНОВЛЕНИЕ ЭКРАНА В ГЛАВНОМ ПОТОКЕ TKINTER (~30 FPS)
    # ------------------------------------------------------------------
    def _ui_tick(self) -> None:
        # 1. Рисуем свежий кадр + рамку и русское имя прямо поверх Canvas
        with self._frame_lock:
            frame = self._latest_frame.copy() if self._latest_frame is not None else None
            res = dict(self._latest_result) if self._latest_result else None

        if frame is not None and self._running:
            cw = max(320, self.video_canvas.winfo_width())
            ch = max(240, self.video_canvas.winfo_height())
            fh, fw = frame.shape[:2]
            scale = min(cw / fw, ch / fh)
            nw, nh = max(1, int(fw * scale)), max(1, int(fh * scale))
            resized = self.cv2.resize(frame, (nw, nh))

            if self._pil_image is not None and self._pil_imagetk is not None:
                rgb = self.cv2.cvtColor(resized, self.cv2.COLOR_BGR2RGB)
                photo = self._pil_imagetk.PhotoImage(image=self._pil_image.fromarray(rgb))
            else:
                photo = self.tk.PhotoImage(data=bgr_to_ppm_bytes(resized))

            self._tk_photo_ref = photo
            self.video_canvas.delete("all")
            ox = (cw - nw) // 2
            oy = (ch - nh) // 2
            self.video_canvas.create_image(ox, oy, anchor=self.tk.NW, image=photo)

            if res and res.get("box"):
                bx, by, bw, bh = res["box"]
                x1 = ox + int(bx * scale)
                y1 = oy + int(by * scale)
                x2 = x1 + int(bw * scale)
                y2 = y1 + int(bh * scale)
                color = "#22c55e" if res["matched"] else "#ef4444"
                self.video_canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=3)

                label = (
                    f"{res['name']} ({round(res['confidence'] * 100)}%)"
                    if res["matched"]
                    else "Неизвестное лицо"
                )
                if res.get("emotion"):
                    label += f" · {res['emotion']}"
                self.video_canvas.create_rectangle(x1, max(0, y1 - 26), x1 + len(label) * 8 + 16, y1, fill=color, outline="")
                self.video_canvas.create_text(
                    x1 + 8,
                    max(13, y1 - 13),
                    text=label,
                    anchor=self.tk.W,
                    fill="#ffffff",
                    font=("Segoe UI", 10, "bold"),
                )

        # 2. Обрабатываем события из фонового потока
        while not self._event_queue.empty():
            ev = self._event_queue.get_nowait()
            if ev.get("type") == "error":
                self.stop_camera()
                self.messagebox.showerror("Ошибка камеры", ev["message"])
                continue

            self._last_latency_ms = ev.get("latency_ms", 0.0)
            key = ev["name"] if ev["matched"] and ev["name"] else "__unknown__"
            now_m = time.monotonic()
            if ev["matched"] and ev.get("name"):
                person_name = str(ev["name"]).strip()
                self._presence_last_seen[person_name] = now_m
                if person_name not in self._present_names:
                    self._present_names.add(person_name)
                    self._queue_speech(
                        f"Здравствуйте, {person_name}",
                        bool(self.var_voice_greeting.get()),
                    )
            dedup = max(1, int(self.var_dedup_sec.get()))
            if now_m - self._last_seen_by_name.get(key, 0.0) < dedup:
                self._refresh_stats()
                continue
            self._last_seen_by_name[key] = now_m

            start_h, start_m = self._parse_start_time()
            dt = datetime.now()
            row = format_event_row(dt, ev["matched"], ev["name"], ev["confidence"], ev.get("emotion", ""), start_h, start_m)
            self.log_tree.insert("", 0, values=row)

            if ev["matched"] and ev["name"]:
                self._came_today.add(ev["name"])
                if row[2] == "Опоздал":
                    self._late_today.add(ev["name"])
                self.lbl_last_detect.config(text=f"✅ {ev['name']} ({row[3]})", fg="#15803d")
            else:
                self._unknown_count += 1
                self.lbl_last_detect.config(text="⚠️ Неизвестное лицо", fg="#dc2626")

            append_attendance_csv(
                self.csv_path,
                dt.strftime("%Y-%m-%d %H:%M:%S"),
                row[1],
                row[2],
                ev["confidence"] * 100.0,
                ev.get("emotion", ""),
                ev.get("camera_label", "cam-0"),
            )
            self._refresh_stats()

        # Если человек больше не появляется в кадре, фиксируем выход из зоны наблюдения.
        now_presence = time.monotonic()
        for person_name, last_seen in list(self._presence_last_seen.items()):
            if now_presence - last_seen >= 8.0:
                self._presence_last_seen.pop(person_name, None)
                self._present_names.discard(person_name)
                self._queue_speech(
                    f"До свидания, {person_name}",
                    bool(self.var_voice_goodbye.get()),
                )

        self.root.after(33, self._ui_tick)

    # ------------------------------------------------------------------
    # ДОБАВЛЕНИЕ / УДАЛЕНИЕ ЛЮДЕЙ В БАЗЕ
    # ------------------------------------------------------------------
    def _enroll_frame(self, frame: Any) -> None:
        name = self.simpledialog.askstring("Новый человек", "Введите Имя и Фамилию (например: Александр Иванов):", parent=self.root)
        if not name or not name.strip():
            return
        res = self._ml_add_person(name.strip(), frame, self.faces_db, model_name=self.var_model_name.get())
        if not res.get("added"):
            self.messagebox.showwarning("Лицо не добавлено", str(res.get("error", "Лицо не найдено или кадр размыт.")))
            return
        self._ml_save_db(self.faces_db, self.db_path)
        self._refresh_people_list()
        self._refresh_stats()
        warn = res.get("doppelganger_warning")
        msg = f"Человек «{name.strip()}» добавлен! Всего фото-эталонов: {res.get('reference_count', 1)}."
        if warn:
            msg += f"\n⚠️ Внимание: очень похож на {warn}."
        self.messagebox.showinfo("Готово", msg)

    def add_person_from_camera(self) -> None:
        with self._frame_lock:
            frame = self._latest_frame.copy() if self._latest_frame is not None else None
        if frame is None:
            self.messagebox.showinfo("Камера выключена", "Сначала нажмите «▶ Запустить камеру», чтобы сделать снимок лица.")
            return
        self._enroll_frame(frame)

    def add_person_from_file(self) -> None:
        file_path = self.filedialog.askopenfilename(
            title="Выберите фото лица",
            filetypes=[("Изображения", "*.jpg *.jpeg *.png *.bmp *.webp"), ("Все файлы", "*.*")],
        )
        if not file_path:
            return
        # Читаем через numpy.fromfile, чтобы на Windows работали русские пути к файлам!
        raw = self.np.fromfile(file_path, dtype=self.np.uint8)
        frame = self.cv2.imdecode(raw, self.cv2.IMREAD_COLOR)
        if frame is None:
            self.messagebox.showerror("Ошибка файла", "Не удалось прочитать изображение.")
            return
        self._enroll_frame(frame)

    def delete_selected_person(self) -> None:
        sel = self.people_tree.selection()
        if not sel:
            self.messagebox.showinfo("Удаление", "Сначала выберите человека в списке.")
            return
        name = str(self.people_tree.item(sel[0], "values")[0])
        if not self.messagebox.askyesno("Подтверждение", f"Удалить «{name}» из локальной базы лиц?"):
            return
        self._ml_delete_person(name, self.faces_db)
        self._ml_save_db(self.faces_db, self.db_path)
        self._refresh_people_list()
        self._refresh_stats()

    def _refresh_people_list(self) -> None:
        self.people_tree.delete(*self.people_tree.get_children())
        for person in self._ml_list_people(self.faces_db):
            self.people_tree.insert("", self.tk.END, values=(person["name"], person.get("reference_count", 1)))

    def _refresh_stats(self) -> None:
        total = len(self.faces_db)
        self.lbl_stat_db.config(text=f"Людей в базе: {total}")
        self.lbl_stat_came.config(text=f"Пришли сегодня: {len(self._came_today)}")
        self.lbl_stat_late.config(text=f"Опоздали сегодня: {len(self._late_today)}")
        self.lbl_stat_unk.config(text=f"Неизвестных лиц: {self._unknown_count}")
        lat_txt = f"{self._last_latency_ms:.0f} мс" if self._last_latency_ms > 0 else "—"
        self.lbl_stat_lat.config(text=f"Задержка ML (последний кадр): {lat_txt}")

    def _parse_start_time(self) -> Tuple[int, int]:
        try:
            hh, mm = self.var_start_time.get().strip().split(":")
            return int(hh), int(mm)
        except Exception:
            return 8, 30

    def _show_csv_path(self) -> None:
        self.messagebox.showinfo(
            "Журнал посещений для Excel",
            f"Все события автоматически сохраняются в файл:\n\n{self.csv_path}\n\nЕго можно сразу открыть в Microsoft Excel.",
        )

    def _on_close(self) -> None:
        self.stop_camera()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def launch_desktop_gui() -> None:
    """Точка входа: проверяет и при необходимости устанавливает ML-зависимости."""
    from backend.dependency_setup import ensure_required_ml_dependencies

    ensure_required_ml_dependencies(log_callback=print)
    app = CerberusDesktopApp()
    app.run()


if __name__ == "__main__":
    launch_desktop_gui()
