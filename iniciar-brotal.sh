#!/usr/bin/env bash
# Lanzador en 1 clic / 1 comando para Brotal (Linux y macOS).
# Verifica Python 3.11+ y Node.js 20+, prepara todo automaticamente la primera vez
# y abre Brotal en tu navegador reutilizando ./brotal.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  echo "Uso: ./iniciar-brotal.sh [--no-open]"
  echo "Verifica Python 3.11+ y Node.js 20+, prepara dependencias la primera vez"
  echo "y abre Brotal en tu navegador (http://127.0.0.1:5173)."
  exit 0
fi

pause_if_interactive() {
  if [ -t 0 ] && [ "${BROTAL_NO_PAUSE:-0}" != "1" ]; then
    echo ""
    read -r -p "Presiona Enter para cerrar esta ventana..." _ || true
  fi
}

fail() {
  echo "" >&2
  echo "============================================================" >&2
  echo "  $1" >&2
  echo "============================================================" >&2
  shift
  for line in "$@"; do
    echo "  $line" >&2
  done
  echo "============================================================" >&2
  pause_if_interactive
  exit 1
}

APP_VERSION="1.0.0"
if [ -f "$ROOT_DIR/VERSION" ]; then
  APP_VERSION="$(head -n 1 "$ROOT_DIR/VERSION" | tr -d '[:space:]')"
fi

echo "============================================================"
echo "  Iniciando Brotal v${APP_VERSION} (Local-First · Costo \$0)"
echo "============================================================"
echo "[1/3] Verificando Python y Node.js..."

# 1. Verificar Python 3.11+
if ! command -v python3 >/dev/null 2>&1; then
  fail "Falta Python 3.11 o superior" \
    "Descargalo gratis desde: https://www.python.org/downloads/" \
    "Despues de instalarlo, cierra esta terminal y vuelve a abrir iniciar-brotal.sh."
fi

if ! python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
  PY_VER="$(python3 --version 2>&1 || echo "version desconocida")"
  fail "Tu version de Python es muy antigua ($PY_VER)" \
    "Brotal necesita Python 3.11 o superior." \
    "Descarga la version mas reciente en: https://www.python.org/downloads/"
fi

# Verificar soporte de venv solo si aun no existe backend/.venv
if [ ! -x "$ROOT_DIR/backend/.venv/bin/python" ]; then
  if ! python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
    fail "Falta el modulo python3-venv en tu sistema" \
      "En Ubuntu/Debian/Mint instala con: sudo apt install python3-venv" \
      "En Fedora: sudo dnf install python3-virtualenv" \
      "Luego vuelve a ejecutar iniciar-brotal.sh."
  fi
fi

# 2. Verificar Node.js 20+ y npm
if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
  fail "Falta Node.js (version LTS)" \
    "Descargalo gratis desde: https://nodejs.org/ (elige el boton LTS)" \
    "Despues de instalarlo, cierra esta terminal y vuelve a abrir iniciar-brotal.sh."
fi

NODE_MAJOR="$(node -p "process.versions.node.split('.')[0]" 2>/dev/null || echo 0)"
if ! [ "$NODE_MAJOR" -ge 20 ] 2>/dev/null; then
  NODE_VER="$(node -v 2>/dev/null || echo "version desconocida")"
  fail "Tu version de Node.js es muy antigua ($NODE_VER)" \
    "Brotal necesita Node.js 20 o superior (version LTS)." \
    "Actualizalo gratis en: https://nodejs.org/"
fi

echo "  OK: $(python3 --version 2>&1) y Node $(node -v 2>&1)"

# Aviso ligero de actualizacion ANTES de levantar backend/frontend (cache 24h, silencioso offline)
HAS_NO_OPEN=0
for arg in "$@"; do
  if [ "$arg" = "--no-open" ]; then
    HAS_NO_OPEN=1
  fi
done

if [ "${BROTAL_NO_UPDATE_CHECK:-0}" != "1" ] && [ -f "$ROOT_DIR/scripts/update_brotal.py" ]; then
  set +e
  python3 "$ROOT_DIR/scripts/update_brotal.py" --root "$ROOT_DIR" --check-only
  UPD_CHECK=$?
  set -e
  if [ "$UPD_CHECK" -eq 10 ] && [ -t 0 ] && [ "$HAS_NO_OPEN" -eq 0 ]; then
    read -r -p "  Quieres actualizar ahora antes de abrir Brotal? [s/N]: " RUN_UPD || RUN_UPD=""
    case "$RUN_UPD" in
      s|S|si|SI|Si|y|Y|yes|YES)
        exec bash "$ROOT_DIR/actualizar-brotal.sh"
        ;;
    esac
  fi
fi

echo "[2/3] Preparando entorno (la primera vez puede tardar 1-2 minutos)..."
echo "[3/3] Levantando Brotal y abriendo el navegador..."
echo "      (Cuando termines de estudiar, presiona Ctrl+C o cierra esta ventana)"
echo ""

# Reutiliza la logica oficial de ./brotal en modo desarrollo (:8000 + :5173)
# Usamos 'bash' explicito para funcionar incluso si el ZIP perdio permisos +x.
exec bash "$ROOT_DIR/brotal" --dev "$@"
