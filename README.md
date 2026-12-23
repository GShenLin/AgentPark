<p align="center">
  <img src="docs/assets/hero-en.png" alt="AgentPark — Turn AI into Your Collaborative Team" width="100%" />
</p>

<h1 align="center">AgentPark</h1>

<p align="center">
  <strong>A Programmable Multi-Agent Platform · Visual Board, Multi-Runtime Orchestration &amp; Cross-Device Mesh</strong>
</p>

<p align="center">
  <strong>English</strong> · <a href="./README.zh.md">简体中文</a>
</p>

<p align="center">
  <a href="https://github.com/GShenLin/AgentPark/stargazers"><img src="https://img.shields.io/github/stars/GShenLin/AgentPark?style=for-the-badge" alt="GitHub Stars" /></a>
  <a href="https://github.com/GShenLin/AgentPark/releases"><img src="https://img.shields.io/github/v/release/GShenLin/AgentPark?style=for-the-badge" alt="Latest Release" /></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=for-the-badge" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS%20%7C%20Android-7C3AED?style=for-the-badge" alt="Supported Platforms" />
</p>

<p align="center">
  <a href="docs/GettingStart.md">Quick Start</a> ·
  <a href="docs/platform-concepts.md">Core Concepts</a> ·
  <a href="docs/workflows.md">Workflows</a> ·
  <a href="docs/agent-groups-guide.md">Agent Groups</a> ·
  <a href="docs/harness.md">Harnesses &amp; ACP</a> ·
  <a href="docs/android.md">Android App</a> ·
  <a href="docs/settings/README.md">Settings Manual</a> ·
  <a href="docs/README.md">All Docs</a>
</p>

> **Self-Hosting &amp; Credentials Note:** Configure your own model API keys or OAuth accounts locally in Settings. Any coordinator IP such as `203.0.113.10` in documentation is a reserved example address — for self-hosted cross-device services, configure your own endpoint, TLS certificate, and client trust before building mobile clients. See [P2P &amp; Deployment Notes](docs/peer-network.md).

---

## What is AgentPark?

**AgentPark** turns AI models and coding agents into a programmable, visual collaborative team running on your own devices.

Start with a single Agent conversation — pick a model, assign a working directory, attach tools, Skills, MCP servers, or local knowledge bases, and save proven setups as reusable presets. Then combine **different models and Agent runtimes on one visual board** using directed graph workflows, multi-agent collaboration groups, scheduled tasks, and runtime events — and pick up your work seamlessly from your browser, Windows floating node windows, or the standalone Android app.

<p align="center">
  <img src="docs/assets/ui-board-overview.png" alt="AgentPark Visual Board with Collaboration Group and Workflow" width="100%" />
</p>

### Why AgentPark?

| Capability | What You Can Do |
| --- | --- |
| **Dual-View Visual Workspace** | Switch cleanly between focused **Multi-Session Chat** and the interactive **Visual Board**; manage projects, presets, skills, and scheduled tasks from one unified sidebar. |
| **Built-in Agent + 10 Harnesses + 11 ACP Targets** | Run AgentPark's own runtime alongside **Codex, Claude Code, OpenClaw, DeepSeek Harness, MiniMax Code, OpenCode, Antigravity, Gemini CLI, Pi, and Hermes Agent**, or drive **11 native ACP targets** with multi-session and live mid-turn steering. |
| **Multi-Agent Collaboration Groups** | Group multiple Agents (even across different runtimes) with a shared objective, member roles, task dependencies, verification evidence, and automatic parallel sessions. |
| **Built-in Git View &amp; Workspace Tools** | Review status, inspect and edit side-by-side diffs inline, stage/commit/fetch/pull/push on local or `LinkToRemote` workspaces, plus async console sessions and Windows Computer Use. |
| **Verifiable Knowledge &amp; Lasting Memory** | Build local folder knowledge bases (PDF, Markdown, TXT, Word, Excel) with hybrid search and exact citations; combine background context compaction with traceable node-level long-term memory. |
| **Standalone Android Node &amp; P2P Mesh** | Android `0.4.9` embeds **Python 3.12 (Chaquopy) + libwebrtc** to run local Agents directly on your phone and switch in one tap to remote PC Boards over E2EE WebRTC P2P. |
| **Built-in Resilience &amp; Gateway** | Auto-retry HTTP `503` / `server_is_overloaded` every 5 seconds while preserving turn progress and tool outputs (with live desktop/mobile countdown &amp; P2P backup egress); expose selected models via the Public Model Gateway with billing and full audits. |

