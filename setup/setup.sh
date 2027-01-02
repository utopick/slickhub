#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

# Update only an explicitly named Mac's SlickHub LaunchAgent, never its engines.
if [[ "${1:-}" == "--remote-update" ]]; then
  TARGET="${2:-}"
  [[ "$TARGET" =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$ ]] || {
    echo 'Use a plain user@host SSH target; options and shell text are not accepted.' >&2
    exit 2
  }
  exec ssh -o BatchMode=yes -o ConnectTimeout=10 "$TARGET" '
    set -eu
    [ "$(uname -s)" = Darwin ] || { echo "Remote headless update requires macOS." >&2; exit 1; }
    export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
    cd "$HOME/slickhub"
    git diff --quiet && git diff --cached --quiet || { echo "Remote checkout has local edits; refusing update." >&2; exit 1; }
    git pull --rebase
    uv sync --locked
    service="gui/$(id -u)/com.utopick.slickhub.headless"
    launchctl print "$service" >/dev/null
    launchctl kickstart -k "$service"
    echo "SlickHub LaunchAgent updated; no engine process was targeted."
  '
fi

UNAME_S="$(uname -s 2>/dev/null || echo unknown)"
case "$UNAME_S" in
  Linux*)               HOST_OS="linux" ;;
  Darwin*)              HOST_OS="macos" ;;
  MINGW*|MSYS*|CYGWIN*) HOST_OS="windows" ;;
  *)                    HOST_OS="linux" ;;
esac

echo "=========================================="
echo "  Local AI Hub — Setup ($HOST_OS)"
echo "=========================================="
echo

step() {
  echo
  echo "[$1/5] $2"
  echo "------------------------------------------"
}

if [ "$HOST_OS" = "windows" ]; then
  WINGET=""
  if command -v winget >/dev/null 2>&1; then
    WINGET="winget"
  elif command -v winget.exe >/dev/null 2>&1; then
    WINGET="winget.exe"
  fi

  install_winget_pkg() {
    local id="$1" label="$2"
    if [ -z "$WINGET" ]; then
      echo "[AVISO] No se encontró winget; instala '$label' ($id) manualmente."
      return 1
    fi
    "$WINGET" install --id "$id" -e --accept-source-agreements --accept-package-agreements || {
      echo "[AVISO] winget no pudo instalar $label ($id) o ya está instalado."
    }
  }
fi

# Paso 1: Comprobar herramientas base (git / curl)
step 1 "Comprobando Git y curl..."
if command -v git >/dev/null 2>&1 || command -v git.exe >/dev/null 2>&1; then
  echo "[OK] Git ya está instalado."
elif [ "$HOST_OS" = "windows" ]; then
  install_winget_pkg "Git.Git" "Git"
else
  echo "[AVISO] Git no encontrado. Instálalo con tu gestor de paquetes (ej. sudo apt install -y git curl)."
fi

if [ "$HOST_OS" = "windows" ]; then
  if command -v 7z >/dev/null 2>&1 || [ -f "/c/Program Files/7-Zip/7z.exe" ]; then
    echo "[OK] 7-Zip ya está instalado."
  else
    install_winget_pkg "7zip.7zip" "7-Zip"
  fi
fi

# Paso 2: Instalar uv
step 2 "Comprobando / instalando uv (Python & venv)..."
if command -v uv >/dev/null 2>&1 || command -v uv.exe >/dev/null 2>&1; then
  echo "[OK] uv ya está instalado."
else
  if [ "$HOST_OS" = "windows" ]; then
    echo "Instalando astral-sh.uv con winget..."
    install_winget_pkg "astral-sh.uv" "uv"
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:${LOCALAPPDATA:-}/Microsoft/WinGet/Links:$PATH"
  else
    echo "Instalando uv con el instalador oficial..."
    if command -v curl >/dev/null 2>&1; then
      curl -LsSf https://astral.sh/uv/install.sh | sh
    elif command -v wget >/dev/null 2>&1; then
      wget -qO- https://astral.sh/uv/install.sh | sh
    else
      echo "[ERROR] Se necesita curl o wget para instalar uv."
      exit 1
    fi
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  fi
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

# Paso 3: Configurar .env y config.json
step 3 "Configurando rutas de almacenamiento (.env / config.json)..."
DEFAULT_ROOT="${HOME}/AI"
if [ -f ".env" ]; then
  echo "[OK] .env ya existe (no se sobrescribe)."
else
  if [ -t 0 ]; then
    read -r -p "Carpeta base para motores y modelos [$DEFAULT_ROOT]: " CHOSEN_ROOT || true
  else
    CHOSEN_ROOT=""
  fi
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

# Paso 4: Instalar dependencias Python
step 4 "Sincronizando dependencias Python con uv sync..."
"$UV_BIN" sync

