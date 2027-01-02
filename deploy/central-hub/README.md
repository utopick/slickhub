# SlickHub Central Hub (Docker, GPU-less)

Lightweight **Hub & Spoke** server that connects all your worker nodes (Windows, macOS, Linux) with **zero open ports** on your home machines: every node opens a single outbound WebSocket connection to `WS /ws/node`.

Includes a built-in web dashboard at `GET /` to **approve, reject, or revoke** nodes in one click and view live models and audit events.

## Interactive deployment

From the repository root, run `./deploy/central-hub/deploy.sh` for the bilingual terminal menu. It can create a private `.env` with random Hub tokens, add the optional Hermes service, hand a migration archive to the existing `migrate-hermes.sh`, update with `git pull --rebase` and rebuild, or run a doctor check. The doctor does not print secret values. Existing `.env` and Hermes configuration are preserved. For a brand-new Hermes data directory, the script asks for a Webapp username and hidden password and asks Hermes' own `plugins.dashboard_auth.basic.hash_password` helper to create the basic-auth hash.

The options are `--clean`, `--migrate`, `--update`, `--doctor`, and `--repair`; `--remote-update user@host` performs a guarded SSH update under `~/slickhub` and restarts only the Compose services. Repair makes a config backup, updates known local Hub URLs and auth wiring, and synchronizes the WIZZA alias to the Hub key without printing it; it does not guess replacements for Windows paths. The macOS setup script also offers `--install-launchd`, `--ssh-prepare`, and `--enable-wake`; only the last option runs `sudo pmset -a autorestart 1 womp 1`. SSH preparation does not change remote hosts. To update a Mac node rather than the Central Hub, use `./setup/setup.sh --remote-update user@mini.local`; it updates `~/slickhub` and restarts only that node's named LaunchAgent.

## Deploy

```bash
git clone https://github.com/utopick/slickhub.git
cd slickhub/deploy/central-hub
cp .env.example .env
# Edit .env with strong random tokens (HUB_NODE_TOKEN and HUB_API_KEY)

# Central Hub only
docker compose up -d --build

# Central Hub + optional Hermes Central
docker compose --profile hermes up -d
```

## Update

```bash
cd slickhub && git pull && cd deploy/central-hub && docker compose up -d --build
```

Open `http://<SERVER-IP>:8765/`. On first use, authorize account creation with your existing `HUB_API_KEY`, choose a separate password and complete the visual challenge. Later visits use the account and an expiring HttpOnly session. API clients keep their Bearer key. Use HTTPS beyond a trusted local network. The mobile QR button now creates a one-use, two-minute pairing link rather than exposing the master API key; scanning it creates the same HttpOnly session.

### First-account setup without copying the API key

The installation key field means the server's `HUB_API_KEY`, not the password you are choosing for your new account. If you do not have that key at hand, the server operator can generate a temporary link over SSH from the repository root:

```bash
./deploy/central-hub/deploy.sh --setup-link http://192.168.100.10:8765
```

Open the printed link and choose your username, password and visual challenge. The link authorizes only first-account creation, expires after 15 minutes and stops working once the account exists. It does not expose the master API key. Share it only with the intended administrator. Invalid form entries do not consume it, so a mistyped password or challenge can be corrected.

The dashboard now waits for a valid session before polling protected endpoints, and an installation-key error remains visible after the visual challenge reloads. A key saved by the previous dashboard is retained only for first-run migration and removed after successful setup or when an existing account is detected.

La clave de instalación es `HUB_API_KEY`, no tu nueva contraseña. El comando anterior genera un enlace temporal autorizado para crear el primer usuario sin copiar esa clave. El enlace caduca en 15 minutos y solo sirve antes de crear la cuenta. El panel no consulta las API protegidas hasta que hayas iniciado sesión.

## Push Image to Docker Hub or GHCR

```bash
# From the repository root
docker build -f deploy/central-hub/Dockerfile -t <user>/slickhub-hub:latest .
docker push <user>/slickhub-hub:latest
```

Then on your server, you only need `docker-compose.yml` + `.env` with `SLICKHUB_HUB_IMAGE=<user>/slickhub-hub:latest`.

*(Multi-arch images `linux/amd64` and `linux/arm64` are also built automatically by `.github/workflows/publish-hub-docker.yml` and pushed to `ghcr.io/utopick/slickhub-hub:latest`.)*

## Endpoints

| Path | Auth | Purpose |
| :--- | :--- | :--- |
| `GET /` | User session after first-run account setup | Built-in web dashboard & node approval |
| `GET /health` | None | Container healthcheck |
| `WS /ws/node` | `HUB_NODE_TOKEN` or approval | Outbound connection from worker nodes |
| `GET /api/nodes` | `HUB_API_KEY` | Live connected / approved / pending nodes |
| `POST /api/nodes/{id}/approve` | `HUB_API_KEY` | Approve a pending node and issue its token |
| `POST /api/nodes/{id}/reject` | `HUB_API_KEY` | Reject a pending node |
| `POST /api/nodes/{id}/revoke` | `HUB_API_KEY` | Revoke and disconnect an approved node |
| `GET /api/audit` | `HUB_API_KEY` | Recent connection & inference audit events |
| `GET /v1/models` | `HUB_API_KEY` | Aggregated catalog (`<node>/<model>`) |
| `POST /v1/chat/completions` | `HUB_API_KEY` | Inference relay (sync & streaming SSE) |

