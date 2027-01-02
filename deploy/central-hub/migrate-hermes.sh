#!/usr/bin/env bash
set -euo pipefail

# SlickHub Central Hub — Hermes migration & permissions helper
# Usage:
#   ./migrate-hermes.sh [path/to/hermes-migration.tar.gz]
#
# Prepares ./hermes-data for the official Hermes Docker image (HERMES_HOME=/opt/data, UID 10000),
# rewrites local Hub URLs (127.0.0.1:8765 / localhost:8765) to http://slickhub-hub:8765,
# ensures WIZZA_API_KEY is synced when referenced in config.yaml, and starts hermes-central.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${SCRIPT_DIR}/hermes-data"
ARCHIVE="${1:-}"
HERMES_UID="${HERMES_UID:-10000}"
HERMES_GID="${HERMES_GID:-10000}"
HUB_INTERNAL_URL="http://slickhub-hub:8765"

cd "${SCRIPT_DIR}"

if [[ -n "${ARCHIVE}" ]]; then
  if [[ ! -f "${ARCHIVE}" ]]; then
    echo "ERROR: Archive not found: ${ARCHIVE}" >&2
    exit 1
  fi
  echo "==> Extracting ${ARCHIVE} into ${DATA_DIR}"
  mkdir -p "${DATA_DIR}"
  tar -xzf "${ARCHIVE}" -C "${DATA_DIR}"
else
  mkdir -p "${DATA_DIR}"
fi

# Remove stale Windows/host lock & pid files if present
rm -f "${DATA_DIR}/gateway.pid" "${DATA_DIR}/gateway.lock" "${DATA_DIR}"/*.lock 2>/dev/null || true

# Rewrite local Hub URLs inside config.yaml and hindsight/config.json
for f in "${DATA_DIR}/config.yaml" "${DATA_DIR}/hindsight/config.json"; do
  if [[ -f "${f}" ]]; then
    echo "==> Rewriting local Hub URLs in ${f}"
    sed -i \
      -e "s|http://127\.0\.0\.1:8765|${HUB_INTERNAL_URL}|g" \
      -e "s|http://localhost:8765|${HUB_INTERNAL_URL}|g" \
      "${f}"
  fi
done

# Sync WIZZA_API_KEY and MCP slickhub_swarm Authorization header from deploy/central-hub/.env
if [[ -f "${DATA_DIR}/config.yaml" && -f "${SCRIPT_DIR}/.env" ]]; then
  HUB_KEY="$(grep -E '^HUB_API_KEY=' "${SCRIPT_DIR}/.env" | head -n1 | cut -d= -f2- || true)"
  if grep -q 'WIZZA_API_KEY' "${DATA_DIR}/config.yaml"; then
    touch "${DATA_DIR}/.env"
    if ! grep -qE '^WIZZA_API_KEY=.+' "${DATA_DIR}/.env" && [[ -n "${HUB_KEY}" ]]; then
      echo "==> Setting WIZZA_API_KEY in hermes-data/.env from HUB_API_KEY"
      printf '\nWIZZA_API_KEY=%s\n' "${HUB_KEY}" >> "${DATA_DIR}/.env"
    fi
  fi
  if [[ -n "${HUB_KEY}" ]] && grep -q 'http://slickhub-hub:8765/mcp' "${DATA_DIR}/config.yaml"; then
    HUB_KEY="${HUB_KEY}" CONFIG_PATH="${DATA_DIR}/config.yaml" python3 - <<'PY'
import os
from pathlib import Path

key = os.environ["HUB_KEY"].strip()
p = Path(os.environ["CONFIG_PATH"])
txt = p.read_text(encoding="utf-8")
target = 'url: "http://slickhub-hub:8765/mcp"'
if target in txt and f'{target}\n    headers:' not in txt:
    repl = f'{target}\n    headers:\n      Authorization: "Bearer {key}"'
    p.write_text(txt.replace(target, repl, 1), encoding="utf-8")
    print("==> Added Authorization header for MCP server 'slickhub_swarm'")
PY
  fi
fi

# Check Webapp & auth config presence
if [[ -f "${DATA_DIR}/config.yaml" ]]; then
  if ! grep -qE '^\s*webapp:' "${DATA_DIR}/config.yaml"; then
    echo "WARN: No 'webapp:' section found in hermes-data/config.yaml."
    echo "      Add webapp.enabled: true, host: 0.0.0.0, port: 9120 and dashboard.basic_auth to expose the Webapp on :9120."
  fi
  if ! grep -q 'basic_auth:' "${DATA_DIR}/config.yaml"; then
    echo "WARN: No 'dashboard.basic_auth' section found in hermes-data/config.yaml."
    echo "      Non-loopback binds (0.0.0.0) require basic_auth or OAuth to serve the Webapp."
  fi
fi

# Ensure full ownership for the container's hermes user (10000:10000)
echo "==> Setting ownership ${HERMES_UID}:${HERMES_GID} on ${DATA_DIR}"
if [[ "$(id -u)" -eq 0 ]]; then
  chown -R "${HERMES_UID}:${HERMES_GID}" "${DATA_DIR}"
else
  sudo chown -R "${HERMES_UID}:${HERMES_GID}" "${DATA_DIR}"
fi

echo "==> Starting hermes-central"
docker compose --profile hermes up -d

echo "Done. Check logs with: docker compose logs -f hermes-central"
