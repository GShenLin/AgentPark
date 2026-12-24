<p align="center">
  <img src="docs/assets/hero-zh.png" alt="AgentPark — 把 AI 变成你的协作团队" width="100%" />
</p>

<h1 align="center">AgentPark</h1>

<p align="center">
  <strong>可编程的多智能体协作平台 · 可视化画板、多运行时编排与跨端 P2P 互联</strong>
</p>

<p align="center">
  <a href="./README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <a href="https://github.com/GShenLin/AgentPark/stargazers"><img src="https://img.shields.io/github/stars/GShenLin/AgentPark?style=for-the-badge" alt="GitHub Stars" /></a>
  <a href="https://github.com/GShenLin/AgentPark/releases"><img src="https://img.shields.io/github/v/release/GShenLin/AgentPark?style=for-the-badge" alt="Latest Release" /></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=for-the-badge" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS%20%7C%20Android-7C3AED?style=for-the-badge" alt="Supported Platforms" />
</p>

<p align="center">
  <a href="docs/GettingStart.md">快速开始</a> ·
  <a href="docs/platform-concepts.md">平台概念</a> ·
  <a href="docs/workflows.md">工作流与事件</a> ·
  <a href="docs/agent-groups-guide.md">协作组</a> ·
  <a href="docs/harness.md">Harness 与 ACP</a> ·
  <a href="docs/android.md">Android 独立端</a> ·
  <a href="docs/settings/README.md">Settings 手册</a> ·
  <a href="docs/README.md">完整文档</a>
</p>

> **源码部署与账号说明：** 模型 API Key 与 OAuth 账号均由你在本机设置中配置。文档中出现的 `203.0.113.10` 为 RFC 5737 示例地址；自建跨设备协调服务时，请先配置自己的服务地址、TLS 证书与客户端信任，再构建移动端。详见 [P2P 互联与部署说明](docs/peer-network.md)。

---

## AgentPark 是什么？

**AgentPark** 让你在自己的设备上，通过可视化画板、声明式配置与扩展代码，把不同模型和 Agent 运行时组织成一支真正能协作完成任务的团队。

你可以从和单个智能体对话开始——为它选定模型、工作目录、工具、Skill、MCP 服务和本地知识库，把验证好用的角色保存为**专家预设**；再通过**可视化连线**、**多智能体协作组**、**定时任务**与**运行事件**把工作方法沉淀为可重复、可观测、可随时修改的系统；并且可以在电脑浏览器、Windows 独立悬浮小窗和 **Android 独立客户端**之间无缝接力。

<p align="center">
  <img src="docs/assets/ui-board-overview.png" alt="AgentPark 可视化画板、协作组与工作流连线" width="100%" />
</p>

### 核心亮点

| 能力维度 | 你可以做什么 |
| --- | --- |
| **双视图现代工作台** | 在专注的**多会话对话视图**与**可视化画板视图**间一键切换；通过左侧目录统一管理项目、智能体、技能、专家预设与定时任务。 |
| **自有 Agent + 10 个 Harness + 11 个原生 ACP** | 在同一张画板上混编自有 Agent 与 **Codex、Claude Code、OpenClaw、DeepSeek Harness、MiniMax Code、OpenCode、Antigravity、Gemini CLI、Pi、Hermes Agent**，或直接通过 **ACP 节点**驱动 11 种原生账号执行器（支持多会话与中途打断引导）。 |
| **多智能体协作组** | 框选智能体按 **`G`** 建组，共享目标、角色分工、任务依赖与验收证据；支持多会话的 Agent / Codex / ACP 成员会为就绪任务自动开启并行会话。 |
| **内置 Git 视图与工程工具** | 直接查看暂存/未暂存/未跟踪文件、并排 Diff 行内编辑保存、提交与拉取推送（同时支持本机和 `LinkToRemote` 远端工作区）；内置异步命令会话与 Windows Computer Use。 |
| **可溯源知识库与长期记忆** | 本地文件夹知识库支持 PDF、Markdown、TXT、Word、Excel 混合检索并标明精确出处；自有智能体支持后台对话压缩与可追溯的智能体长期记忆。 |
| **Android 独立节点与加密 P2P 互联** | Android `0.4.9` 内嵌 **Python 3.12（Chaquopy）与原生 libwebrtc**，手机本身就是完整节点，可直接在手机运行本地智能体与 ChatGPT OAuth，也可一键切换操控远程电脑画板。 |
| **过载自动恢复与模型网关** | 遇到模型 HTTP `503` / `server_is_overloaded` 时保留本轮进度与已完成工具结果，每 5 秒自动重试并在桌面/手机显示倒计时（支持 P2P 503 备用出口）；内置公共模型网关、用量账单与全链路审计。 |

