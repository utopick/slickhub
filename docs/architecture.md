# Architecture — SlickHub

This project follows a **pragmatic hexagonal architecture** so pure business rules stay testable and decoupled from FastAPI, OS processes, and external inference engines.

## Repository Layout

```text
slickhub/
├── core/
│   ├── domain/          # Pure rules (no FastAPI / HTTP / OS side effects)
│   │   ├── hardware.py  # GPU arch detection, engine compat, model fit scoring
│   │   └── swarm_mcp.py # JSON-RPC 2.0 MCP tools, catalog snapshot & auto-sync digest
│   ├── ports/           # Protocol contracts defining hexagon boundaries
│   │   ├── os_port.py
│   │   └── swarm_mcp_port.py
│   └── adapters/        # Inbound/outbound bridges
│       ├── agent_sync.py
│       ├── hub_swarm_bridge.py
│       ├── mcp_http.py  # FastAPI StreamableHTTP /mcp router
│       └── os/          # darwin.py, linux.py, windows.py, _posix.py
├── anti_loop.py         # Pure anti-loop guard & streaming LoopMonitor
├── swarm.py             # LAN UDP discovery, PIN pairing & peer client
├── hermes_plugins.py    # Hermes plugin auto-config (Hindsight)
├── server.py            # FastAPI inbound adapter + engine/download adapters
├── static/
│   ├── index.html       # Single-page web UI
│   └── i18n/            # es.json / en.json semantic translation dictionaries
├── config/              # Local JSON configs (git-ignored; keeps .gitkeep & example)
├── db/                  # Runtime SQLite DB (git-ignored; keeps .gitkeep)
├── docs/
│   ├── architecture.md  # This document
│   └── assets/diagrams/ # Editorial SVG diagrams matching the UI palette
├── setup/
│   ├── start-tray.ps1   # Windows systray launcher (zero extra deps)
│   ├── start-tray.cmd   # Double-click wrapper for systray launcher
│   ├── start.cmd        # Localhost launcher
│   ├── start-lan.cmd    # LAN launcher
│   └── setup.ps1 / .sh  # OS bootstrap & autostart scripts
└── tests/
    ├── test_amd_hardware.py
    ├── test_anti_loop.py
    ├── test_hermes_plugins.py
    ├── test_swarm.py
    └── test_swarm_mcp.py
```

## Hexagonal Architecture

```mermaid
flowchart LR
    subgraph Inbound["Inbound Adapters"]
        UI["Web UI (static/index.html)"]
        Tray["Windows Systray (setup/start-tray.ps1)"]
        Agents["Pi / Hermes / OpenAI Clients"]
    end

    subgraph App["API & Orchestration (server.py)"]
        Routes["FastAPI Routes + /v1 Proxy"]
    end

    subgraph Core["Hexagonal Core (core/)"]
        Ports["Ports (Protocols)"]
        HW["domain/hardware.py"]
        AL["anti_loop.py"]
    end

    subgraph Outbound["Outbound Adapters"]
        Engines["Engines: Basalt-Ada / Basalt-Ampere / QEngine / Wizza / Ollama / MLX"]
        Swarm["Swarm LAN (swarm.py)"]
        DL["Pirate Face (BitTorrent) + HF HTTP"]
        Store["SQLite (db/telemetry.db) & JSON (config/)"]
    end

    UI --> Routes
    Tray --> Routes
    Agents --> Routes
    Routes --> Ports
    Ports --> HW
    Ports --> AL
    Routes --> Engines
    Routes --> Swarm
    Routes --> DL
    Routes --> Store
```

## OpenAI Proxy & Anti-Loop Flow (`/v1/chat/completions`)

```mermaid
sequenceDiagram
    participant Client as Pi / Hermes
    participant Proxy as Hub Proxy (:8765/v1)
    participant Guard as anti_loop.LoopMonitor
    participant Engine as Local Engine / Swarm Peer

    Client->>Proxy: POST /v1/chat/completions
    Proxy->>Guard: apply_request_guards(body, settings)
    Guard-->>Proxy: presence_penalty / temp / enable_thinking
    Proxy->>Engine: Forward request (SSE stream)
    loop Streaming chunks
        Engine-->>Proxy: delta (reasoning_content / content)
        Proxy->>Guard: feed_reasoning() / feed_content()
        alt Loop or thinking budget exceeded
            Guard-->>Proxy: stop (repetition_loop / thinking_budget)
            Proxy-->>Client: Graceful cut note + [DONE]
        else Clean chunk
            Proxy-->>Client: Forward SSE chunk
        end
    end
```

## Hardware-Fit & Download Source Choice

```mermaid
flowchart TD
    Start["GET /api/catalog"] --> Probe["Detect GPU arch, VRAM, RAM, Disk MB/s"]
    Probe --> Fit["core/domain/hardware.py evaluate_model_fit()"]
    Fit --> Badge1["Cabe en VRAM / Justo"]
    Fit --> Badge2["MoE + RAM"]
    Fit --> Badge3["Offload RAM / Excede"]

    DL["Start Download (PF + HF)"] --> Check{"Torrent stale?"}
    Check -- "No" --> Run["Download completes"]
    Check -- "Yes (rev mismatch)" --> Pause["Pause & show choice"]
    Pause --> OptT["Usar Torrent (swarm rev)"]
    Pause --> OptH["Usar HTTP (latest HF rev)"]
```
