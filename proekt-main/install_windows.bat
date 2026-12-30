@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Cerberus - установка

echo ==============================================================
echo   CERBERUS - УСТАНОВКА ПРОЕКТА
echo ==============================================================
echo.
echo Установщик создаст .venv и установит зависимости проекта.
echo Вывод pip не скрывается: ход загрузки и ошибки будут видны.
echo.

if not exist "run.py" (
  echo [ОШИБКА] Не найден run.py. Распакуйте архив целиком и запустите
  echo install_windows.bat из корня папки proekt-main.
  pause
  exit /b 1
)

if not defined OS (
  echo [ОШИБКА] Не удалось определить операционную систему.
  pause
  exit /b 1
)
if /i not "%OS%"=="Windows_NT" (
  echo [ОШИБКА] Этот установщик предназначен для Windows.
  pause
  exit /b 1
)

set "PYTHON_EXE="
where py.exe >nul 2>&1
if not errorlevel 1 (
  py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,11) else 1)" >nul 2>&1
  if not errorlevel 1 for /f "delims=" %%P in ('py -3.11 -c "import sys; print(sys.executable)"') do set "PYTHON_EXE=%%P"
)

if not defined PYTHON_EXE (
  for /f "delims=" %%P in ('where python.exe 2^>nul') do (
    "%%P" -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,11) else 1)" >nul 2>&1
    if not errorlevel 1 if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
  )
)

if not defined PYTHON_EXE if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" (
  "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,11) else 1)" >nul 2>&1
  if not errorlevel 1 set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
)

if not defined PYTHON_EXE (
  where winget.exe >nul 2>&1
  if not errorlevel 1 (
    echo Python 3.11 не найден. Попытка установки через Windows Package Manager...
    winget install --id Python.Python.3.11 --exact --scope user --silent --accept-package-agreements --accept-source-agreements
    if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
  )
)

if not defined PYTHON_EXE (
  echo [ОШИБКА] Python 3.11 x64 не найден или не удалось установить.
  echo Установите Python 3.11 x64 с https://www.python.org/downloads/
  echo Затем повторно запустите install_windows.bat.
  pause
  exit /b 1
)

echo [1/5] Python найден: "%PYTHON_EXE%"
if not exist ".venv\Scripts\python.exe" (
  echo [2/5] Создание виртуального окружения...
  "%PYTHON_EXE%" -m venv .venv
  if errorlevel 1 goto :FAIL
) else (
  echo [2/5] Используется существующее окружение .venv
)

echo [3/5] Обновление pip...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :FAIL

echo.
echo [4/5] Установка зависимостей из requirements.txt
echo Это может занять время: TensorFlow и DeepFace - крупные пакеты.
".venv\Scripts\python.exe" -m pip install --prefer-binary --progress-bar on -r requirements.txt
if errorlevel 1 goto :FAIL

echo.
echo [5/5] Проверка ключевых модулей...
".venv\Scripts\python.exe" -c "import importlib.util,sys; names=['cv2','numpy','PIL','flask','psutil','insightface','onnxruntime','deepface','tensorflow','tf_keras','cryptography','pyttsx3']; missing=[n for n in names if importlib.util.find_spec(n) is None]; print('Не найдены:', ', '.join(missing) if missing else 'нет'); sys.exit(bool(missing))"
if errorlevel 1 goto :FAIL

echo.
echo Установка Python-зависимостей завершена успешно.
echo.
choice /C YN /N /M "Собрать настольную программу Cerberus.exe сейчас? [Y/N] "
if errorlevel 2 goto :DONE
if errorlevel 1 (
  if not exist "cpp_app\build_windows.bat" (
    echo [ОШИБКА] Не найден cpp_app\build_windows.bat
    goto :FAIL
  )
  call "cpp_app\build_windows.bat"
  if errorlevel 1 goto :FAIL
)

:DONE
echo.
echo ==============================================================
echo   ГОТОВО!
echo   Веб-портал: запустите start_web.bat
echo   Окружение:  .venv
echo ==============================================================
pause
exit /b 0

:FAIL
echo.
echo [ОШИБКА] Установка не завершена. Прочитайте сообщения выше.
echo Исправьте указанную проблему и запустите install_windows.bat повторно.
pause
exit /b 1