---

## 界面一览

### 多会话对话与统一工作台

每个智能体均拥有可拖动调整宽度的会话列表、清晰 Markdown 排版、可折叠的工具与推理过程、附件上传、划词侧边对话以及一键「沉淀到知识库」。

<p align="center">
  <img src="docs/assets/ui-agent-conversation.png" alt="AgentPark 多会话对话界面" width="100%" />
</p>

### 多智能体协作组（任务依赖 + 组内动态）

左栏按依赖调度任务并记录验收证据，右栏以最新在上呈现组内动态与交接记录，底部支持定向派发给组长、指定成员或广播全组。

<p align="center">
  <img src="docs/assets/ui-group-collaboration.png" alt="AgentPark 协作组任务与组内动态面板" width="100%" />
</p>

### 内置 Git 工作区（支持本机与远端 `LinkToRemote`）

无需离开工作台即可审查变更、点击右侧 Diff 任意行就地编辑并 `Ctrl+S` 保存，完成暂存、撤销、提交、Fetch / Pull / Push。

<p align="center">
  <img src="docs/assets/ui-git-view.png" alt="AgentPark 内置 Git 工作区与行内 Diff 编辑" width="100%" />
</p>

---

## 平台架构

<p align="center">
  <img src="docs/assets/architecture-overview.png" alt="AgentPark 四层平台架构图" width="100%" />
</p>

| 核心对象 | 职责与边界 |
| --- | --- |
| **Provider / Model** | 服务连接、协议、凭据（API Key / OAuth / ChatGPT 套餐 / Vertex ADC）与具体模型 ID。 |
| **Runtime / Harness / ACP** | 负责推理循环、工具调用、原生会话与权限规则的执行运行时。 |
| **智能体（Agent）** | 拥有独立身份、配置、工作目录、多会话与持久化历史的执行实例；也包括无模型的确定性处理智能体。 |
| **专家预设（Preset / Profile）** | 可复用的角色行为模板（指令、工具、技能与事件规则），本机模型选择单独存放以便安全分享。 |
| **Graph / Board** | 承载智能体、输出路由、画板布局与协作组的项目工作空间。 |
| **Group（协作组）** | 共享计划、成员职责、依赖任务与动态记录；组本身不占用模型，成员保留各自运行时与历史。 |
| **运行事件与定时任务** | 处理 `OnInput`、`ToolFailure`、`WorkPersisted`、`WorkFailed` 等运行事件，以及基于时间/间隔的 Cron 定时唤醒。 |

完整对象关系与生命周期详见 [平台概念](docs/platform-concepts.md) 与 [架构概览](docs/architecture/agentpark-architecture-overview.md)。

---

## 快速开始

### 方式一：源码启动

**环境要求：** Git、带 `pip` 的 Python（推荐 **Python 3.12**）、Node.js/npm（WebUI 与 Windows 小窗需 **Node.js 22.12+**）。模型账号需自行配置。

**Windows（PowerShell，在项目根目录运行）：**

```powershell
.\build_and_run.bat
```

Windows 构建需要 Visual Studio C++ 生成工具、Windows SDK，以及与 Python 架构匹配的 MSVC 版 Rust 和 Cargo（1.92 或更高）。工具链缺失或不兼容时，输入 `Y` 并回车即可安装或更新稳定版。首次安装 rustup 会使用 WinGet。直接回车或输入其他内容会取消启动，后台启动不会自动安装。

**Linux / macOS（POSIX shell，在项目根目录运行）：**

```sh
sh ./build_and_run.sh server
```

浏览器打开 **`http://127.0.0.1:8766`**（默认监听 `0.0.0.0:8766`，如配置修改或端口占用以启动日志为准）。

