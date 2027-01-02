# Current Sprint — SlickHub

Resumen actualizado de lo completado y lo pendiente entre **Sprint 2** y **Sprint 3** (ver también [docs/roadmap.md](docs/roadmap.md)).

---

## Completado recientemente

- **Hub Central en Docker (sin GPU)** (`hub_central.py`, `deploy/central-hub/`, `.github/workflows/publish-hub-docker.yml`)
  - Conexión saliente `WS /ws/node` (cero puertos abiertos en los nodos rama).
  - Flujo de adhesión sin tokens: estado `pending` + botones **Aprobar / Rechazar / Revocar** con tokens únicos persistidos (`hub_state.json`).
  - Perfil opcional `--profile hermes` en `docker-compose.yml` para **Hermes Central**.
  - Frontal web en `GET /` con toggle `ES`/`EN` y 4 tabs: **Swarm Map** (hexagonal SVG + inspector), **Traffic Monitor** (pulsos en vivo + feed), **Nodes & Network** y **Flags & Audit**.
  - Imagen multi-arch automática en `ghcr.io/utopick/slickhub-hub:latest`.
- **Cliente WebSocket saliente y modo `branch`** (`core/adapters/hub_ws_client.py`, `server.py`, `static/index.html`)
  - Toggles segmentados claros en **Ajustes → Red y Swarm**: **Aislado** / **Enjambre** → **Ad-hoc (LAN)** / **Con servidor (Hub central)**.
  - Inputs simples: **IP o FQDN**, **Puerto**, **Token opcional** y checkbox **TLS (`wss://`)**.
  - Indicador en vivo **`#swarmHdrPill`** en el header y ocultado automático de `Swarm` y `Traffic` en modo `branch`.
- **Desktop Tauri v2 + Modo Headless** (`src-tauri/`, `run_server.py`, `.github/workflows/release.yml`)
  - Release `v0.2.3` con iconos desde `macos/icon-1024.png`, tray icon (`--tray`, *Abrir SlickHub (Tauri) / Abrir en navegador / Reiniciar servidor / Salir*), sin ventanas negras (`_NoWindowPopen`).
  - Persistencia automática de `HUB_DATA_DIR` (`%APPDATA%\SlickHub`, `~/Library/Application Support/SlickHub`, `~/.local/share/slickhub`) en binarios PyInstaller.
  - Exportar / Importar backup `.json` (`config.json`, `swarm_peers.json`, `downloads.json`).
- **Ajustes y Seguridad**
  - Menú lateral por categorías (11 secciones), `hub_host` (`127.0.0.1` / `0.0.0.0`) y puertos editables, editor visual de endpoints, estado real de Pirate Face y tabla de Mirror local (abrir / borrar).
  - `proxy_guard` (`flag` / `block`), histórico persistente en SQLite (`security_events`) con `snippet` del contenido flageado.
  - Monitor de **Tasks activas** (Hermes y motores) con barra segmentada de RAM y botón *Matar*.
  - **Soft-Steer** anti-bucle (1 reintento guiado) + simulador sin modelo.

---

## Pendiente — Sprint 2

- [ ] **Auto-selección de modelo eficiente por nodo**
  - Reutilizar `core/domain/hardware.py` para elegir y arrancar automáticamente el motor y modelo óptimo disponible en disco al unirse al Swarm.
- [ ] **Sandboxing estricto + cola de tareas en el Hub Central**
  - Cola de tareas firmadas, cuotas de tokens/concurrencia y timeout por nodo.
  - Propagar flags de `proxy_guard` / histórico de alertas al Hub Central.
  - *Kill-switch* local explícito por nodo ("solo inferencia").
- [x] **Hermes / Pi como punto único + rol reviewer vía MCP (`/mcp`)**
  - Conexión MCP nativa de Hermes/Pi y herramienta `swarm_review` con instrucciones de revisión de solo lectura, límites de entrada y separación opcional autor/reviewer; el resultado es consultivo y no publica ni ejecuta código.
  - `/mcp` expone `swarm_list_models`, `swarm_ask` y `swarm_review`; la sincronización conserva las cabeceras de autenticación existentes.
  - Flujo ES/EN en `docs/reviewer.md`; verificado con `tests/test_swarm_mcp.py` y los tests del Hub.
