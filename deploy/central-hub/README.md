# SlickHub Central Hub (Docker, sin GPU)

Servidor central **Hub & Spoke** para conectar todos tus equipos (PC Windows, Mac mini M4, Linux) **sin abrir ningún puerto en casa**: cada nodo abre un único WebSocket saliente hacia `WS /ws/node`.

## Arrancar en Docker

```bash
git clone https://github.com/utopick/slickhub.git
cd slickhub/deploy/central-hub
cp .env.example .env
# Edita .env con tokens aleatorios seguros (HUB_NODE_TOKEN y HUB_API_KEY)

# Solo Hub central
docker compose up -d --build

# Hub central + Hermes centralizado (opcional)
docker compose --profile hermes up -d
```

## Actualizar el servidor

```bash
cd slickhub && git pull && cd deploy/central-hub && docker compose up -d --build
```

Abre `http://<IP-DEL-SERVIDOR>:8765/` e introduce tu `HUB_API_KEY` arriba para ver el panel web y aprobar/rechazar nodos.

## Subir la imagen a Docker Hub o GHCR

```bash
# Desde la raíz del repo
docker build -f deploy/central-hub/Dockerfile -t tuusuario/slickhub-hub:latest .
docker push tuusuario/slickhub-hub:latest
```

Luego en tu servidor solo necesitas `docker-compose.yml` + `.env` con `SLICKHUB_HUB_IMAGE=tuusuario/slickhub-hub:latest`.

## Endpoints

| Ruta | Auth | Uso |
|---|---|---|
| `GET /health` | Ninguna | Healthcheck del contenedor |
| `WS /ws/node` | `HUB_NODE_TOKEN` | Conexión saliente de nodos rama |
| `GET /api/nodes` | `HUB_API_KEY` | Estado en vivo de nodos conectados |
| `GET /api/audit` | `HUB_API_KEY` | Últimos eventos de conexión e inferencia |
| `GET /v1/models` | `HUB_API_KEY` | Catálogo agregado (`nodo/modelo`) |
| `POST /v1/chat/completions` | `HUB_API_KEY` | Relay de inferencia (sync y streaming SSE) |