---

## Visual Tour

### Multi-Session Conversation &amp; Unified Workspace

Each Agent keeps an independent, resizable session sidebar, clean Markdown rendering, collapsible reasoning/tool traces, attachments, selection side-chat, and one-click knowledge deposit.

<p align="center">
  <img src="docs/assets/ui-agent-conversation.png" alt="AgentPark Multi-Session Conversation View" width="100%" />
</p>

### Multi-Agent Collaboration Groups

Box-select Agents on the Board and press **`G`** to form a squad. Define a shared goal, assign tasks with prerequisite dependencies, require concrete verification evidence, and direct messages to the group leader, a specific member, or the entire team.

<p align="center">
  <img src="docs/assets/ui-group-collaboration.png" alt="AgentPark Collaboration Group Tasks and Activity Panel" width="100%" />
</p>

### Built-in Git View (Local &amp; Remote Workspaces)

Inspect staged, unstaged, and untracked files, edit diffs inline with `Ctrl+S`, and run stage, discard, commit, fetch, pull, and push directly from any `Agent`, `Codex`, `Claude`, or `ACP` workspace — including remote `LinkToRemote` machines.

<p align="center">
  <img src="docs/assets/ui-git-view.png" alt="AgentPark Built-in Git View and Inline Diff Editor" width="100%" />
</p>

---

## Platform Architecture

<p align="center">
  <img src="docs/assets/architecture-overview.png" alt="AgentPark 4-Layer Platform Architecture" width="100%" />
</p>

| Core Object | Responsibility |
| --- | --- |
| **Provider / Model** | Service endpoint, protocol, credentials (API Key / OAuth / ChatGPT Plan / Vertex ADC), and the specific model ID requested. |
| **Runtime / Harness / ACP** | Execution engine managing reasoning turns, tool calls, native sessions, and permissions. |
| **Agent (Node)** | A running instance with its own identity, configuration, working directory, sessions, and persistent history; can also be a deterministic non-LLM node. |
| **Expert Preset (Profile)** | Reusable role template storing instructions, tools, skills, and event rules (keeping local model selections separate for safe sharing). |
| **Graph / Board** | Project workspace containing Agents, output routes, layout, and Collaboration Groups. |
| **Group** | Shared plan, roles, dependency-scheduled tasks, and activity log — members retain their own runtimes and histories. |
| **Runtime Events &amp; Cron** | Global or per-Agent reactions (`OnInput`, `ToolFailure`, `WorkPersisted`, `WorkFailed`, etc.) and scheduled task triggers. |

See [Core Concepts &amp; Lifecycle](docs/platform-concepts.md) and [Architecture Overview](docs/architecture/agentpark-architecture-overview.md) for full contracts.

---

## Quick Start

### Option 1 — Run from Source

**Prerequisites:** Git, Python with `pip` (**Python 3.12** recommended), and Node.js/npm (**Node.js 22.12+** for WebUI and Windows node windows). You will configure your own model accounts in Settings.

**Windows (PowerShell, project root):**

```powershell
.\build_and_run.bat
```

Windows builds require Visual Studio C++ Build Tools, the Windows SDK, and MSVC Rust and Cargo 1.92 or later matching your Python architecture. If Rust is missing or incompatible, enter `Y` to install or update the stable toolchain. The launcher uses WinGet if rustup is missing. Any other answer cancels startup. Background launches never install Rust automatically.

**Linux / macOS (POSIX shell, project root):**

```sh
sh ./build_and_run.sh server
```

Open **`http://127.0.0.1:8766`** in your browser (default listening address `0.0.0.0:8766`; check startup logs if changed or port-shifted).

