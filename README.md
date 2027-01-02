<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/slickhub-dark.png">
    <img src="docs/assets/slickhub-light.png" width="480" alt="SlickHub">
  </picture>
  <br>
  <strong>Simple, fast local AI control plane.</strong>
  <br>
  Manage local LLM engines, download hardware-fitted models, run quick benchmarks, and sync coding agents (<strong>Pi</strong>, <strong>Hermes</strong>) over localhost or LAN.
</p>

<p align="center">
  <a href="#quick-start"><img src="https://img.shields.io/badge/Python-3.11%2B-38BDF8?style=for-the-badge&amp;labelColor=0D1117&amp;logo=python&amp;logoColor=38BDF8" alt="Python 3.11+"></a>
  <a href="#supported-engines--ports"><img src="https://img.shields.io/badge/API-OpenAI%20%2F%20v1-34D399?style=for-the-badge&amp;labelColor=0D1117" alt="OpenAI /v1 API"></a>
  <a href="#quick-start"><img src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-F0F6FC?style=for-the-badge&amp;labelColor=0D1117" alt="Windows | macOS | Linux"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-94A3B8?style=for-the-badge&amp;labelColor=0D1117" alt="License Apache 2.0"></a>
</p>

<p align="center">
  <a href="#features">Features</a> &nbsp; · &nbsp;
  <a href="#architecture">Architecture</a> &nbsp; · &nbsp;
  <a href="#swarm-lan--internode-testing">Swarm &amp; Testing</a> &nbsp; · &nbsp;
  <a href="#quick-start">Quick Start</a> &nbsp; · &nbsp;
  <a href="#central-hub-docker">Central Hub</a> &nbsp; · &nbsp;
  <a href="#supported-engines--ports">Engines</a> &nbsp; · &nbsp;
  <a href="#configuration">Configuration</a>
</p>

---

For the guided setup and its current limits, see [node setup](docs/node-setup.md). The [remote inference boundary](docs/remote-tasks.md), [MCP reviewer workflow](docs/reviewer.md), [Docker deployment](deploy/central-hub/README.md) and [signed updater setup](docs/updater.md) describe how these pieces are configured and tested.

## Features

- **Unified Dashboard** — Live GPU, VRAM, RAM, CPU, and disk telemetry with history charts.
- **Engine Manager** — One-click install, start, stop, and autostart with automatic GPU architecture compatibility tags (`★ Recommended` for Ada, Ampere, Blackwell, Apple Silicon, or CPU).
- **Model Catalog & Resumable Downloads** — Curated models with hardware-fit tags based on your **VRAM**, **RAM**, and **disk speed** (`NVMe` / `SSD` / `HDD`), plus a `★ Recommended` tab. Hybrid **Pirate Face (BitTorrent) + HuggingFace HTTP** downloads with auto-resume.
- **OpenAI-Compatible Proxy (`/v1`)** — Built-in proxy with configurable **anti-loop & thinking-budget guard** (`presence_penalty`, `avoid_greedy`, `disable_thinking`, `concise_prompt`, repetition detection).
- **Agent Sync** — Auto-sync models to **Pi Coding Agent** (`~/.pi/agent/models.json`) and **Hermes Agent** (`~/.hermes/config.yaml`), with a toggle to route through the Hub proxy (`:8765/v1`).
- **Swarm LAN & MCP Server (`/mcp`)** — Discover and pair other `SlickHub` nodes on your LAN via UDP beacon (`:47831`) + rotating 4-digit PIN pairing, share models as `<peer>/<model>`, and expose live `swarm_list_models` / `swarm_ask` tools over StreamableHTTP MCP.
- **Two-Mode Swarm Quick Testing** — Verify both individual model health (**Direct test — 1 node**) and real cross-machine communication (**Internode dialog — A ↔ B**) directly from the **Swarm** tab.

---

## Screenshots

<p align="center">
  <img src="docs/assets/screenshots/hub-central-phosphor.jpg" width="49%" alt="SlickHub Central Hub — Phosphor CRT">
  <img src="docs/assets/screenshots/hub-central-synth.jpg" width="49%" alt="SlickHub Central Hub — Synth CRT">
</p>

## Architecture

![SlickHub Hexagonal Control Plane](docs/assets/diagrams/architecture-overview.svg)

See [docs/architecture.md](docs/architecture.md) for the full hexagonal layout, domain boundaries, and module map.

---

## Swarm LAN & Internode Testing

![Swarm Discovery, Pairing & Internode Dialog](docs/assets/diagrams/swarm-internode-flow.svg)

1. **Zero-broker LAN Discovery & Pairing**
   - Nodes broadcast a UDP beacon on port `:47831` every 5 seconds (peers expire after 25 seconds).
   - Pairing uses a rotating **4-digit PIN** (`10s` TTL, max `5` attempts per window, single-use) that exchanges a shared 256-bit Bearer token.
   - Paired peer models are automatically routed through `:8765/v1` using `<peer_name>/<model_id>`.

2. **Two Distinct Quick Tests (`Swarm → ⚡ Quick Test`)**
   - **Direct test (1 node)** — Sends a streaming prompt via `/api/test` → `/v1/chat/completions` to any local or remote Swarm model, showing `TTFT`, `tok/s`, `tokens`, and total latency. The same **`swarm (Swarm Proxy /v1)`** endpoint is also available in **Benchmark & Agents** for persistent efficiency comparisons.
   - **Internode dialog (A ↔ B)** — Selects two Swarm models (defaulting to a local model and a remote `<peer>/<model>` when paired) and runs a live multi-turn conversation (`2–10` turns) through `/v1/chat/completions` with role swapping, `X-Hub-No-Think: 1`, `X-Hub-Agent: Swarm-Dialog`, streaming bubbles, per-turn latency/throughput metrics, and an instant **Stop** button (`AbortController`).

