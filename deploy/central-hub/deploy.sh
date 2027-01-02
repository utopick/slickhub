#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$SCRIPT_DIR"

say() { printf '%s\n' "$*"; }
prompt() {
  local es="$1" en="$2" answer
  if [[ "${LANG:-}" == es* || "${LC_ALL:-}" == es* ]]; then printf '%s' "$es" >&2; else printf '%s' "$en" >&2; fi
  IFS= read -r answer || true
  printf '%s' "$answer"
}
need_docker() {
  command -v docker >/dev/null 2>&1 || { say 'Docker/ Docker no está instalado / is not installed.'; return 1; }
  docker compose version >/dev/null 2>&1 || { say 'Docker Compose v2 is required.'; return 1; }
}
new_env() {
  if [[ -e .env ]]; then chmod 600 .env; say '.env already exists; contents are preserved and permissions set to 600.'; return; fi
  umask 077
  local node_key api_key
  node_key="$(openssl rand -hex 32)"; api_key="$(openssl rand -hex 32)"
  cat > .env <<EOF
SLICKHUB_HUB_IMAGE=ghcr.io/utopick/slickhub-hub:latest
HUB_PORT=8765
HUB_NODE_TOKEN=$node_key
HUB_API_KEY=$api_key
HUB_INFER_TIMEOUT_S=180
HERMES_WEB_PORT=9120
EOF
  chmod 600 .env
  say '.env created with random secrets (not displayed). Keep a secure backup.'
}
hermes_bootstrap() {
  # Bootstrap only a genuinely new data directory; migrated/user config is never replaced.
  local cfg="$SCRIPT_DIR/hermes-data/config.yaml"
  if [[ -e "$cfg" ]]; then say 'Hermes config.yaml exists; preserving it (migration/doctor can review it).'; return; fi
  say 'Creating first-run Hermes Webapp configuration without replacing existing data.'
  local user password
  user="$(prompt 'Usuario de Hermes [admin]: ' 'Hermes username [admin]: ')"
  user="${user:-admin}"
  if [[ "$user" == *[$'\n\r:']* ]]; then say 'Invalid username.' >&2; return 1; fi
  if [[ "${LANG:-}" == es* || "${LC_ALL:-}" == es* ]]; then read -r -s -p 'Contraseña nueva (no se mostrará): ' password; else read -r -s -p 'New password (hidden): ' password; fi
  printf '\n'
  [[ ${#password} -ge 12 ]] || { say 'Use a password of at least 12 characters / Usa al menos 12 caracteres.'; return 1; }
  mkdir -p "$SCRIPT_DIR/hermes-data"
  HERMES_BOOTSTRAP_USERNAME="$user" HERMES_BOOTSTRAP_PASSWORD="$password" \
    docker compose --profile hermes run --build --rm -T --no-deps \
      -e HERMES_BOOTSTRAP_USERNAME -e HERMES_BOOTSTRAP_PASSWORD -e HERMES_BOOTSTRAP_ONLY=1 hermes-central
  unset password
  say 'Hermes Webapp enabled on :9120 with Hermes-native basic authentication; config was created only because none existed.'
}
clean_install() {
  need_docker
  new_env
  local choice profile
  choice="$(prompt '¿Incluir Hermes? [s/N]: ' 'Include Hermes? [y/N]: ')"
  profile=()
  [[ "$choice" =~ ^[YySs]$ ]] && profile=(--profile hermes)
  if [[ ${#profile[@]} -gt 0 ]]; then hermes_bootstrap; fi
  docker compose "${profile[@]}" up -d --build
}
migrate_hermes() {
  need_docker
  new_env
  local archive
  archive="$(prompt 'Ruta al archivo Hermes tar.gz: ' 'Path to Hermes tar.gz archive: ')"
  [[ -n "$archive" ]] || { say 'No archive supplied.'; return 1; }
  [[ -f "$archive" ]] || { say 'Archive not found.'; return 1; }
  if [[ -e "$SCRIPT_DIR/hermes-data/config.yaml" ]]; then
    say 'Hermes config already exists; refusing to extract over it. Back it up or choose doctor/update first.' >&2
    return 1
  fi
  docker compose up -d --build slickhub-hub
  ./migrate-hermes.sh "$archive"
}
remote_update() {
  local target="${1:-}"
  [[ "$target" =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$ ]] || { say 'Use a plain user@host SSH target; options and paths are not accepted.' >&2; return 2; }
  command -v ssh >/dev/null 2>&1 || { say 'ssh is not installed.' >&2; return 1; }
  ssh -o BatchMode=yes "$target" 'cd "$HOME/slickhub" && git pull --rebase && cd deploy/central-hub && if docker compose ps --status running --services | grep -qx hermes-central; then docker compose --profile hermes up -d --build; else docker compose up -d --build; fi'
}
update_install() {
  need_docker
  git -C "$REPO_DIR" pull --rebase
  # Named volume and hermes-data are retained. The .env is not modified.
  if docker compose ps --status running --services 2>/dev/null | grep -qx hermes-central; then
    docker compose --profile hermes up -d --build
  else
    docker compose up -d --build
  fi
  if [[ -d hermes-data ]]; then ./deploy.sh --doctor; fi
}
repair() {
  need_docker
  local data="$SCRIPT_DIR/hermes-data"
  [[ -f "$data/config.yaml" ]] || { say 'No Hermes config.yaml to repair; nothing changed.'; return 1; }
  docker compose --profile hermes run --build --rm -T --no-deps --entrypoint /opt/hermes/.venv/bin/python \
    hermes-central /opt/slickhub/repair-hermes.py
  if [[ "$(id -u)" -eq 0 ]]; then chown -R 10000:10000 "$data"; else sudo chown -R 10000:10000 "$data"; fi
  say 'Known Hermes repairs applied with backups. Windows paths are reported, not rewritten automatically.'
}
doctor() {
  say 'SlickHub Central Hub doctor / diagnóstico'
  [[ -f .env ]] || say 'WARN: .env missing; choose clean install to generate it.'
  if [[ -f .env ]]; then
    grep -q '^HUB_API_KEY=.' .env || say 'WARN: HUB_API_KEY missing/empty in .env.'
    grep -q '^HUB_NODE_TOKEN=.' .env || say 'WARN: HUB_NODE_TOKEN missing/empty in .env.'
  fi
  local data="$SCRIPT_DIR/hermes-data"
  if [[ -d "$data" ]]; then
    if [[ "$(stat -c '%u:%g' "$data" 2>/dev/null || stat -f '%u:%g' "$data" 2>/dev/null || true)" != '10000:10000' ]]; then
      say 'WARN: Hermes data is not owned by 10000:10000. Run sudo chown -R 10000:10000 deploy/central-hub/hermes-data.'
    fi
    if [[ -f "$data/config.yaml" ]] && ! grep -q 'slickhub-hub:8765' "$data/config.yaml"; then
      say 'WARN: Hermes internal URL should use http://slickhub-hub:8765 (not localhost/127.0.0.1).'
    fi
    if [[ -f "$data/config.yaml" ]] && grep -q 'WIZZA_API_KEY' "$data/config.yaml"; then
      [[ -f "$data/.env" ]] && grep -q '^WIZZA_API_KEY=.' "$data/.env" || say 'WARN: WIZZA_API_KEY is referenced but missing/empty in hermes-data/.env.'
    fi
    if [[ -f "$data/config.yaml" ]] && grep -q 'slickhub-hub:8765/mcp' "$data/config.yaml" && ! grep -A3 'slickhub-hub:8765/mcp' "$data/config.yaml" | grep -q Authorization; then
      say 'WARN: MCP config appears to lack Authorization: Bearer <HUB_API_KEY>.'
    fi
    if { [[ -f "$data/config.yaml" ]] && grep -q -E '[A-Za-z]:\\\\|[A-Za-z]:/' "$data/config.yaml"; } || { [[ -f "$data/hindsight/config.json" ]] && grep -q -E '[A-Za-z]:\\\\|[A-Za-z]:/' "$data/hindsight/config.json"; }; then
      say 'WARN: Windows paths remain in Hermes config; review and translate them for this host.'
    fi
  fi
  docker compose ps 2>/dev/null || true
}
setup_link() {
  local base="${1:-}"
  [[ -n "$base" ]] || { say 'Usage / Uso: deploy.sh --setup-link http://server:8765' >&2; return 2; }
  need_docker
  docker compose exec -T slickhub-hub python -c '
import json, os, sys, urllib.request
from urllib.parse import urlsplit
base=sys.argv[1].rstrip("/")
parts=urlsplit(base)
if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.path or parts.query or parts.fragment:
    raise SystemExit("Use the public Hub origin only, e.g. http://192.168.100.10:8765")
request=urllib.request.Request("http://127.0.0.1:8765/auth/setup-link", data=b"{}", headers={
    "Authorization": "Bearer " + os.environ.get("HUB_API_KEY", ""), "Content-Type": "application/json"})
result=json.load(urllib.request.urlopen(request, timeout=10))
print(base + "/?setup=1#setup=" + result["setup_token"])
print("One use, expires in 15 minutes. Share only with the intended administrator. / Un uso, caduca en 15 minutos. Comparte solo con quien vaya a administrar el Hub.")
' "$base"
}
menu() {
  say 'SlickHub Central Hub deployment / despliegue'
  say '1) Clean install / Instalación limpia'
  say '2) Migrate existing Hermes / Migrar Hermes existente'
  say '3) Update safely / Actualizar conservando datos'
  say '4) Doctor / Diagnosticar'
  say '5) Repair known Hermes wiring / Reparar configuración conocida'
  say '6) Update remote Central Hub by SSH / Actualizar Hub central remoto por SSH'
  say '7) Create first-account setup link / Generar enlace para el primer usuario'
  say '0) Exit / Salir'
  local n
  n="$(prompt 'Choose / Elige: ' 'Choose: ')"
  case "$n" in 1) clean_install ;; 2) migrate_hermes ;; 3) update_install ;; 4) doctor ;; 5) repair ;; 6) local remote; remote="$(prompt 'Destino SSH user@host: ' 'SSH target user@host: ')"; remote_update "$remote" ;; 7) local base; base="$(prompt 'Dirección del Hub: ' 'Hub address: ')"; setup_link "$base" ;; 0|'') return ;; *) say 'Invalid choice.'; return 2 ;; esac
}
case "${1:-}" in
  --setup-link) setup_link "${2:-}" ;;
  --doctor) doctor ;;
  --repair) repair ;;
  --remote-update) remote_update "${2:-}" ;;
  --clean) clean_install ;;
  --update) update_install ;;
  --migrate) migrate_hermes ;;
  --help|-h) say 'Usage: deploy.sh [--clean|--migrate|--update|--doctor|--repair|--remote-update user@host|--setup-link http://server:8765]' ;;
  '') menu ;;
  *) say 'Unknown option. Use --help.' >&2; exit 2 ;;
esac
