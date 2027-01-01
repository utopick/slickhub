# SlickHub Roadmap

Plan de sprints para evolucionar SlickHub hacia un enjambre local plug-and-play sencillo de usar y gestionar.

---

## Sprint 2 — Swarm autónomo e integración con agentes (Actual)

**Objetivo:** que cualquier equipo de casa (PC Windows, Mac mini M4, Linux, servidor casero) se instale, descubra a los demás y empiece a colaborar automáticamente.

- **Auto-selección de modelo eficiente por nodo**
  - Detectar hardware (VRAM / memoria unificada / disco / arquitectura) y elegir automáticamente el motor óptimo y el modelo más eficiente disponible en disco.
  - Arrancar en segundo plano sin intervención manual cuando el nodo se une al Swarm.
- **Descubrimiento y emparejamiento sin fricción ("Skynet doméstico")**
  - Autodescubrimiento LAN por beacon UDP + emparejamiento rápido.
  - Sincronización live del estado de motores y modelos en toda la malla.
- **Sincronización live con Hermes y Pi (corregido)**
  - Exponer únicamente motores **activos/online** y los modelos disponibles en ellos.
  - Ordenar siempre **primero el modelo ya cargado** en memoria/VRAM.
  - Podar proveedores antiguos gestionados por SlickHub (`*-lan`, `swarm`) cuando un motor se detiene o un peer se desconecta.
- **Hermes / Pi como punto único de entrada y salida**
  - Plugin o integración nativa en Hermes (y equivalente en Pi) para hablar con el Swarm y delegar tareas.
  - **Rol de reviewer (p. ej. Antigravity):** conectar agentes externos vía MCP (`/mcp`) para revisar, coordinar y conversar con otros nodos/agentes del Swarm como pares.
- **Swarm multi-red y P2P vía Hub de control**
  - Conectar equipos en redes distintas (no solo LAN) mediante un **Hub / servidor de control** (`hub_central.py`, Docker sin GPU) que coordine el descubrimiento y el enlace WebSocket saliente (cero puertos abiertos en los nodos).
  - **Modo `branch` (nodo rama):** al unirse al Hub central, el nodo oculta en su UI local las tabs que pasan a ser gestionadas por el Hub (Swarm, Monitor global, flags/auditoría central) y muestra solo su control local (Motores, Modelos, GPU y estado de conexión con botón *Salir del Swarm*).
  - **Frontal del Hub central con tabs:** **Nodos / Red** (aprobar/rechazar/revocar), **Swarm / Modelos** (catálogo agregado `nodo/modelo` y mapa) y **Seguridad / Flags** (reglas centralizadas, alertas y auditoría).
  - **Cola de recepción de tareas y envío de resultados:** cada nodo anuncia su capacidad (modelo cargado, VRAM/RAM, latencia), recibe tareas firmadas/autorizadas, las ejecuta y devuelve el resultado al solicitante sin exponer puertos innecesarios.
  - **Sandboxing estricto de ejecución (anti-botnet):**
    - Aislamiento por defecto para cualquier tarea remota: los modelos **solo pueden devolver texto/JSON estructurado** (sin ejecución de shell, sin acceso al sistema de archivos del host, sin llamadas de red salientes desde el worker).
    - Autenticación mutua entre nodos/hub (tokens rotables / claves por peer), límites de concurrencia, timeout, cuota de tokens y *kill-switch* local por nodo ("solo tareas de mis peers / aceptar solo inferencia").
    - Registro auditable de quién envió cada tarea y cuándo, sin persistir secretos en los logs.
- **Gestión remota de nodos headless (prioridad: 2× Mac mini M4)**
  - SSH + Tailscale/LAN, `pmset` para Wake-on-LAN / `autorestart`, arranque como servicio (`launchd`) y actualización remota con `setup/setup.sh`.
- **Asistente guiado paso a paso (Onboarding para cualquiera — objetivo: "chaval de 12 años")**
  - Flujo de pantallas guiadas de principio a fin sin jerga técnica:
    1. **Escaneo del equipo:** detecta GPU/VRAM, RAM unificada y espacio en disco, y mantiene un **resumen persistente** visible en la parte superior/lateral durante todo el asistente.
    2. **Elección de perfil:** 3 tarjetas simples según sus recursos reales — **Velocidad**, **Equilibrio** o **Precisión** — recomendando automáticamente el motor y modelo óptimo.
    3. **Descarga guiada:** descarga el modelo elegido (con barra de progreso clara y reanudación) y prepara el motor óptimo en segundo plano.
    4. **Lanzar y probar:** arranca el modelo/agente en 1 clic y ofrece un chat/prueba rápida integrada para confirmar que la IA local ya responde.

---

## Sprint 3 — Modo Sencillo + Scouting automático (Planificado)

**Objetivo:** que cualquier usuario sin conocimientos técnicos pueda desplegar y usar modelos locales en dos clics, manteniendo la interfaz actual como **Modo Avanzado**.

- **Toggle Modo Sencillo / Modo Avanzado**
  - La interfaz actual se conserva completa como **Modo Avanzado**.
  - El **Modo Sencillo** se convierte en la vista por defecto:
    - Estado en una frase ("Listo · usando Mac mini M4 + PC RTX").
    - 1 botón para descargar/arrancar el modelo recomendado para el equipo.
    - 1 bloque para conectar Hermes / Pi o abrir chat.
    - Lista mínima de nodos del Swarm y estado (encendido / en reposo / apagado).
- **Servicio de Scouting (HuggingFace + Reddit)**
  - Servicio periódico independiente (p. ej. `scout` en segundo plano o CLI/endpoint `/api/scout`) que monitoriza:
    - **HuggingFace:** nuevos modelos ligeros/eficientes compatibles con los motores soportados (`.gguf`, `.basalt`, MLX).
    - **Reddit** (p. ej. `r/LocalLLaMA`, `r/MLX`): lanzamientos y valoraciones de la comunidad sobre modelos sencillos y nuevos motores.
  - Filtrado y puntuación automática según el hardware detectado (VRAM/RAM/OS) y el motor disponible.
  - Caché local con sugerencias en el Modo Sencillo ("Nuevo modelo recomendado para tu equipo — Cargar en 1 clic") sin tocar el catálogo manualmente.
- **Carga rápida (Quick Load)**
  - Flujo guiado: sugerencia → descarga reanudable (HF / Pirate Face) → arranque en el motor óptimo → sincronización automática con Hermes y Pi.
- **Empaquetado Desktop (Tauri v2) + Modo Headless**
  - **Modo Headless (`run_server.py --headless`):** ejecuta solo el backend Python + UI web sin ventana/systray, ideal para Mac mini M4 (`launchd`), Linux (`systemd`) o servidores Windows.
  - **Modo Desktop (`src-tauri/`):** wrapper ligero en Tauri v2 que lanza el mismo backend como *sidecar*, añade systray nativo multiplataforma, autostart y *auto-updater* firmado desde GitHub Releases (`.app`/`.dmg` en macOS, `.exe`/`.msi` en Windows).
- **Traffic Monitor global del enjambre (Swarm)**
  - Agregar en la pestaña **Monitor** el tráfico en tiempo real de **todos los nodos emparejados** (no solo las peticiones que pasan por este Hub), mediante endpoint autenticado por peer (p. ej. `/api/swarm/connections`).
  - Topología completa cliente → nodo receptor → motor/modelo, con alertas centralizadas de comandos flageados/bloqueados (`proxy_guard`) y filtros por nodo/estado.
