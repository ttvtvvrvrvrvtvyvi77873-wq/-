@echo off
setlocal

echo ==============================================================
echo   Cerberus v5.0.0 Builder (Control Plane + Web Data Plane)
echo ==============================================================
echo.

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "REPO_ROOT=%%~fI"
set "OUT_EXE=%REPO_ROOT%\Cerberus.exe"
set "ICO_FILE=%SCRIPT_DIR%assets\cerberus.ico"
set "RC_FILE=%SCRIPT_DIR%assets\app_icon.rc"
set "RES_FILE=%SCRIPT_DIR%assets\app_icon.res"

echo [1/5] Locating real Python and pre-installing Cerberus libraries...
set "PY_CMD="
set "PY_ARGS="

if exist "%REPO_ROOT%\.venv\Scripts\python.exe" set "PY_CMD=%REPO_ROOT%\.venv\Scripts\python.exe"
if not defined PY_CMD if exist "%REPO_ROOT%\venv\Scripts\python.exe" set "PY_CMD=%REPO_ROOT%\venv\Scripts\python.exe"

if not defined PY_CMD (
    for /f "delims=" %%P in ('where python.exe 2^>nul') do (
        echo %%P | findstr /i "WindowsApps" >nul
        if errorlevel 1 (
            if not defined PY_CMD set "PY_CMD=%%P"
        )
    )
)

if not defined PY_CMD (
    for %%V in (Python311 Python310) do (
        if not defined PY_CMD if exist "%LOCALAPPDATA%\Programs\Python\%%V\python.exe" set "PY_CMD=%LOCALAPPDATA%\Programs\Python\%%V\python.exe"
    )
)

if not defined PY_CMD (
    for %%V in (Python311 Python310) do (
        if not defined PY_CMD if exist "C:\%%V\python.exe" set "PY_CMD=C:\%%V\python.exe"
    )
)

if not defined PY_CMD (
    where py.exe >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=py.exe"
        set "PY_ARGS=-3.11"
    )
)

if not defined PY_CMD (
    echo     [!] Python 3 was not found on this PC.
    echo     [!] Download Python 3.10+ from https://www.python.org/downloads/
    echo         and check "Add python.exe to PATH", then run build_windows.bat again.
    goto :SKIP_PY_SETUP
)

echo     Found Python: %PY_CMD% %PY_ARGS%
"%PY_CMD%" %PY_ARGS% -c "import sys; raise SystemExit(0 if sys.version_info[:2] in ((3,10),(3,11)) else 1)" >nul 2>&1
if errorlevel 1 (
    where py.exe >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=py.exe"
        set "PY_ARGS=-3.11"
        "py.exe" -3.11 -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3,11) else 1)" >nul 2>&1
        if not errorlevel 1 if exist "%REPO_ROOT%\.venv\Scripts\python.exe" rmdir /s /q "%REPO_ROOT%\.venv"
    )
)
"%PY_CMD%" %PY_ARGS% -c "import sys; raise SystemExit(0 if sys.version_info[:2] in ((3,10),(3,11)) else 1)" >nul 2>&1
if errorlevel 1 (
    echo     [ERROR] DeepFace/TensorFlow require Python 3.10 or 3.11.
    echo     [ERROR] Install Python 3.11 and run this builder again.
    exit /b 1
)
if not exist "%REPO_ROOT%\.venv\Scripts\python.exe" (
    echo     Creating project virtual environment...
    "%PY_CMD%" %PY_ARGS% -m venv "%REPO_ROOT%\.venv"
    if errorlevel 1 (
        echo     [ERROR] Could not create the project virtual environment.
        exit /b 1
    )
)
set "PY_CMD=%REPO_ROOT%\.venv\Scripts\python.exe"
set "PY_ARGS="
"%PY_CMD%" %PY_ARGS% -c "import importlib.util; from importlib.metadata import version; names=['cv2','numpy','PIL','flask','psutil','insightface','onnxruntime','deepface','tensorflow','tf_keras','cryptography','pyttsx3']; missing=[n for n in names if importlib.util.find_spec(n) is None]; assert not missing, missing; assert version('deepface') == '0.0.93' and version('tensorflow') == '2.16.2' and version('tf-keras') == '2.16.0'" >nul 2>&1
if not errorlevel 1 (
    echo     [OK] The complete Cerberus runtime from requirements.txt is already installed.
    goto :CHECK_YDB
)