- [x] **Bootstrap automático de Webapp para instalaciones limpias de `hermes-central`**
  - Entry point con API nativa de Hermes: Webapp `:9120`, plugin de auth, hash scrypt, secreto de sesión, proveedor y MCP autenticado; no reemplaza configuraciones migradas.
  - Sin credenciales explícitas genera una contraseña en un archivo privado, nunca en logs. Verificado contra la imagen Hermes instalada en un contenedor temporal sin red y con tests de primer arranque/migración.
- [x] **Gestión remota de nodos headless (2× Mac mini M4)**
  - `setup/setup.sh` genera/activa el LaunchAgent y ofrece `--enable-wake` explícito para `pmset autorestart/womp`, además de preparar SSH sin reemplazar claves.
  - `--remote-update user@host` valida el destino, actualiza el repo sin pisar cambios locales y reinicia únicamente el LaunchAgent de SlickHub. Tests con SSH simulado; no se han cambiado ajustes de energía ni servicios de los Macs reales.
- [ ] **Asistente guiado paso a paso (objetivo: "chaval de 12 años")**
  - 4 pantallas simples con barra persistente de recursos del equipo:
    1. Escaneo del equipo (GPU/VRAM, RAM, disco).
    2. Elección de perfil (**Velocidad / Equilibrio / Precisión**) con recomendación automática.
    3. Descarga guiada + preparación del motor.
    4. Lanzar y probar con chat rápido integrado.
- [x] **Script interactivo todo-en-uno de despliegue (`deploy.sh`)**
  - Menú de usuario en terminal para:
    - Despliegue limpio desde cero (Hub Central + opción de Hermes Central + `.env` automático + Webapp y auth).
    - Migración guiada desde un Hermes local (Windows / macOS / Linux).
    - Actualización de una instalación existente (`git pull` + rebuild sin perder datos).
    - Reparación / doctor (permisos `10000:10000`, `WIZZA_API_KEY`, header `/mcp`, URLs internas `slickhub-hub:8765`, rutas Windows residuales).
- [x] **Control de usuarios en el Hub Central (`user` / `password` / CAPTCHA)**
  - Autenticación del frontal web del Hub Central con usuario, contraseña (hash seguro) y CAPTCHA anti-bot en el login, al estilo de `mainframe` / `family-forge`.
  - Sesiones `HttpOnly` de 12 horas, cierre de sesión, protección de origen y límites de intentos; primer registro autorizado por `HUB_API_KEY` o restringido a loopback si no existe clave.
  - Verificado con `tests/test_hub_central.py` y Chrome real en `tests/test_browser_smoke.py`, incluidos alta, recarga, expiración, reentrada, cierre, MCP y tema CLASSIC.
- [ ] **Tab `Hermes` embebida (iframe) en los nodos**
  - Mostrar la Webapp de Hermes directamente dentro de una tab en la app de cada nodo (Tauri / navegador) sin salir a otra ventana.
  - En modo `branch`, apuntar automáticamente a `http://<hub-host>:9120` (configurable); en modo `Standalone`/`Ad-hoc`, apuntar al Hermes local (`http://127.0.0.1:9120`).
  - Manejar aviso claro y botón *Abrir en navegador* si el servidor remoto bloquea framing (`X-Frame-Options` / CSP) o si es HTTP mixto.

---

## Pendiente — Sprint 3

- [ ] **Toggle Modo Sencillo / Modo Avanzado** (apoyado en el asistente guiado).
- [ ] **Servicio de Scouting automático** (HuggingFace + Reddit) filtrado por hardware con caché local.
- [ ] **Carga rápida (Quick Load)** en 1 clic: sugerencia → descarga → arranque → sync Hermes/Pi.
- [x] **Auto-updater firmado de Tauri (`tauri-plugin-updater`)**
  - Plugin y menú habilitados solo en builds firmadas; CI deriva la clave pública desde `TAURI_SIGNING_PRIVATE_KEY`, genera artefactos/manifest y rechaza secretos inválidos sin degradar a actualizaciones sin firma.
  - Esqueleto y prueba local de firma/verificación listos. Único requisito externo: añadir la clave privada de publicación a GitHub Secrets (y su contraseña si la clave está cifrada); la primera release firmada real todavía necesita publicarse. Ver `docs/updater.md`.
