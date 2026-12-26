#!/usr/bin/env bash
# Actualizador seguro en 1 clic / 1 comando para Brotal (Linux y macOS).
# Soporta clones Git (git pull --ff-only) y descargas ZIP sin borrar ~/.brotal/ ni .env.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  echo "Uso: ./actualizar-brotal.sh [--force | --check-only | --skip-deps]"
  echo "Actualiza Brotal de forma segura (Git o ZIP) preservando tus apuntes, progreso y claves."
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

if ! command -v python3 >/dev/null 2>&1; then
  fail "Falta Python 3.11 o superior" \
    "Descargalo gratis desde: https://www.python.org/downloads/" \
    "Luego vuelve a ejecutar actualizar-brotal.sh."
fi

if ! python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
  PY_VER="$(python3 --version 2>&1 || echo "version desconocida")"
  fail "Tu version de Python es muy antigua ($PY_VER)" \
    "Brotal necesita Python 3.11 o superior." \
    "Actualizalo gratis en: https://www.python.org/downloads/"
fi

UPDATER_SRC="$ROOT_DIR/scripts/update_brotal.py"
if [ ! -f "$UPDATER_SRC" ]; then
  fail "No se encontro scripts/update_brotal.py" \
    "Asegurate de ejecutar actualizar-brotal.sh dentro de la carpeta de Brotal."
fi

# Copiar el actualizador a un temporal para evitar problemas al sobrescribirse a si mismo
UPDATER_TMP="$(mktemp "${TMPDIR:-/tmp}/brotal-updater.XXXXXX.py")"
cleanup_tmp() {
  rm -f "$UPDATER_TMP" >/dev/null 2>&1 || true
}
trap cleanup_tmp EXIT

cp "$UPDATER_SRC" "$UPDATER_TMP"

set +e
python3 "$UPDATER_TMP" --root "$ROOT_DIR" "$@"
STATUS=$?
set -e

pause_if_interactive
exit "$STATUS"
