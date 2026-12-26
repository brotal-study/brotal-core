@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
title Brotal - Actualizador seguro

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
cd /d "%ROOT_DIR%"

REM --- Verificar Python 3.11+ ---
set "PY_CMD="
set "PY_OLD="

python --version >nul 2>&1
if errorlevel 1 goto :try_py_launcher
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 (
    set "PY_OLD=1"
    goto :try_py_launcher
)
set "PY_CMD=python"
goto :python_ok

:try_py_launcher
py -3 --version >nul 2>&1
if errorlevel 1 goto :python_missing
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 (
    set "PY_OLD=1"
    goto :python_missing
)
set "PY_CMD=py -3"
goto :python_ok

:python_missing
echo.
echo ============================================================
if defined PY_OLD (
    echo   Tu version de Python es demasiado antigua.
    echo   Brotal necesita Python 3.11 o superior.
) else (
    echo   No se encontro Python en tu computador.
    echo   Brotal necesita Python 3.11 o superior para actualizarse.
)
echo ============================================================
echo   Descargalo gratis en: https://www.python.org/downloads/
echo   (Marca "Add python.exe to PATH" al instalar en Windows.)
echo ============================================================
echo.
pause
exit /b 1

:python_ok
if not exist "%ROOT_DIR%\scripts\update_brotal.py" (
    echo.
    echo [ERROR] No se encontro scripts\update_brotal.py en esta carpeta.
    pause
    exit /b 1
)

REM --- Si Brotal esta abierto, ofrecer cerrarlo antes de tocar archivos ---
set "IS_RUNNING=0"
%PY_CMD% -c "import urllib.request,sys; running=False; exec('for u in (\"http://127.0.0.1:8000/health\",\"http://localhost:5173\"):\n try:\n  urllib.request.urlopen(u,timeout=0.8).close(); running=True; break\n except Exception:\n  pass\n'); sys.exit(0 if running else 1)" >nul 2>&1
if not errorlevel 1 set "IS_RUNNING=1"

if "!IS_RUNNING!"=="1" (
    echo.
    echo ============================================================
    echo   Brotal esta abierto en este momento.
    echo   En Windows es importante cerrarlo antes de actualizar
    echo   para evitar archivos bloqueados.
    echo ============================================================
    set "CLOSE_ANS="
    set /p "CLOSE_ANS=  Quieres intentar cerrar Brotal automaticamente ahora? [S/n]: "
    if /i "!CLOSE_ANS!"=="n" (
        echo   Cancelado. Cierra iniciar-brotal.bat manualmente y vuelve a ejecutar actualizar-brotal.bat.
        pause
        exit /b 2
    )
    if /i "!CLOSE_ANS!"=="no" (
        echo   Cancelado. Cierra iniciar-brotal.bat manualmente y vuelve a ejecutar actualizar-brotal.bat.
        pause
        exit /b 2
    )
    taskkill /FI "WINDOWTITLE eq Brotal-Frontend*" /T /F >nul 2>&1
    taskkill /FI "WINDOWTITLE eq Brotal-Backend*" /T /F >nul 2>&1
    %PY_CMD% -c "import time; time.sleep(2)" >nul 2>&1
)

REM --- Copiar actualizador a TEMP y ejecutar dentro de bloque (...) ---
REM Un bloque (...) en cmd.exe se lee completo en memoria antes de ejecutarse,
REM evitando errores si actualizar-brotal.bat se actualiza a si mismo.
set "UPDATER_TMP=%TEMP%\brotal_updater_%RANDOM%_%RANDOM%.py"
copy /Y "%ROOT_DIR%\scripts\update_brotal.py" "%UPDATER_TMP%" >nul
if errorlevel 1 (
    echo [ERROR] No se pudo preparar el actualizador temporal en %TEMP%.
    pause
    exit /b 1
)

(
    %PY_CMD% "!UPDATER_TMP!" --root "!ROOT_DIR!" %*
    set "UPD_ERR=!ERRORLEVEL!"
    del /f /q "!UPDATER_TMP!" >nul 2>&1
    echo.
    pause
    exit /b !UPD_ERR!
)
