#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

echo "=========================================="
echo "  Local AI Hub — Setup (Windows / winget)"
echo "=========================================="
echo

# Detectar winget (Git Bash / MSYS / WSL)
WINGET=""
if command -v winget >/dev/null 2>&1; then
  WINGET="winget"
elif command -v winget.exe >/dev/null 2>&1; then
  WINGET="winget.exe"
fi

step() {
  echo
  echo "[$1/6] $2"
  echo "------------------------------------------"
}

install_winget_pkg() {
  local id="$1"
  local label="$2"
  if [ -z "$WINGET" ]; then
    echo "[AVISO] No se encontró winget; instala '$label' ($id) manualmente."
    return 1
  fi
  "$WINGET" install --id "$id" -e --accept-source-agreements --accept-package-agreements || {
    echo "[AVISO] winget no pudo instalar $label ($id) o ya está instalado."
  }
}

# Paso 1: Comprobar winget
step 1 "Comprobando winget..."
if [ -n "$WINGET" ]; then
  echo "[OK] winget detectado: $WINGET"
else
  echo "[ERROR] No se encontró winget."
  echo "        Instala 'App Installer' desde Microsoft Store y vuelve a ejecutar ./setup/setup.sh"
  exit 1
fi

# Paso 2: Instalar uv
step 2 "Comprobando / instalando uv (Python & venv)..."
if command -v uv >/dev/null 2>&1 || command -v uv.exe >/dev/null 2>&1; then
  echo "[OK] uv ya está instalado."
else
  echo "Instalando astral-sh.uv con winget..."
  install_winget_pkg "astral-sh.uv" "uv"
  # Añadir rutas habituales de uv al PATH de esta sesión
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:${LOCALAPPDATA:-}/Microsoft/WinGet/Links:$PATH"
fi

UV_BIN=""
if command -v uv >/dev/null 2>&1; then
  UV_BIN="uv"
elif command -v uv.exe >/dev/null 2>&1; then
  UV_BIN="uv.exe"
fi

if [ -z "$UV_BIN" ]; then
  echo "[AVISO] 'uv' se instaló pero aún no está en el PATH de esta terminal."
  echo "        Cierra y abre una terminal nueva, y vuelve a ejecutar ./setup/setup.sh"
  exit 1
fi

# Paso 3: Instalar Git (para clonar QEngine, ComfyUI, etc.)
step 3 "Comprobando / instalando Git..."
if command -v git >/dev/null 2>&1 || command -v git.exe >/dev/null 2>&1; then
  echo "[OK] Git ya está instalado."
else
  install_winget_pkg "Git.Git" "Git"
fi

# Paso 4: Instalar 7-Zip (opcional, para Wizza Engine)
step 4 "Comprobando / instalando 7-Zip (opcional para Wizza)..."
if command -v 7z >/dev/null 2>&1 || [ -f "/c/Program Files/7-Zip/7z.exe" ] || [ -f "C:\\Program Files\\7-Zip\\7z.exe" ]; then
  echo "[OK] 7-Zip ya está instalado."
else
  install_winget_pkg "7zip.7zip" "7-Zip"
fi

# Paso 5: Configurar rutas en .env + config.json y dependencias Python
step 5 "Configurando rutas de almacenamiento (.env / config.json) y uv sync..."
DEFAULT_ROOT="${HOME}/AI"
if [ -f ".env" ]; then
  echo "[OK] .env ya existe (no se sobrescribe)."
else
  read -r -p "Carpeta base para motores y modelos [$DEFAULT_ROOT]: " CHOSEN_ROOT || true
  CHOSEN_ROOT="${CHOSEN_ROOT:-$DEFAULT_ROOT}"
  CHOSEN_ROOT="${CHOSEN_ROOT%/}"
  CHOSEN_MODELS="${CHOSEN_ROOT}/models"
  cat > ".env" <<EOF
HUB_ENGINES_DIR=${CHOSEN_ROOT}
HUB_DOWNLOAD_DIR=${CHOSEN_MODELS}
EOF
  mkdir -p "$CHOSEN_ROOT" "$CHOSEN_MODELS" 2>/dev/null || true
  echo "[OK] Creado .env (motores: $CHOSEN_ROOT · modelos: $CHOSEN_MODELS)"
fi

mkdir -p config
if [ ! -f "config/config.json" ]; then
  if [ -f "config/config.example.json" ]; then
    cp "config/config.example.json" "config/config.json"
    echo "[OK] Creado config/config.json desde config/config.example.json"
  else
    echo "[AVISO] No se encontró config/config.example.json; se usará la configuración por defecto / .env."
  fi
else
  echo "[OK] config/config.json ya existe (no se sobrescribe)."
fi

"$UV_BIN" sync

# Paso 6: Resumen final
step 6 "Listo para arrancar Local AI Hub"
echo "[OK] Instalación completada."
echo
echo "Siguientes pasos:"
echo "  1. Arrancar en local:      ./setup/start.cmd  (o cmd //c setup/start.cmd)"
echo "  2. Arrancar en LAN:        ./setup/start-lan.cmd"
echo "  3. Abrir en el navegador:  http://127.0.0.1:8765"
echo "  4. (Opcional) Autoinicio + Firewall (PowerShell Admin):"
echo "     .\\setup\\setup-autostart-and-firewall.ps1"
echo
echo "Tip: Abre la pestaña 'First Steps' para comprobar GPU, disco, motor y modelos."
