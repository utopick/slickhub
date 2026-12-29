# click-click-chat

A lightweight, single-pane-of-glass web dashboard to manage local LLM engines, download models, run quick benchmarks, and connect coding agents (**Pi**, **Hermes**) over localhost or your LAN.

*Click, click, chat.*

---

## Features

- **Unified Dashboard** — Live GPU, VRAM, RAM, CPU, and disk telemetry with history charts.
- **Engine Manager** — One-click install, start, stop, and autostart with automatic GPU architecture compatibility tags (`★ Recommended` for Ada, Ampere, Blackwell, Apple Silicon, or CPU).
- **Model Catalog & Resumable Downloads** — Curated models with hardware-fit tags based on your **VRAM**, **RAM**, and **disk speed** (`NVMe` / `SSD` / `HDD`), plus a `★ Recommended` tab. Hybrid **Pirate Face (BitTorrent) + HuggingFace HTTP** downloads with auto-resume.
- **OpenAI-Compatible Proxy (`/v1`)** — Built-in proxy with configurable **anti-loop & thinking-budget guard** (`presence_penalty`, `avoid_greedy`, `disable_thinking`, `concise_prompt`, repetition detection).
- **Agent Sync** — Auto-sync models to **Pi Coding Agent** (`~/.pi/agent/models.json`) and **Hermes Agent** (`~/.hermes/config.yaml`), with a toggle to route through the Hub proxy (`:8765/v1`).
- **Swarm LAN** — Discover and pair other `click-click-chat` nodes on your LAN via UDP beacon + PIN pairing to share models.

---

## Screenshot

![click-click-chat — Benchmark & Agents](docs/screenshots/agents.png)

---

## Quick Start

### Requirements
- **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/)
- Windows 10/11 (NVIDIA CUDA recommended), macOS (Apple Silicon MLX), or Linux

### 1. Clone & install
```bash
git clone https://github.com/utopick/click-click-chat.git
cd click-click-chat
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

For architecture and Mermaid diagrams, see [docs/architecture.md](docs/architecture.md). For macOS Apple Silicon setup details, see [docs/MACOS_DEPLOY.md](docs/MACOS_DEPLOY.md).

---

## Anti-Loop Proxy (`/v1`)

Enable **"Route through Hub proxy (`:8765/v1`)"** in **Benchmark & Agents** and re-sync **Pi** / **Hermes** so requests pass through `/v1/chat/completions` on the Hub instead of hitting the engine directly. Configure `presence_penalty`, `avoid_greedy`, `disable_thinking`, `concise_prompt`, and repetition limits under **Settings**.
