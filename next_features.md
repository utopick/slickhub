# Next Features — SlickHub

Ideas y mejoras planificadas para iteraciones posteriores al sprint actual (ver [current_sprint.md](current_sprint.md)).

---

## 1. Toggle `Nodo / Hub Central` en la barra superior (modo Swarm con servidor)

- Cuando un nodo está conectado a un **Hub Central** (`swarm_mode: "hub"`), mostrar un toggle en la barra superior para alternar entre:
  - **Vista Nodo** (telemetría GPU/RAM, motores locales, modelos, almacenamiento, tasks activas).
  - **Vista Hub Central** (embebida dentro de la propia app desktop/web sin tener que abrir un navegador externo).
- Evaluar integración mediante **iframe** o vista autenticada usando la **`HUB_API_KEY`** (o la sesión del futuro login con usuario/password/CAPTCHA del Hub Central), de forma que los usuarios con permisos de gestión puedan administrar nodos, tráfico, MCP y stats directamente desde el cliente.
- Incluir estado claro si la URL del Hub no responde o si el navegador/CSP bloquea el framing (con fallback *Abrir en navegador*).

## 2. Botón `Test connection` en todos los campos de red / endpoints

- Añadir un botón **`Test connection`** en la configuración de **Swarm del nodo** (`IP / FQDN` + `Puerto` + `TLS`) y en **cualquier otra configuración** donde el usuario introduzca una URL, endpoint, FQDN o IP (p. ej. endpoints de motores, proxy `/v1`, MCP, Hermes Webapp, etc.).
- Debe devolver feedback inmediato y claro:
  - Estado (`OK` / `Timeout` / `Auth error 401/403` / `Unreachable`).
  - Latencia en `ms`.
  - Detalle breve de verificación (p. ej. `/health`, `/v1/models`, handshake `WS /ws/node` o `/mcp`).