# Paso 5: Resumen final
step 5 "Listo para arrancar Local AI Hub"
echo "[OK] Instalación completada."
echo
echo "Siguientes pasos:"
if [ "$HOST_OS" = "windows" ]; then
  echo "  1. Arrancar en local:      ./setup/start.cmd"
  echo "  2. Arrancar en LAN:        ./setup/start-lan.cmd"
  echo "  3. Abrir en el navegador:  http://127.0.0.1:8765"
else
  echo "  1. Arrancar en local:      $UV_BIN run uvicorn server:app --host 127.0.0.1 --port 8765"
  echo "  2. Arrancar en LAN:        $UV_BIN run uvicorn server:app --host 0.0.0.0 --port 8765"
  echo "  3. Abrir en el navegador:  http://127.0.0.1:8765"
fi
echo
echo "Tip: Abre la pestaña 'First Steps' para comprobar GPU, disco, motor y modelos."

# Optional headless macOS setup; normal setup never changes power-management settings.
if [ "$HOST_OS" = "macos" ]; then
  ENABLE_WAKE=0
  INSTALL_LAUNCHD=0
  SSH_PREPARE=0
  for arg in "$@"; do
    case "$arg" in
      --install-launchd) INSTALL_LAUNCHD=1 ;;
      --enable-wake) ENABLE_WAKE=1 ;;
      --ssh-prepare) SSH_PREPARE=1 ;;
      *) echo "[AVISO] Opción desconocida: $arg" ;;
    esac
  done
  if [ "$INSTALL_LAUNCHD" -eq 1 ]; then
    LABEL="com.utopick.slickhub.headless"
    PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
    mkdir -p "$HOME/Library/Logs"
    if [ -e "$PLIST" ]; then
      echo "[OK] $PLIST ya existe; no se sobrescribe."
    else
      mkdir -p "$HOME/Library/LaunchAgents"
      UV_PATH="$(command -v "$UV_BIN")"
      python3 - "$PLIST" "$LABEL" "$PWD" "$UV_PATH" "$HOME" <<'PY'
import os, plistlib, sys
from pathlib import Path
path, label, workdir, uv, home = sys.argv[1:]
value = {
    "Label": label,
    "WorkingDirectory": workdir,
    "ProgramArguments": [uv, "run", "python", "run_server.py", "--headless"],
    "RunAtLoad": True,
    "KeepAlive": True,
    "StandardOutPath": str(Path(home) / "Library/Logs/slickhub-headless.log"),
    "StandardErrorPath": str(Path(home) / "Library/Logs/slickhub-headless.log"),
}
with open(path, "xb") as stream:
    plistlib.dump(value, stream)
os.chmod(path, 0o600)
PY
      echo "[OK] LaunchAgent creado."
    fi
    DOMAIN="gui/$(id -u)"
    if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
      echo "[OK] LaunchAgent ya estaba cargado."
    elif launchctl bootstrap "$DOMAIN" "$PLIST"; then
      echo "[OK] LaunchAgent activado."
    else
      echo "[AVISO] No se pudo activar LaunchAgent; carga con: launchctl bootstrap '$DOMAIN' '$PLIST'"
    fi
  fi
  if [ "$ENABLE_WAKE" -eq 1 ]; then
    echo "Se solicitará sudo para habilitar autorestart de macOS. Wake-on-LAN depende del hardware/red."
    sudo pmset -a autorestart 1 womp 1
    echo "[OK] pmset autorestart habilitado."
  fi
  if [ "$SSH_PREPARE" -eq 1 ]; then
    SSH_KEY="$HOME/.ssh/id_ed25519"
    mkdir -p "$HOME/.ssh"
    chmod 700 "$HOME/.ssh"
    if [ -e "$SSH_KEY" ] || [ -e "$SSH_KEY.pub" ]; then
      echo "[OK] Ya hay una clave SSH en $SSH_KEY; no se sobrescribe."
    else
      ssh-keygen -t ed25519 -f "$SSH_KEY" -C "slickhub-headless" || exit 1
    fi
    echo "Para autorizar acceso, instala manualmente la clave pública en el Mac destino: ssh-copy-id usuario@host"
    echo "Luego comprueba: ssh usuario@host 'uname -a' (no se ejecuta ningún cambio remoto)."
  fi
  if [ "$INSTALL_LAUNCHD" -eq 0 ] && [ "$ENABLE_WAKE" -eq 0 ] && [ "$SSH_PREPARE" -eq 0 ]; then
    echo "Headless opcional: --install-launchd crea LaunchAgent; --ssh-prepare prepara SSH; --enable-wake aplica sudo pmset autorestart."
  fi
fi