3. **MCP Server (`/mcp`)**
   - StreamableHTTP JSON-RPC 2.0 endpoint exposing `swarm_list_models` and `swarm_ask` so Hermes, Pi, or other MCP clients can discover new nodes and delegate prompts dynamically without restarting.

---

> [!TIP]
> The editorial diagrams above live in `docs/assets/diagrams/` as crisp SVGs matching the SlickHub dark cockpit palette (`#080b10` / `#0f141e` / `#3ce5b4` / `#3b82f6` / `#f5b951`).

---

## Quick Start

### Requirements
- **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/)
- Windows 10/11 (NVIDIA CUDA recommended), macOS (Apple Silicon MLX), or Linux

### 1. Clone & install
```bash
git clone https://github.com/utopick/slickhub.git
cd slickhub
```

Run the setup script for your OS:

- **Windows (PowerShell):**
  ```powershell
  .\setup\setup.ps1
  ```
- **macOS / Linux:**
  ```bash
  chmod +x setup/setup.sh && ./setup/setup.sh
  ```

This installs dependencies via `uv sync` and creates a local `config/config.json` from `config/config.example.json` (git-ignored).

### 2. Start the Hub

- **Windows (localhost only):** double-click `setup\start.cmd`
- **Windows (LAN access):** double-click `setup\start-lan.cmd`
- **Windows (background / systray):** double-click `setup\start-tray.cmd` (adds a tray icon with Open / Restart / View Log / Quit; run `setup\setup-autostart-and-firewall.ps1` once to start it at boot and open TCP port `8765`)
- **macOS / Linux:**
  ```bash
  uv run uvicorn server:app --host 0.0.0.0 --port 8765
  ```

Open **`http://127.0.0.1:8765`** in your browser.

---

## Central Hub (Docker)

Run a lightweight, **GPU-less Central Hub** on any server/VPS/NAS so every worker node (Windows, macOS, Linux) connects **outbound only** via WebSocket (`WS /ws/node`) with **zero open ports** at home. Includes a built-in web dashboard (`GET /`) to **approve / reject / revoke** nodes and an optional **Hermes Central** profile.

### Deploy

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

### Update

```bash
cd slickhub && git pull && cd deploy/central-hub && docker compose up -d --build
```

Open **`http://<SERVER-IP>:8765/`** and enter your `HUB_API_KEY` at the top to view the dashboard and manage node enrollment.

> Multi-arch Docker images (`linux/amd64`, `linux/arm64`) are also published to `ghcr.io/utopick/slickhub-hub:latest` via GitHub Actions. See [deploy/central-hub/README.md](deploy/central-hub/README.md) for details.

---

## Supported Engines & Ports

| Engine | Default Port | Best For |
| :--- | :---: | :--- |
| **Basalt-Ada / Strata** | `:8080` | NVIDIA **Ada** (`sm_89`, RTX 40xx) · `.basalt` |
| **Basalt-Ampere** | `:8083` | NVIDIA **Ampere** (`sm_86`/`sm_80`, RTX 30xx / A100 / A6000) · `.basalt` |
| **QEngine** | `:8004` | NVIDIA **Blackwell** (`sm_120`, RTX 50xx) & RTX 30/40/50 · OpenAI + Anthropic API |
| **Wizza Engine** | `:8090` | NVIDIA CUDA 12 · GGUF Auto Pack & AutoTune |
| **llama-server** | `:8081` | General GGUF (GPU / CPU offload) |
| **MLX LM / MLX VLM** | `:8082` / `:8084` | **Apple Silicon** (M1–M5, Metal / unified memory) |
| **Unsloth Server** | `:8888` | Unsloth Desktop (GGUF / QLoRA) |
| **Ollama** | `:11434` | Easy GGUF models on GPU or CPU |
| **LM Studio** | `:1234` | Existing LM Studio local server |

The **Engines** tab detects your GPU automatically and highlights the optimal engine with **`★ Recommended`**.

---

## Configuration

All local settings and secrets live in `config/config.json` (git-ignored). Common keys:

| Key | Env Var | Default |
| :--- | :--- | :--- |
| `download_dir` | — | `E:\AI\models` (or configured in Settings) |
| `engines_dir` | `HUB_ENGINES_DIR` | Parent engines directory |
| `basalt_root` | `HUB_BASALT_ROOT` | `<engines_dir>\basalt-ada\basalt-v0.11.0-ada.3-windows-x64` |
| `basalt_ampere_root` | `HUB_BASALT_AMPERE_ROOT` | `<engines_dir>\basalt-ampere\basalt-v0.11.0-ampere.4-windows-x64` |
| `sync_via_proxy` | — | `false` (enable in **Benchmark & Agents** to route Pi/Hermes via `:8765/v1`) |
| `anti_loop` | — | Configurable in **Settings → Anti-loop Guard** |

For architecture and diagrams, see [docs/architecture.md](docs/architecture.md).

---

## Anti-Loop Proxy (`/v1`)

![OpenAI Proxy & Anti-Loop Pipeline](docs/assets/diagrams/proxy-antiloop-flow.svg)

Enable **"Route through Hub proxy (`:8765/v1`)"** in **Benchmark & Agents** and re-sync **Pi** / **Hermes** so requests pass through `/v1/chat/completions` on the Hub instead of hitting the engine directly. Configure `presence_penalty`, `avoid_greedy`, `disable_thinking`, `concise_prompt`, and repetition limits under **Settings**.