echo     Installing the complete pinned runtime from requirements.txt...
echo     (TensorFlow and DeepFace are large packages; this is performed once by the builder.)
if not exist "%REPO_ROOT%\requirements.txt" (
    echo     [ERROR] requirements.txt was not found in the project root.
    exit /b 1
)
"%PY_CMD%" %PY_ARGS% -m pip install --prefer-binary --disable-pip-version-check --progress-bar on -r "%REPO_ROOT%\requirements.txt"
if errorlevel 1 (
    echo     [ERROR] Dependency installation failed. Review the pip output above.
    exit /b 1
)
"%PY_CMD%" %PY_ARGS% -c "import importlib.util; from importlib.metadata import version; names=['cv2','numpy','PIL','flask','psutil','insightface','onnxruntime','deepface','tensorflow','tf_keras','cryptography','pyttsx3']; missing=[n for n in names if importlib.util.find_spec(n) is None]; assert not missing, missing; assert version('deepface') == '0.0.93' and version('tensorflow') == '2.16.2' and version('tf-keras') == '2.16.0'" >nul 2>&1
if errorlevel 1 (
    echo     [ERROR] Runtime verification failed after installation.
    exit /b 1
)
echo     [OK] The complete pinned Cerberus runtime is ready.

:CHECK_YDB
if /i not "%DB_BACKEND%"=="yandex_ydb" goto :GEN_ICON
"%PY_CMD%" %PY_ARGS% -c "import ydb, ydb.iam, jwt, cryptography" >nul 2>&1
if not errorlevel 1 (
    echo     [OK] Yandex Cloud YDB SDK is ready!
    goto :GEN_ICON
)
echo     Installing Yandex Cloud YDB SDK: ydb[yc], pyjwt, cryptography...
"%PY_CMD%" %PY_ARGS% -m pip install --prefer-binary --disable-pip-version-check "ydb[yc]" pyjwt cryptography
if errorlevel 1 (
    echo     [info] Retrying base ydb + pyjwt + cryptography install...
    "%PY_CMD%" %PY_ARGS% -m pip install --prefer-binary --disable-pip-version-check ydb pyjwt cryptography
)
"%PY_CMD%" %PY_ARGS% -c "import ydb, ydb.iam, jwt, cryptography" >nul 2>&1
if not errorlevel 1 goto :YDB_OK
echo     [warn] Yandex YDB SDK optional install skipped. Later run: pip install "ydb[yc]" pyjwt cryptography
goto :GEN_ICON

:YDB_OK
echo     [OK] Yandex Cloud YDB SDK installed successfully!

:GEN_ICON
echo.
echo [2/5] Generating Cerberus icon (cerberus.ico)...
"%PY_CMD%" %PY_ARGS% "%SCRIPT_DIR%scripts\generate_icon.py" "%ICO_FILE%"
goto :FIND_COMPILER

:SKIP_PY_SETUP
echo.
echo [2/5] Skipping icon generation (Python not installed yet).

:FIND_COMPILER
echo.
echo [3/5] Searching for C++17 compiler (MinGW g++, CMake, or Visual Studio)...

