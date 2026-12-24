# Harness 与原生 ACP 运行时指南

[模型与 Harness 设置](settings/models.md#harness) · [平台概念](platform-concepts.md) · [架构概览](architecture/agentpark-architecture-overview.md) · [文档索引](README.md)

AgentPark 将**智能体画板边界**、**外部 Agent 运行时（Harness / ACP）**与**模型凭据路由**严格解耦，让你可以在同一张画板上同时编排自有智能体、10 个 Provider 绑定 Harness，以及 11 个原生账号 ACP 目标。

```mermaid
flowchart LR
  subgraph PB["Provider 绑定 Harness（10 个专用智能体）"]
    N1["Codex / Claude / OpenClaw / DeepSeek / MiniMax\nOpenCode / Antigravity / Gemini CLI / Pi / Hermes"]
    GW["AgentPark 本地短期租约网关\n（上游 Key 不落盘到 CLI 配置）"]
    PR["AgentPark 模型提供商与模型"]
    N1 --> GW --> PR
  end
  subgraph ACP["原生账号 ACP（acp_agent_node · 11 个目标）"]
    N2["ACP Agent 智能体\n（多会话 · 实时配置 · 斜杠命令 · 中途引导）"]
    CLI["本机外部 CLI（原生登录账号与模型目录）\nAntigravity / OpenCode / Qwen / Kimi / Kit / Codex / Claude\nDeepSeek / MiniMax / Gemini CLI / WorkBuddy"]
    N2 <-->|ACP v1 JSON-RPC over stdio| CLI
  end
```

---

## 1. 10 个 Provider 绑定 Harness

在 **系统设置 → Harness与工具包管理** 中检查、安装、升级或卸载以下注册在 `src/harness/registry.py` 中的 10 个运行时。它们统一路由到智能体所选的 **AgentPark Provider / Model**，同时保留各自的原生工具、会话与权限语义：

| Harness | 智能体类型 | 传输协议 | 安装源 | 会话存储方式 |
| --- | --- | --- | --- | --- |
| **Codex** | `codex_node` | `app-server` | npm (`@openai/codex`) | 原生 Codex Thread 指针（支持多会话） |
| **Claude Code** | `claude_node` | Claude Agent SDK | npm (`@anthropic-ai/claude-code`) | 原生 Claude Session 指针 |
| **OpenClaw** | `openclaw_node` | 智能体自有 Gateway WebSocket | npm (`openclaw`) | 隔离的 OpenClaw 状态目录 |
| **DeepSeek Harness** | `deepseek_harness_node` | ACP JSON-RPC over stdio | npm (`@deepseek-ai/dsh`) | ACP 会话 ID + 隔离 DSH 目录 |
| **MiniMax Code** | `minimax_code_node` | ACP JSON-RPC over stdio | npm (`@minimax-ai/code`) | ACP 会话 ID + 隔离 MiniMax 数据目录 |
| **OpenCode CLI** | `opencode_node` | 常驻 ACP | npm (`@opencode/cli`) | 智能体自有 SQLite + 会话指针 |
| **Antigravity CLI** | `antigravity_node` | 常驻 `stream-json` | 原生安装器 (`agy`) | 原生对话与恢复指针 |
| **Gemini CLI** | `gemini_cli_node` | ACP JSON-RPC over stdio (`gemini --acp`) | npm (`@google/gemini-cli`) | ACP 会话 ID + 隔离状态目录 |
| **Pi** | `pi_node` | 常驻 `--mode rpc` | npm (`@earendil-works/pi-coding-agent`) | 显式 Pi JSONL 会话文件 |
| **Hermes Agent** | `hermes_agent_node` | 独立子进程 Python `AIAgent` SDK | 官方 GitHub Release 隔离 Python 环境 | 对话快照 + 隔离 Hermes 主目录 |

### 使用方式与凭据隔离

1. 打开 **系统设置 → Harness与工具包管理**，检查或安装目标运行时（也支持自动识别并原地升级外部 npm 安装）。
2. 在画板创建对应类型智能体，选择具备对话能力的 AgentPark Provider 与该 Provider 白名单内的明确 Model。
3. 设置工作目录与权限模式后即可对话。

- **短期租约网关隔离**：上游 API Key 与 OAuth Token 始终留在 AgentPark 后端网关内，写入子进程环境的仅为短期本地租约，不会泄露真实密钥。同一 Provider 下的不同智能体可并发绑定不同模型。
- **路由别名说明**：OpenCode 的 `agentpark/selected` 或 Antigravity 内部模型标识仅是能力/路由配置，实际请求的模型以 AgentPark 租约锁定为准。详见 [OpenCode 适配](opencode-harness.md) 与 [Antigravity 适配](antigravity-harness.md)。

---

## 2. 通用 ACP Agent 智能体

在画板的 **ACP Agent** 节点选择内置的 [AgentPark Agent](agentpark-acp.md)，即可使用本机提供商和模型。展开模型菜单时会刷新可用模型。外部编辑器可通过 `python -m src.cli acp` 或 `AgentPark.exe acp` 启动同一个智能体。

### 使用外部 CLI 的原生账号

如果希望直接使用外部编程 CLI **自带的原生账号、订阅套餐与模型目录**，可在画板创建 **ACP Agent（`acp_agent_node`）**，选择以下 11 个由 `src/harness/acp_targets.py` 动态注册的 ACP v1 目标：

| ACP 目标 | 启动命令与参数 | 说明 |
| --- | --- | --- |
| **Antigravity** | `agy acp --include-default-customizations=false` | YOLO 模式附带 `--dangerously-skip-permissions` |
| **OpenCode** | `opencode acp` | 支持原生配置项与模式切换 |
| **Qwen Code** | `qwen --acp` | 独立 ACP 安装项 |
| **Kimi Code CLI** | `kimi acp` | 独立 ACP 安装项 |
| **[Kit](https://github.com/speakeasy-api/kit#install)** | `kit acp` | 请自行安装并配置 Kit，确保后端用户可通过 `PATH` 运行 `kit --version`。AgentPark 不负责安装或升级 Kit。 |
| **Codex ACP** | `codex-acp` | 复用工作区托管或系统 `codex` CLI（Windows 自动解析原生 `.exe`） |
| **Claude Agent ACP** | `claude-agent-acp` | Claude Agent 官方 ACP 适配器 |
| **DeepSeek Harness** | `dsh --profile acp` | 原生 DeepSeek 账号 |
| **MiniMax Code** | `mcode acp` | 原生 MiniMax 账号 |
| **Gemini CLI** | `gemini --acp` | 原生 Google Gemini CLI 账号 |
| **WorkBuddy Code CLI** | `codebuddy --acp` | 原生 WorkBuddy / CodeBuddy 账号 |

> 安装 ACP 目标不会自动登录对应服务；若会话初始化提示需要认证，请在执行后端的同一操作系统用户下先完成对应 CLI 登录，再点击刷新配置。ACP Agent **不会**悄悄回退到 AgentPark Provider。

### ACP 核心能力

- **跨轮终端跟踪**。当目标返回 `end_turn` 和有效答复时，AgentPark 保留仍处于 `in_progress` 且已关联有效 `terminalId` 的工具，以及明确声明为后台运行的工具。后续更新按 `toolCallId` 匹配，收到 `completed` 或 `failed` 后记录结果并移出待处理列表。终端 ID 可以与调用 ID 不同。此规则适用于所有 ACP 目标，不依赖工具名。没有终端绑定或后台标记的普通执行中工具仍会触发未完成错误。
- **完整多会话支持**：`acp_agent_node` 与 `agent_node`、`codex_node` 共同构成多会话智能体家族，完整支持 ACP `session/new`、`session/resume`、`session/load`（历史回放）、`session/list`（最多 50 条）与复制会话时的 `session/fork`，并由进程管理器按会话目录常驻最多 6 个活跃子进程（空闲自动 LRU 回收）。
- **实时配置项与斜杠命令**：从实时 ACP 会话动态发现 `configOptions`（下拉、开关、文本）与 `modes`、`availableCommands` 斜杠命令，支持在会话内即时切换模式或模型（需拥有者权限且当前无进行中轮次）。
- **宿主反向能力**：通过 `src/harness/acp_host.py` 向 ACP 子进程提供受工作目录约束的 `fs/read_text_file`、`fs/write_text_file` 及 `terminal/*` 能力；勾选 `connect_agentpark_mcp` 后还可桥接 AgentPark 自身 MCP 服务。
- **审批模式与中途交互问卷**：默认采用 `interactive` 交互审批（收到 ACP 权限请求时在界面弹窗确认，并非操作系统沙箱）；仅在完全信任的工作目录开启 `yolo` 自动一次性放行。同时支持中途挂起工具发起 `NodeQuestion` 向用户提问。
- **内置 Git 视图**：ACP 智能体同样支持在右键菜单打开内置 **Git 工作区**审查 diff、编辑与提交。

> 此外，模型提供商 → 原生 CLI 账号目录还内置管理了 `ark_cli`（火山方舟 CLI）、`doubao_cli`（豆包 CLI）与 `workbuddy_cli`（`PROVIDER_CLI_INSTALLATIONS`）的安装与凭据状态检查。

---

## 3. 运行中追加输入与中途引导（Busy-Input Steering）

所有支持运行中输入的 Harness 与 ACP 智能体均接入统一的直接用户输入队列（桌面浏览器、Windows 小窗与移动端共用），严格保持会话串行锁，不并发破坏原生上下文：

| 运行时 | 运行中追加输入 / 中途引导协议 |
| --- | --- |
| **ACP Agent（`acp_agent_node`）** | 优先检测初始化 `_meta.steering.supported` 并发送 `_session/steering` 实时引导；若返回 `promptRequired` 或目标不支持，自动回退为 `session/cancel`、提交阶段进展并合并后续输入重新发起 `session/prompt`。 |
| **Codex** | `turn/steer`（携带 `expectedTurnId`），若遇到回合完成竞态则先读取原生线程确认后再开新轮。 |
| **Claude Code** | SDK `interrupt()` 消费显式中断结果后在同一会话继续 `query()`。 |
| **Pi** | RPC `prompt`（`streamingBehavior: "steer"`），跟踪每条输入状态直至 `agent_settled`。 |
| **DeepSeek / MiniMax / OpenCode / Gemini CLI** | ACP v1 `session/cancel` 排空原 `session/prompt` 后在同一会话提交新输入。 |
| **OpenClaw** | Gateway `chat.send`（`queueMode: "steer"`）多路复用原 RPC 与后续事件流。 |
| **Hermes Agent** | 原生 SDK `redirect()` 配合 `input_barrier` / `input_settled` 完成围栏。 |
| **Antigravity CLI（`antigravity_node`）** | `stream-json` 协议按单轮完整执行，运行中新输入在队列中排队等待下一轮。 |

---

## 4. 请求重试归属、进程生命周期与安装管理

- **重试归属**：Provider 绑定 Harness 各自负责模型请求重试、退避与是否结束轮次；AgentPark 对话网关对每次上游请求执行单次转发，保留上游 HTTP 状态码、响应体与 `Retry-After` 等重试头，不重放已开始流式输出的响应。
- **常驻进程与升级协调**：`src/harness/process_manager.py` 按智能体/会话目录管理常驻子进程。在设置页执行 Harness 安装或升级时，系统通过 OS 文件锁与运行中轮次互斥，自动关闭受影响类型的常驻进程并在验证安装通过后恢复，且保留全部原生会话历史。
- **工作区隔离**：OpenClaw、Pi、DeepSeek、MiniMax、Hermes 等未填写显式工作目录时，默认使用 `<智能体目录>/.harness/<id>/workspace/`，绝不默认落到 AgentPark 源码根目录。
- **无终端权限边界**：Codex（`danger-full-access`）与 Claude Code（`bypassPermissions`）默认采用无人值守全权模式，对非 Developer 访问则自动降级为只读/`plan`；Pi、OpenClaw、DeepSeek、MiniMax、OpenCode、Antigravity、Gemini CLI 与 Hermes 目前需要 Developer 权限。
- **核心模块边界**：`src/harness/registry.py`（目录注册）、`src/harness/acp_targets.py`（ACP 目标）、`src/harness/acp_turn.py`（ACP 轮次与引导）、`src/harness/acp_sessions.py`（ACP 多会话）、`src/harness/process_manager.py`（常驻进程池）、`src/harness/responses_gateway.py`（本地短期租约网关）、`src/harness/install_manager.py`（安装与升级作业）。

## 上游参考

- [OpenClaw CLI](https://docs.openclaw.ai/cli/agent) · [Pi Coding Agent](https://github.com/earendil-works/pi/tree/main/packages/coding-agent) · [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) · [MiniMax Code](https://github.com/MiniMax-AI/minimax-code) · [Hermes Agent](https://github.com/NousResearch/hermes-agent) · [Gemini CLI](https://github.com/google-gemini/gemini-cli)
