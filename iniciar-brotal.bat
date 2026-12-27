@echo off
setlocal EnableExtensions
chcp 65001 >nul
title Brotal - Lanzador

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "BACKEND_DIR=%ROOT_DIR%\backend"
set "FRONTEND_DIR=%ROOT_DIR%\frontend"
set "VENV_DIR=%BACKEND_DIR%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "STARTED_BACKEND="
set "STARTED_FRONTEND="
set "BROTAL_VER="
if exist "%ROOT_DIR%\VERSION" set /p BROTAL_VER=<"%ROOT_DIR%\VERSION"

cd /d "%ROOT_DIR%"

echo ============================================================
if defined BROTAL_VER (
    echo   Iniciando Brotal v%BROTAL_VER% (Local-First · Costo $0^)
) else (
    echo   Iniciando Brotal (Local-First · Costo $0^)
)
echo ============================================================
echo.
echo [1/4] Verificando Python y Node.js...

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
    echo   Brotal necesita Python 3.11 o superior para funcionar.
)
echo ============================================================
echo.
echo   1. Descargalo gratis aqui:
echo      https://www.python.org/downloads/
echo.
echo   2. MUY IMPORTANTE al instalar en Windows:
echo      Marca la casilla "Add python.exe to PATH" abajo en la
echo      primera pantalla del instalador antes de dar a Install Now.
echo.
echo   3. Al terminar, cierra esta ventana y haz doble clic
echo      nuevamente en iniciar-brotal.bat.
echo ============================================================
echo.
pause
exit /b 1

:python_ok

REM --- Verificar Node.js 20+ y npm ---
where node >nul 2>&1
if errorlevel 1 goto :node_missing
where npm >nul 2>&1
if errorlevel 1 goto :node_missing
node -e "process.exit(Number(process.versions.node.split('.')[0]) >= 20 ? 0 : 1)" >nul 2>&1
if errorlevel 1 goto :node_old
goto :node_ok

:node_missing
echo.
echo ============================================================
echo   No se encontro Node.js en tu computador.
echo   Brotal necesita Node.js (version LTS) para abrir la app.
echo ============================================================
echo.
echo   1. Descargalo gratis aqui (elige el boton "LTS"):
echo      https://nodejs.org/
echo.
echo   2. Instala con "Siguiente -> Siguiente" hasta finalizar.
echo.
echo   3. Al terminar, cierra esta ventana y haz doble clic
echo      nuevamente en iniciar-brotal.bat.
echo ============================================================
echo.
pause
exit /b 1

:node_old
echo.
echo ============================================================
echo   Tu version de Node.js es muy antigua.
echo   Brotal necesita Node.js 20 o superior (version LTS).
echo ============================================================
echo.
echo   Actualizalo gratis desde: https://nodejs.org/
echo   Luego cierra esta ventana y vuelve a abrir iniciar-brotal.bat.
echo ============================================================
echo.
pause
exit /b 1

:node_ok
echo   OK: Python y Node.js detectados correctamente.
echo.

REM --- Aviso opcional de actualizacion ANTES de levantar backend/frontend (evita archivos bloqueados) ---
if "%BROTAL_NO_UPDATE_CHECK%"=="1" goto :after_update_check
if not exist "%ROOT_DIR%\scripts\update_brotal.py" goto :after_update_check
%PY_CMD% "%ROOT_DIR%\scripts\update_brotal.py" --root "%ROOT_DIR%" --check-only
if errorlevel 11 goto :after_update_check
if not errorlevel 10 goto :after_update_check
set "RUN_UPD="
set /p "RUN_UPD=  Quieres actualizar ahora antes de abrir Brotal? [s/N]: "
if /i "%RUN_UPD%"=="s" "%ROOT_DIR%\actualizar-brotal.bat"
if /i "%RUN_UPD%"=="si" "%ROOT_DIR%\actualizar-brotal.bat"
if /i "%RUN_UPD%"=="y" "%ROOT_DIR%\actualizar-brotal.bat"
echo.

:after_update_check

REM --- Crear entorno virtual e instalar dependencias Python ---
echo [2/4] Preparando motor de estudio (solo tarda la primera vez)...
if exist "%VENV_PY%" goto :check_py_deps

