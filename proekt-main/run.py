"""
Единая точка запуска ВСЕГО проекта FaceAccess (`run.py`).
=========================================================

Зачем нужен этот файл (простыми словами):
Кладётся в самый корень репозитория (рядом с папками `frontend/`, `face_recognizer/` и `backend/`).
После этого ВСЁ приложение (и красивый фронтенд Ильи, и бэкенд, и нейросеть Александра)
запускается ОДНОЙ командой в терминале:

    python run.py

Полезные флаги:
    python run.py --port 5000 --host 127.0.0.1
    python run.py --no-warmup     # Быстрый старт без прогрева нейросети (удобно при разработке)
"""

from __future__ import annotations

import argparse
import logging

from backend.app import create_app
from backend.config import get_config


def main() -> None:
    parser = argparse.ArgumentParser(description="Запуск FaceAccess (Веб-версия или временное настольное окно --gui)")
    parser.add_argument("--gui", action="store_true", help="Открыть удобное настольное диалоговое окно (работает без сайта и БД!)")
    parser.add_argument("--host", default=None, help="IP-адрес сервера (по умолчанию из .env или 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Порт сервера (по умолчанию из .env или 5000)")
    parser.add_argument(
        "--no-warmup",
        action="store_true",
        help="Не прогревать нейросеть на старте (экономит ~3 сек при перезапусках)",
    )
    args = parser.parse_args()

    if args.gui:
        from desktop_app import launch_desktop_gui

        launch_desktop_gui()
        return

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    cfg = get_config()
    app = create_app(config=cfg)

    if not args.no_warmup:
        print("⏳ Прогреваем нейросеть face_recognizer...")
        try:
            ml = app.extensions["faceaccess_ml"]
            warm = ml.warmup()
            print(f"✅ Нейросеть прогрета за {warm.get('warmup_ms', 0)} мс")
        except Exception as exc:
            print(f"⚠️ Прогрев пропущен ({exc}) — нейросеть загрузится при первом кадре.")

    host = args.host or cfg.host
    port = args.port or cfg.port

    print("\n" + "=" * 64)
    print(f"🚀 FaceAccess запущен! Откройте в браузере: http://{host}:{port}/")
    print(f"📁 Папка фронтенда: {cfg.frontend_dir} ({'найдена' if cfg.frontend_dir.exists() else 'НЕ НАЙДЕНА!'})")
    print(f"🗄️  База данных:     {cfg.db_backend.upper()} ({cfg.sqlite_path})")
    print(f"🔐 Шифрование лиц:  {'AES-256-GCM (включено)' if cfg.use_aes_encryption else 'JSON (задайте FACECORE_AES_KEY в .env для 152-ФЗ)'}")
    print("=" * 64 + "\n")

    app.run(host=host, port=port, debug=cfg.debug)


if __name__ == "__main__":
    main()