> **提示：** Windows 一键脚本会自动准备 Electron 小窗运行时、构建 WebUI、安装依赖、后台启动并检查健康状态，最后启动 Companion CLI。若需虚拟环境或手动分步启动，请参考 [GettingStart 手动启动步骤](docs/GettingStart.md#手动分步启动)。

### 方式二：Windows 便携版与一键更新

Windows 便携版解压即用。点击工作台左下角头像（或 **系统设置 → 软件更新**）选择「更新软件」，应用会自动校验 Ed25519 签名清单、保留本机配置与聊天数据、冲突文件另存比对，并在启动异常时自动回滚。详见 [Windows 便携版更新](docs/windows-update.md)。

### 方式三：Android 独立客户端

Android 客户端（`app.agentpark.mobile`，`0.4.9`）通过 Chaquopy 内嵌 Python 3.12 后端与原生 `libwebrtc`，既是手机本机独立节点，也可随时切换操控远程电脑。详见 [Android 独立客户端与构建说明](docs/android.md)。

### 第一次运行只需 4 步

1. 点击左下角头像打开 **模型提供商**，添加连接、密钥别名或官方 OAuth 授权，并登记模型列表。
2. 点击左侧 **`+ 新建智能体`**（或在画板空白处右键），选定 Provider、Model 与工作目录，完成一次测试对话。
3. 按需挂载 **Toolset / 工具**、**Skill**、**MCP 服务器**或**本地知识库**，执行一个可核对产物的任务。
4. 通过 **保存为专家预设**沉淀配置，再进一步扩展为**画板连线工作流**、**协作组**或**运行事件**。

完整安装、数据目录与排错清单请阅读 **[GettingStart 入门指南](docs/GettingStart.md)**。

---

## 模型提供商、Harness 与原生 ACP

AgentPark 将**模型连接**与**执行运行时**清晰解耦，支持在一张画板上自由组合：

| 层次 | 当前支持范围 |
| --- | --- |
| **11 种模型提供商适配器** | `openai`、`claude`、`gemini`、`doubao`（火山方舟）、`deepseek`、`kimi`、`grok`、`zhipu`、`agnes`、`hyper3d`、`alpha_matting` |
| **授权与账号体系** | 本机密钥别名（`.auth/`）、命名多账号、官方 OAuth（`openai`、`anthropic`、`kimi`、`xai`、`deepseek`、`doubao`）、**ChatGPT 套餐 OAuth**（`chatgpt_plan`，含 Android 端）、**Codex OAuth 与本机凭据同步**、**Vertex ADC**，以及 **10 种本机原生 CLI 账号目录** |
| **10 个 Provider 绑定 Harness** | **Codex**、**Claude Code**、**OpenClaw**、**DeepSeek Harness**、**MiniMax Code**、**OpenCode CLI**、**Antigravity CLI**、**Gemini CLI**、**Pi**、**Hermes Agent** —— 经由 AgentPark 本地短期租约网关路由请求，上游密钥不会写入外部 CLI 配置 |
| **11 个原生 ACP 目标（`acp_agent_node`）** | **Antigravity**、**OpenCode**、**Qwen Code**、**Kimi Code CLI**、**Kit**、**Codex ACP**、**Claude Agent ACP**、**DeepSeek Harness**、**MiniMax Code**、**Gemini CLI**、**WorkBuddy Code CLI** —— 使用各自原生账号与模型目录，完整支持**多会话（新建/恢复/加载/分叉）**、实时配置与模式切换、斜杠命令、交互审批/YOLO 以及**中途打断与引导（Steering）** |

在画板或编辑器中[通过 ACP 使用内置的 AgentPark Agent](docs/agentpark-acp.md)。展开模型菜单即可刷新可用模型。

深入了解：[模型提供商与 Harness 设置](docs/settings/models.md) · [Harness 与 ACP 合同](docs/harness.md) · [提供商功能矩阵](docs/provider-feature-matrix.md)。

---

## 跨端互联与 Android 独立节点

<p align="center">
  <img src="docs/assets/cross-device-mesh.png" alt="AgentPark 跨设备端到端加密 WebRTC 互联架构" width="100%" />
</p>

<p align="center">
  <img src="docs/assets/ui-mobile-workspace.png" alt="AgentPark 移动端工作台 — 会话管理、对话与设备切换" width="100%" />
</p>

- **Android 独立节点（`0.4.9`）**：手机内置完整 Python 3.12 后端与前台保活服务，支持本机运行智能体、内置技能、知识库、定时任务与 ChatGPT OAuth；登录个人账号后自动把手机加入设备列表，并可随时一键切换到远程电脑工作台。([Android 指南](docs/android.md))
- **个人账号与自动发现**：支持账号密码、短信、邮箱与扫码登录；设备经 Ed25519 签名验证后自动接入（无需管理员手工审批），设备列表按个人账号隔离，并支持电脑主人随时切换某个账号的只读/可操作权限。([个人账号说明](docs/personal-accounts.md))
- **Windows 独立悬浮小窗与系统托盘**：右键智能体弹出独立 Electron 小窗，关闭主网页后继续工作，自动记忆窗口位置尺寸，并可在默认设置与单智能体层面精细控制任务落盘弹窗与提示音。([独立智能体小窗](docs/node-windows.md))
- **设备消息（Device Chat `v3`）**：基于端到端加密 WebRTC 的跨设备私聊与群聊（2–16 台），支持离线队列补发、已送达/已读回执、分块大附件、机器翻译与无时间限制消息撤回。([设备消息手册](docs/device-chat.md))
- **远程执行（`LinkToRemote`）与增量同步**：让本机智能体直接操作远端 Linux/Windows 工作区文件、命令与 Git 视图；支持单智能体或整图预览冲突后的增量记忆同步。([设备互联与同步](docs/settings/connectivity.md) · [Linux Worker 部署](deploy/remote-worker/README-linux.md))

---

## 可靠性、公共网关与扩展开发

- **模型过载自动重试与 503 备用出口**：收到 HTTP `503` 或 `server_is_overloaded` 时保留本轮上下文与已执行的工具结果，每隔 **5 秒**自动重试并在桌面端与手机端实时显示倒计时；同时支持通过已互联设备切换公网 HTTPS 备用出口。([503 备用出口说明](docs/peer-network.md#模型请求备用出口))
- **公共模型网关与账单明细**：通过 `/v1/models`、`/v1/responses`、`/v1/chat/completions`、`/v1/messages` 与 JSON `/v1/images/*` 向外部客户端开放选定本地模型，独立管理 Endpoint Key、内置测试，并提供按日/按模型/跨设备汇总的账单明细。([权限与公共网关](docs/settings/access-gateway.md))
- **全链路审计与压力监控**：查看实时并发、排队、RPM/TPM 限流、每轮工具调用成功率、耗时与 Token 统计。([测试、压力与审计手册](docs/settings/diagnostics.md))
- **清晰的工程扩展边界**：可按需扩展自定义智能体（`nodes/`）、Python 工具（`functions/`）、声明式技能（`.agents/skills/`）、MCP 服务、插件（`plugins/`）、模型提供商与 Harness 适配器。([开发与扩展指南](docs/development.md) · [Skill 与插件编写](docs/skill-plugin-authoring.md))

---

## 文档导航

| 想了解的内容 | 文档入口 |
| --- | --- |
| 安装、启动与第一次对话 | [GettingStart 入门指南](docs/GettingStart.md) |
| 核心对象、目录边界与生效时机 | [平台概念](docs/platform-concepts.md) |
| 画板连线、触发器、定时任务与运行事件 | [工作流与事件](docs/workflows.md) |
| 多智能体协作组、任务依赖与交接 | [协作组指南](docs/agent-groups-guide.md) |
| 10 个 Harness 与 11 个原生 ACP 目标 | [Harness 与 ACP 技术指南](docs/harness.md) |
| Android 独立节点架构与 APK 构建 | [Android 客户端](docs/android.md) |
| Windows 悬浮小窗与便携版一键更新 | [独立小窗](docs/node-windows.md) · [Windows 更新](docs/windows-update.md) |
| 设备互联、设备聊天、个人账号与同步 | [设备互联与同步](docs/settings/connectivity.md) · [设备消息](docs/device-chat.md) · [个人账号](docs/personal-accounts.md) |
| 全量 Settings 设置项对照 | [Settings 使用手册](docs/settings/README.md) |
| 模块架构、扩展开发与问题排查 | [架构概览](docs/architecture/agentpark-architecture-overview.md) · [开发指南](docs/development.md) · [排错手册](docs/troubleshooting.md) |
| 开源鸣谢与架构借鉴清单 | [开源鸣谢与借鉴](docs/ACKNOWLEDGMENTS.zh.md) |
| 全部专题与历史报告目录 | [完整文档索引](docs/README.md) |

---

## 技术栈与许可证

- **后端：** Python 3.12 · FastAPI · Uvicorn · WebRTC（`aiortc` / Android `libwebrtc`）· SQLite / LanceDB
- **前端与桌面端：** Vue 3 · TypeScript · Vite · Electron（Windows 悬浮小窗与托盘）
- **移动端：** Android（Java · Chaquopy 内嵌 Python 3.12 · 原生 WebRTC）
- **开发约束：** [AGENTS.md](AGENTS.md)
- **开源协议：** [MIT](LICENSE)

---

<p align="center">
  <strong>AgentPark 对你有帮助，或正在用它构建项目？</strong><br />
  <a href="https://github.com/GShenLin/AgentPark/stargazers">在 GitHub 上给项目点一个 ⭐</a>，让更多开发者发现它。
</p>