> **Note:** On Windows, `build_and_run.bat` also prepares Electron node-window dependencies, builds the WebUI, starts the background server with health checks, and launches the Companion CLI. For virtual environments or step-by-step startup, follow [GettingStart — Manual Startup](docs/GettingStart.md#手动分步启动).

### Option 2 — Windows Portable &amp; One-Click Updates

Extract the portable Windows release and run it directly. Click the bottom-left avatar menu (or **Settings → Software Update**) and choose **Update Software** to verify signed release manifests, preserve local configs/data, update in place, and roll back automatically if startup fails. See [Windows Portable Updates](docs/windows-update.md).

### Option 3 — Standalone Android Client

The Android app (`app.agentpark.mobile`, `0.4.9`) embeds a full Python 3.12 backend via Chaquopy and native Google `libwebrtc`. Build instructions and boundaries are in [Android Standalone Client](docs/android.md).

### Your First 4 Steps

1. Open **Avatar Menu → Model Providers** and add a Provider with its API Key alias or official OAuth login and model list.
2. Click **`+ New Agent`** (or right-click on the Board), choose a Provider and Model, set a working directory, and run a test chat.
3. Equip the Agent with **Tools / Toolsets**, **Skills**, **MCP servers**, or a **Folder Knowledge Base**, and verify a real task.
4. Save verified configurations as an **Expert Preset**, then scale up with **Graph Workflows**, **Collaboration Groups**, or **Runtime Events**.

Detailed walkthrough, data directories, and troubleshooting: **[GettingStart Guide](docs/GettingStart.md)**.

---

## Models, Harnesses &amp; Native ACP

AgentPark separates **Model Providers** from **Agent Runtimes**, letting you mix engines freely on one board:

| Layer | Supported Integrations |
| --- | --- |
| **11 Model Provider Adapters** | `openai`, `claude`, `gemini`, `doubao` (Volcengine Ark), `deepseek`, `kimi`, `grok`, `zhipu`, `agnes`, `hyper3d`, `alpha_matting` |
| **Credential &amp; OAuth Modes** | API Key aliases (`.auth/`), named accounts, official OAuth (`openai`, `anthropic`, `kimi`, `xai`, `deepseek`, `doubao`), **ChatGPT Subscription OAuth** (`chatgpt_plan`, including Android), **Codex OAuth &amp; local credential sync**, **Vertex ADC**, and **10 Local Native CLI Accounts** |
| **10 Provider-Bound Harnesses** | **Codex**, **Claude Code**, **OpenClaw**, **DeepSeek Harness**, **MiniMax Code**, **OpenCode CLI**, **Antigravity CLI**, **Gemini CLI**, **Pi**, **Hermes Agent** — routed through AgentPark's short-lived local gateway leases so upstream keys never leak into CLI configs |
| **11 Native ACP Targets (`acp_agent_node`)** | **Antigravity**, **OpenCode**, **Qwen Code**, **Kimi Code CLI**, **Kit**, **Codex ACP**, **Claude Agent ACP**, **DeepSeek Harness**, **MiniMax Code**, **Gemini CLI**, **WorkBuddy Code CLI** — using native accounts with **multi-session (`new` / `resume` / `load` / `fork`)**, live config/mode controls, slash commands, interactive or YOLO approvals, and **mid-turn steering** |

[Use the built-in AgentPark Agent over ACP](docs/agentpark-acp.en.md) ([简体中文](docs/agentpark-acp.md)) from the board or an editor. Open the model menu to refresh available models.

Deep dive: [Model Providers &amp; Harness Settings](docs/settings/models.md) · [Harness &amp; ACP Technical Guide](docs/harness.md) · [Provider Feature Matrix](docs/provider-feature-matrix.md).

---

## Cross-Device Mesh &amp; Standalone Android

<p align="center">
  <img src="docs/assets/cross-device-mesh.png" alt="AgentPark Cross-Device Encrypted WebRTC Mesh" width="100%" />
</p>

<p align="center">
  <img src="docs/assets/ui-mobile-workspace.png" alt="AgentPark Mobile Workbench — Sessions, Chat, and Device Control" width="100%" />
</p>

- **Standalone Android Node (`0.4.9`)**: Runs local Agents, SQLite Knowledge Bases, Cron schedules, Built-in Skills, and ChatGPT OAuth directly on your phone with foreground service keep-alive; sign in to your personal account to auto-register your phone and switch in one tap to any remote PC Board. ([Android Guide](docs/android.md))
- **Personal Accounts &amp; Auto-Discovery**: Supports password, SMS, email, and QR sign-in. Devices verify via Ed25519 signatures automatically (no manual admin approval queue) and scope visibility strictly to your signed-in account, with per-device full/read-only controls. ([Personal Accounts](docs/personal-accounts.md))
- **Windows Floating Node Windows &amp; Tray**: Pop any Agent out into an independent Electron window that keeps running even after the browser tab closes, with layout memory, unread badges, and optional completion popups/sounds. ([Node Windows](docs/node-windows.md))
- **Device Chat (`v3`)**: End-to-end encrypted P2P 1-on-1 &amp; group messaging across devices with offline outbox delivery, read receipts, chunked file attachments, translation, and sender-owned message recall. ([Device Chat](docs/device-chat.md))
- **Remote Execution (`LinkToRemote`) &amp; Incremental Sync**: Attach a local Agent to a remote Linux/Windows worker's filesystem, shell, and Git View, or preview and incrementally sync conversations and whole Graphs across devices. ([Connectivity &amp; Sync](docs/settings/connectivity.md) · [Linux Worker](deploy/remote-worker/README-linux.md))

---

## Reliability, Gateway &amp; Extensibility

- **503 Overload Auto-Retry &amp; Backup Egress**: When an upstream model returns HTTP `503` or `server_is_overloaded`, AgentPark preserves the current turn's progress and already-completed tool outputs, retries every **5 seconds** automatically with a live desktop/mobile countdown, and can route eligible requests through paired P2P peer egress. ([P2P Backup Egress](docs/peer-network.md#模型请求备用出口))
- **Public Model Gateway &amp; Billing**: Expose selected local Providers via `/v1/models`, `/v1/responses`, `/v1/chat/completions`, `/v1/messages`, and JSON `/v1/images/*` with independent Endpoint Keys, built-in request tester, and cross-device usage billing. ([Permissions &amp; Gateway](docs/settings/access-gateway.md))
- **End-to-End Auditing &amp; Pressure Monitoring**: Inspect live concurrency, queues, RPM/TPM limits, full turn timelines, tool success rates, and token usage. ([Diagnostics Manual](docs/settings/diagnostics.md))
- **Clean Extension Boundaries**: Extend with custom Nodes (`nodes/`), Python Tools (`functions/`), declarative Skills (`.agents/skills/`), MCP servers, Plugins (`plugins/`), Providers, or Harnesses. ([Development &amp; Extension Guide](docs/development.md) · [Skill &amp; Plugin Authoring](docs/skill-plugin-authoring.md))

---

## Documentation Map

| Topic | Guide |
| --- | --- |
| Install, start &amp; first task | [GettingStart](docs/GettingStart.md) |
| Core objects, directories &amp; lifecycle | [Platform Concepts](docs/platform-concepts.md) |
| Visual workflows, triggers, Cron &amp; events | [Workflows &amp; Events](docs/workflows.md) |
| Multi-agent squads, tasks &amp; handoffs | [Collaboration Groups](docs/agent-groups-guide.md) |
| 10 Harnesses &amp; 11 Native ACP targets | [Harnesses &amp; ACP](docs/harness.md) |
| Standalone Android app &amp; APK builds | [Android Client](docs/android.md) |
| Desktop node windows &amp; Windows updates | [Node Windows](docs/node-windows.md) · [Windows Updates](docs/windows-update.md) |
| Device interconnection, Device Chat &amp; accounts | [Connectivity &amp; Sync](docs/settings/connectivity.md) · [Device Chat](docs/device-chat.md) · [Personal Accounts](docs/personal-accounts.md) |
| Complete Settings reference | [Settings Manual](docs/settings/README.md) |
| Architecture, extending &amp; troubleshooting | [Architecture](docs/architecture/agentpark-architecture-overview.md) · [Development](docs/development.md) · [Troubleshooting](docs/troubleshooting.md) |
| Open-source acknowledgments &amp; inspirations | [Acknowledgments](docs/ACKNOWLEDGMENTS.md) |
| Full documentation catalog | [Docs Index](docs/README.md) |

---

## Tech Stack &amp; License

- **Backend:** Python 3.12 · FastAPI · Uvicorn · WebRTC (`aiortc` / Android `libwebrtc`) · SQLite / LanceDB
- **Frontend &amp; Desktop:** Vue 3 · TypeScript · Vite · Electron (Windows Node Windows &amp; Tray)
- **Mobile:** Android (Java · Chaquopy Embedded Python 3.12 · Native WebRTC)
- **Engineering Guidelines:** [AGENTS.md](AGENTS.md)
- **License:** [MIT](LICENSE)

---

<p align="center">
  <strong>Building with AgentPark or finding it useful?</strong><br />
  <a href="https://github.com/GShenLin/AgentPark/stargazers">Give the project a ⭐ on GitHub</a> — it helps developers discover the platform.
</p>
