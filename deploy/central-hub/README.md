# SlickHub Central Hub (Docker, GPU-less)

Lightweight **Hub & Spoke** server that connects all your worker nodes (Windows, macOS, Linux) with **zero open ports** on your home machines: every node opens a single outbound WebSocket connection to `WS /ws/node`.

Includes a built-in web dashboard at `GET /` to **approve, reject, or revoke** nodes in one click and view live models and audit events.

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

Open `http://<SERVER-IP>:8765/` and enter your `HUB_API_KEY` at the top to access the dashboard and approve or reject node join requests.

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
| `GET /` | `HUB_API_KEY` (in UI) | Built-in web dashboard & node approval |
| `GET /health` | None | Container healthcheck |
| `WS /ws/node` | `HUB_NODE_TOKEN` or approval | Outbound connection from worker nodes |
| `GET /api/nodes` | `HUB_API_KEY` | Live connected / approved / pending nodes |
| `POST /api/nodes/{id}/approve` | `HUB_API_KEY` | Approve a pending node and issue its token |
| `POST /api/nodes/{id}/reject` | `HUB_API_KEY` | Reject a pending node |
| `POST /api/nodes/{id}/revoke` | `HUB_API_KEY` | Revoke and disconnect an approved node |
| `GET /api/audit` | `HUB_API_KEY` | Recent connection & inference audit events |
| `GET /v1/models` | `HUB_API_KEY` | Aggregated catalog (`<node>/<model>`) |
| `POST /v1/chat/completions` | `HUB_API_KEY` | Inference relay (sync & streaming SSE) |