## Hermes Central (Optional `--profile hermes`)

`docker-compose.yml` mounts `./hermes-data:/opt/data` (the official `HERMES_HOME` in the upstream `NousResearch/hermes-agent` Docker image, UID `10000:10000`) and exposes the gateway's **Webapp** port (`${HERMES_WEB_PORT:-9120}:9120`). The legacy `HERMES_DASHBOARD` service is intentionally disabled (`"0"`) because Hermes replaced it with the gateway's built-in **Webapp**.

For a fresh install, `./deploy/central-hub/deploy.sh --clean` asks for a Hermes account and uses Hermes' native config writer, scrypt helper and authentication plugin. Plain `docker compose --profile hermes up -d --build` also bootstraps automatically: it generates a password and saves it without printing it in the private `hermes-data/bootstrap-credentials.json` file. Retrieve that file through your secure server connection and keep it out of logs and Git. Select a model in Hermes after syncing the local models exposed by the Hub.

Both paths enable the Webapp and authenticate the SlickHub MCP server. They do not replace Hermes' selected model or add a catch-all provider; use the Hermes model sync to add the local models exposed by the Hub. An existing `config.yaml` is never replaced, and data without a config is treated as an incomplete migration rather than overwritten. Native bootstrap and password verification were tested against the installed Hermes image in a disposable, network-isolated tmpfs container.

### Migrating a Local Hermes Agent to the Central Hub

1. **Stop the local Hermes gateway first** so SQLite flushes `state.db-wal` cleanly and Telegram does not raise a `409 Conflict` (only one gateway can poll a bot token at a time).

2. **Create a clean migration archive** (excludes host runtimes, caches, and lock files; keeps `state.db*`, `config.yaml`, `SOUL.md`, `memories/`, `skills/`, `hindsight/`, `plugins/`, `profiles/`, `cron/`, `hooks/`, `credentials/`, `vault/`, `sessions/`, `kanban.db`, `projects.db`, and `.env`).

   - **Windows (PowerShell):**
     ```powershell
     tar.exe -czf "$env:TEMP\hermes-migration.tar.gz" -C "$env:LOCALAPPDATA\hermes" `
       --exclude='hermes-agent' --exclude='tools' --exclude='bin' --exclude='installs' `
       --exclude='runtime' --exclude='gateway-service' --exclude='cache' --exclude='logs' `
       --exclude='desktop-plugins' --exclude='webapp' --exclude='source-checks' `
       --exclude='plugin-update-checks' --exclude='audio_cache' --exclude='image_cache' `
       --exclude='telemetry' --exclude='.curator_backups' --exclude='backups' `
       --exclude='models_dev_cache.json' --exclude='models_dev_cache.etag' `
       --exclude='.disk_reserve' --exclude='*.lock' --exclude='gateway.pid' `
       --exclude='config.yaml.bak' --exclude='gateway-starts.log' .
     ```
   - **macOS / Linux:**
     ```bash
     tar -czf /tmp/hermes-migration.tar.gz -C ~/.hermes \
       --exclude='hermes-agent' --exclude='tools' --exclude='bin' --exclude='installs' \
       --exclude='runtime' --exclude='cache' --exclude='logs' --exclude='backups' \
       --exclude='*.lock' --exclude='gateway.pid' --exclude='models_dev_cache.*' .
     ```

3. **Upload the archive to your server:**
   ```bash
   scp hermes-migration.tar.gz <user>@<server>:~/
   ```

4. **Run the helper script on the server** (extracts into `./hermes-data`, rewrites `127.0.0.1:8765` / `localhost:8765` → `http://slickhub-hub:8765` in `config.yaml` and `hindsight/config.json`, syncs `WIZZA_API_KEY` from `HUB_API_KEY` if referenced, fixes ownership to `10000:10000`, and starts `hermes-central`):
   ```bash
   cd ~/slickhub/deploy/central-hub
   chmod +x migrate-hermes.sh
   ./migrate-hermes.sh ~/hermes-migration.tar.gz
   rm ~/hermes-migration.tar.gz
   ```

5. **Open and verify:**
   - Check logs: `docker compose logs -f hermes-central`
   - Webapp: `http://<SERVER-IP>:9120`
   - Telegram: send a message to your bot as usual.

### Common Migration Notes

| Symptom | Cause / Fix |
| :--- | :--- |
| `PermissionError` on `/opt/data/pending_messages` or `kanban/.dispatcher.lock` | Run `sudo chown -R 10000:10000 ~/slickhub/deploy/central-hub/hermes-data` (or `./migrate-hermes.sh`). |
| `WIZZA_API_KEY is set but the variable is empty/unset` | Add `WIZZA_API_KEY=<HUB_API_KEY>` to `hermes-data/.env` (`./migrate-hermes.sh` does this automatically). |
| `MCP server 'slickhub_swarm': Not Found` | Run `./deploy.sh --repair` to back up and restore the local MCP URL and Authorization configuration, then check Hub logs. |
| Telegram `409 Conflict` | The old local Hermes gateway is still running; stop it before starting `hermes-central`. |
| Legacy Web Dashboard deprecation notice on `:9120` | Keep `HERMES_DASHBOARD=0` and use `webapp.enabled: true` inside `config.yaml`. |