echo   Creando entorno aislado en backend\.venv...
%PY_CMD% -m venv "%VENV_DIR%"
if errorlevel 1 goto :err_venv

:check_py_deps
"%VENV_PY%" -c "import fastapi, uvicorn, edge_tts, pypdf, pptx, docx, multipart" >nul 2>&1
if not errorlevel 1 goto :py_deps_ok

echo   Instalando componentes de Python (puede tardar 1-2 minutos)...
"%VENV_PY%" -m pip install -e "%BACKEND_DIR%"
if errorlevel 1 goto :err_pip

:py_deps_ok
echo   OK: Motor de estudio listo.
echo.

REM --- Instalar dependencias Node.js ---
echo [3/4] Preparando interfaz visual (solo tarda la primera vez)...
if exist "%FRONTEND_DIR%\node_modules" goto :frontend_deps_ok

echo   Instalando componentes visuales (puede tardar 1-2 minutos)...
pushd "%FRONTEND_DIR%"
call npm install
set "NPM_ERR=%ERRORLEVEL%"
popd
if not "%NPM_ERR%"=="0" goto :err_npm

:frontend_deps_ok
echo   OK: Interfaz visual lista.
echo.

REM --- Levantar backend y frontend ---
echo [4/4] Abriendo Brotal en http://localhost:5173 ...

"%VENV_PY%" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=1)" >nul 2>&1
if not errorlevel 1 goto :backend_running
start "Brotal-Backend" /D "%BACKEND_DIR%" /min "%VENV_PY%" -m uvicorn app.main:app --host 127.0.0.1 --port 8000
set "STARTED_BACKEND=1"

:backend_running
"%VENV_PY%" -c "import urllib.request; urllib.request.urlopen('http://localhost:5173', timeout=1)" >nul 2>&1
if not errorlevel 1 goto :frontend_running
start "Brotal-Frontend" /D "%FRONTEND_DIR%" /min cmd /c "title Brotal-Frontend & call npm run dev -- --host localhost --port 5173"
set "STARTED_FRONTEND=1"

:frontend_running
"%VENV_PY%" -c "import sys,time,urllib.request; e=time.time()+35; u1,u2,u3=sys.argv[1:4]; exec('def up(u):\n try: urllib.request.urlopen(u,timeout=1).close(); return True\n except Exception: return False\nwhile time.time()<e and not (up(u1) and (up(u2) or up(u3))):\n time.sleep(0.5)')" http://127.0.0.1:8000/health http://localhost:5173 http://127.0.0.1:5173 >nul 2>&1

start "" "http://localhost:5173"

echo.
echo ============================================================
echo   Brotal esta listo en: http://localhost:5173
echo ============================================================
echo.
echo   Tu navegador deberia abrirse solo en unos segundos.
echo   Si no se abrio, copia y pega http://localhost:5173 en
echo   Chrome, Edge o Firefox.
echo.
echo   Manten esta ventana abierta mientras estudias.
echo   Cuando termines, presiona cualquier tecla aqui para
echo   cerrar Brotal limpiamente.
echo ============================================================
echo.
pause >nul

if defined STARTED_FRONTEND taskkill /FI "WINDOWTITLE eq Brotal-Frontend*" /T /F >nul 2>&1
if defined STARTED_BACKEND taskkill /FI "WINDOWTITLE eq Brotal-Backend*" /T /F >nul 2>&1
echo Brotal cerrado. Hasta pronto.
exit /b 0

:err_venv
echo.
echo [ERROR] No se pudo crear el entorno de Python en backend\.venv.
echo Verifica tu instalacion de Python 3.11+ y vuelve a intentar.
pause
exit /b 1

:err_pip
echo.
echo [ERROR] No se pudieron instalar las dependencias de Python.
echo Verifica tu conexion a internet y vuelve a intentar.
pause
exit /b 1

:err_npm
echo.
echo [ERROR] No se pudieron instalar las dependencias de Node.js.
echo Verifica tu conexion a internet y vuelve a intentar.
pause
exit /b 1
