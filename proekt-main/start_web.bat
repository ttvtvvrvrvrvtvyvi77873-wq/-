@echo off
setlocal
cd /d "%~dp0"
title Cerberus - веб-портал

if not exist ".venv\Scripts\python.exe" (
  echo [ОШИБКА] Окружение проекта не найдено.
  echo Сначала запустите install_windows.bat.
  pause
  exit /b 1
)

echo Запуск Cerberus Web...
echo Адрес: http://127.0.0.1:5000
echo Для остановки нажмите Ctrl+C.
start "" powershell.exe -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process 'http://127.0.0.1:5000'"
".venv\Scripts\python.exe" run.py --host 127.0.0.1 --port 5000 --no-warmup
if errorlevel 1 (
  echo.
  echo [ОШИБКА] Сервер завершился с ошибкой. Проверьте сообщения выше.
  pause
)