set "GPP_BIN="
set "WINDRES_BIN="
where g++ >nul 2>&1
if not errorlevel 1 set "GPP_BIN=g++"
if not defined GPP_BIN if exist "C:\msys64\ucrt64\bin\g++.exe" set "GPP_BIN=C:\msys64\ucrt64\bin\g++.exe"
if not defined GPP_BIN if exist "C:\msys64\mingw64\bin\g++.exe" set "GPP_BIN=C:\msys64\mingw64\bin\g++.exe"
if not defined GPP_BIN if exist "C:\mingw64\bin\g++.exe" set "GPP_BIN=C:\mingw64\bin\g++.exe"
if not defined GPP_BIN if exist "C:\MinGW\bin\g++.exe" set "GPP_BIN=C:\MinGW\bin\g++.exe"
if not defined GPP_BIN if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\g++.exe" set "GPP_BIN=%LOCALAPPDATA%\Microsoft\WinGet\Links\g++.exe"

if defined GPP_BIN goto :BUILD_MINGW

set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
set "VS_PATH="
if exist "%VSWHERE%" (
    for /f "usebackq tokens=*" %%I in (\`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath\`) do set "VS_PATH=%%I"
)
if defined VS_PATH goto :BUILD_MSVC

where winget.exe >nul 2>&1
if not errorlevel 1 (
    echo     No C++ toolchain found. Installing the MinGW toolchain with winget...
    winget install -e --id BrechtSanders.WinLibs.POSIX.UCRT --scope user --silent --accept-package-agreements --accept-source-agreements
    if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\g++.exe" set "GPP_BIN=%LOCALAPPDATA%\Microsoft\WinGet\Links\g++.exe"
    if not defined GPP_BIN if exist "C:\msys64\ucrt64\bin\g++.exe" set "GPP_BIN=C:\msys64\ucrt64\bin\g++.exe"
    if not defined GPP_BIN if exist "C:\msys64\mingw64\bin\g++.exe" set "GPP_BIN=C:\msys64\mingw64\bin\g++.exe"
)
if defined GPP_BIN goto :BUILD_MINGW

echo.
echo [!] A C++17 compiler is required to build Cerberus.exe.
echo     Install Visual Studio 2022 Build Tools (Desktop development with C++)
echo     or WinLibs MinGW, then run this builder again.
echo.
pause
exit /b 1

:BUILD_MINGW
echo     Found MinGW g++: %GPP_BIN%
for %%D in ("%GPP_BIN%") do set "GPP_DIR=%%~dpD"
if exist "%GPP_DIR%windres.exe" (
    set "WINDRES_BIN=%GPP_DIR%windres.exe"
) else (
    where windres >nul 2>&1
    if not errorlevel 1 set "WINDRES_BIN=windres"
)

set "RES_ARG="
if not defined WINDRES_BIN goto :MINGW_COMPILE
if not exist "%ICO_FILE%" goto :MINGW_COMPILE

echo     Embedding icon resource...
pushd "%SCRIPT_DIR%assets"
"%WINDRES_BIN%" "app_icon.rc" -O coff -o "app_icon.res"
set "WERR=%errorlevel%"
popd
if "%WERR%"=="0" set "RES_ARG=%RES_FILE%"

:MINGW_COMPILE
echo     Compiling Cerberus.exe (C++17 + GDI+ smooth UI)...
if defined RES_ARG (
    "%GPP_BIN%" -std=c++17 -O2 -finput-charset=UTF-8 -DUNICODE -D_UNICODE -mwindows -municode -static-libgcc -static-libstdc++ -I"%SCRIPT_DIR%src" "%SCRIPT_DIR%src\main.cpp" "%SCRIPT_DIR%src\python_bridge.cpp" "%RES_ARG%" -lgdiplus -lcomdlg32 -lole32 -ldwmapi -lshell32 -lgdi32 -luser32 -o "%OUT_EXE%"
) else (
    "%GPP_BIN%" -std=c++17 -O2 -finput-charset=UTF-8 -DUNICODE -D_UNICODE -mwindows -municode -static-libgcc -static-libstdc++ -I"%SCRIPT_DIR%src" "%SCRIPT_DIR%src\main.cpp" "%SCRIPT_DIR%src\python_bridge.cpp" -lgdiplus -lcomdlg32 -lole32 -ldwmapi -lshell32 -lgdi32 -luser32 -o "%OUT_EXE%"
)
if errorlevel 1 (
    echo [ERROR] g++ compilation failed. See messages above.
    pause
    exit /b 1
)
goto :MAKE_SHORTCUT

:BUILD_CMAKE
echo     Found CMake: %CMAKE_BIN%
"%CMAKE_BIN%" -S "%SCRIPT_DIR%." -B "%SCRIPT_DIR%build"
if errorlevel 1 (
    echo [ERROR] CMake configure failed. Make sure Visual Studio C++ or MinGW is installed.
    pause
    exit /b 1
)
"%CMAKE_BIN%" --build "%SCRIPT_DIR%build" --config Release
if errorlevel 1 (
    echo [ERROR] CMake build failed.
    pause
    exit /b 1
)
if exist "%SCRIPT_DIR%build\Release\Cerberus.exe" copy /Y "%SCRIPT_DIR%build\Release\Cerberus.exe" "%OUT_EXE%" >nul
if exist "%SCRIPT_DIR%build\Cerberus.exe" copy /Y "%SCRIPT_DIR%build\Cerberus.exe" "%OUT_EXE%" >nul
if not exist "%OUT_EXE%" (
    echo [ERROR] Cerberus.exe was not produced by CMake.
    pause
    exit /b 1
)
goto :MAKE_SHORTCUT

:BUILD_MSVC
set "VS_PATH="
for /f "usebackq tokens=*" %%I in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VS_PATH=%%I"
if not defined VS_PATH (
    echo [!] Visual Studio found, but C++ desktop workload is missing.
    echo     Install MinGW via: winget install -e --id BrechtSanders.WinLibs.POSIX.UCRT
    pause
    exit /b 1
)
echo     Found Visual Studio C++: %VS_PATH%
call "%VS_PATH%\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 (
    echo [ERROR] Failed to initialize vcvars64.bat.
    pause
    exit /b 1
)
set "RES_MSVC="
if exist "%ICO_FILE%" (
    pushd "%SCRIPT_DIR%assets"
    rc /nologo /fo "app_icon.res" "app_icon.rc"
    if not errorlevel 1 set "RES_MSVC=%RES_FILE%"
    popd
)
if defined RES_MSVC (
    cl /nologo /std:c++17 /O2 /EHsc /utf-8 /DUNICODE /D_UNICODE /I"%SCRIPT_DIR%src" "%SCRIPT_DIR%src\main.cpp" "%SCRIPT_DIR%src\python_bridge.cpp" "%RES_MSVC%" /Fe:"%OUT_EXE%" /link /SUBSYSTEM:WINDOWS gdiplus.lib comdlg32.lib ole32.lib dwmapi.lib shell32.lib gdi32.lib user32.lib
) else (
    cl /nologo /std:c++17 /O2 /EHsc /utf-8 /DUNICODE /D_UNICODE /I"%SCRIPT_DIR%src" "%SCRIPT_DIR%src\main.cpp" "%SCRIPT_DIR%src\python_bridge.cpp" /Fe:"%OUT_EXE%" /link /SUBSYSTEM:WINDOWS gdiplus.lib comdlg32.lib ole32.lib dwmapi.lib shell32.lib gdi32.lib user32.lib
)
if errorlevel 1 (
    echo [ERROR] MSVC cl.exe compilation failed.
    pause
    exit /b 1
)
goto :MAKE_SHORTCUT

:MAKE_SHORTCUT
echo.
echo [4/5] Build succeeded: %OUT_EXE%
echo [5/5] Creating Desktop shortcut "Cerberus"...
cscript //nologo "%SCRIPT_DIR%scripts\create_shortcut.vbs" "%OUT_EXE%" "%REPO_ROOT%"

echo.
echo ==============================================================
echo   DONE! OpenCV + Cerberus.exe are ready.
echo   Double-click "Cerberus" on your Desktop!
echo ==============================================================
pause
exit /b 0
