# GettingStart：从安装启动到第一次任务

[中文介绍](../README.zh.md) · [English README](../README.md) · [文档索引](README.md) · [Settings 手册](settings/README.md)

AgentPark 是一个可编程的多智能体协作平台。本指南带你从环境准备和启动出发，完成第一个可核对结果的智能体对话，再保存为可复用专家预设，并平滑扩展到工作流、协作组、Git 工作区和跨端使用。模型账号、外部 CLI 与本地模型权重需按需自行准备；完整对象关系见 [平台概念](platform-concepts.md)。

<p align="center">
  <img src="assets/ui-home-workbench.png" alt="AgentPark 工作台首页" width="100%" />
</p>

## 1. 先理解三个核心层级

| 名称 | 管理什么 | 举例 |
| --- | --- | --- |
| **模型提供商（Provider）** | 接口协议、服务地址、密钥或 OAuth 授权、模型列表与限流参数 | 一个 OpenAI、Claude 或 DeepSeek 连接 |
| **专家预设（Preset / Profile）** | 智能体类型、职责指令、工具、技能与事件规则（本机模型选择独立保存） | 一个「代码审查专家」预设 |
| **智能体（Agent）** | 项目（Graph）中的实际执行实例、工作目录、多会话、运行状态与历史 | 当前项目中的 `Architect` 智能体 |

先在 **模型提供商** 配好可用连接与授权，再在智能体中选择 Provider 与明确 Model。专家预设用于跨项目复用与分享角色行为；Companion、上下文压缩和长期记忆会按 ID 引用对应预设。10 个 Provider 绑定 Harness 同样使用智能体选定的 AgentPark Provider/Model，而通用 **ACP Agent** 节点则使用各外部 CLI 自身的原生账号与模型目录（详见 [Harness 与 ACP 指南](harness.md)）。

## 2. 选择获取与运行方式

| 平台与方式 | 适用场景 | 入口文档 |
| --- | --- | --- |
| **Windows 便携版** | 解压即用，支持在头像菜单或「系统设置 → 软件更新」一键校验签名并原地升级 | [Windows 便携版更新](windows-update.md) |
| **Android 独立客户端** | 内嵌 Python 3.12（Chaquopy）+ 原生 libwebrtc，手机本机可独立运行智能体并一键切换远程电脑 | [Android 独立客户端](android.md) |
| **源码运行（Windows / Linux / macOS）** | 开发调试、完整自定义扩展或服务器部署 | 见下文步骤 3 |

### 源码运行环境要求

| 项目 | 建议与说明 |
| --- | --- |
| **Python + pip** | 推荐使用 **Python 3.12**；完整依赖清单见根目录 `pyproject.toml` |
| **Node.js + npm** | WebUI 与 Windows 独立小窗使用 **Node.js 22.12+**；部分外部 Harness 可能有更高版本要求 |
| **Git** | 用于拉取代码、更新以及使用内置 **Git 视图** |
| **模型授权** | 自备 API Key，或使用内置官方 OAuth / ChatGPT 套餐登录 / 本机原生 CLI 凭据同步 |

> Windows 提供原生桌面操作（Computer Use）与 Electron 独立智能体小窗/系统托盘；Linux 与 macOS 可完整运行后端与浏览器工作台，但不包含 Windows 专属桌面工具。

## 3. 启动服务

### Windows 一键入口

在项目根目录的 PowerShell 中执行（不接受命令行参数）：

```powershell
Set-Location 'D:\Project\AgentPark'
.\build_and_run.bat
```

该脚本会自动完成：

1. 检查并准备工具链（Python 3.12、Node.js LTS、`rg` 等）及 Windows 独立小窗的 Electron 运行时。
2. 安装并构建 WebUI，安装 Python 项目依赖（`pip install -e .`）。
3. 停止同一工作区的旧后端进程，后台启动服务并执行健康检查（异常时触发自动修复重试）。
4. 启动 Companion CLI（需确保 Companion 预设所选模型已授权）。

> 首次配置、使用自定义 `.venv` 或想直观查看原始控制台输出时，建议优先使用下方的**手动分步启动**；请勿同时混用两种入口管理同一实例。

### Linux / macOS 脚本入口

```sh
cd /path/to/AgentPark
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
PYTHON_BIN="$(pwd)/.venv/bin/python" sh ./build_and_run.sh server
```

`server`（或 `web`）以前台方式构建并运行 Web 服务，不启动 Companion CLI；需要终端伴侣时可在交互终端运行 `sh ./build_and_run.sh cli`。

<a id="手动分步启动"></a>
### 手动分步启动

**Windows PowerShell：**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e .
npm --prefix webui install
npm --prefix webui run build
.\.venv\Scripts\python.exe -m src.fast_api
```

**Linux / macOS：**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
npm --prefix webui install
npm --prefix webui run build
.venv/bin/python -m src.fast_api
```

后端默认读取 `config/config.json`，默认监听 `0.0.0.0:8766`。服务就绪后在浏览器访问 **[http://127.0.0.1:8766](http://127.0.0.1:8766)**（如端口被占用，请以启动日志中的实际端口为准）。需要临时指定监听地址时：

```powershell
python -m src.fast_api --host 127.0.0.1 --port 8766
```

<a id="4-配置第一个-provider"></a>
## 4. 配置第一个模型提供商

1. 点击工作台左下角头像，打开 **模型提供商**（也可从 **系统设置** 进入）。
2. 选择已有连接，或输入唯一 Provider ID（如 `my-openai`）后新增。
3. 选择与接口协议匹配的 **Type**（支持 `openai`、`claude`、`gemini`、`doubao`、`deepseek`、`kimi`、`grok`、`zhipu`、`agnes`、`hyper3d`、`alpha_matting`），填写根地址 **Base URL**（无需手动拼接 `/responses` 或 `/chat/completions`）。
4. 配置凭据：
   - **API Key 别名**：点击 `API Key Name → Add` 保存密钥别名（真实密钥存储在 `.auth/`，不写入配置文件），然后选中该别名。
   - **官方 OAuth / 套餐登录**：在支持的类型上（OpenAI / Anthropic / Kimi / xAI / DeepSeek / 火山方舟豆包，及 ChatGPT 套餐或本机 Codex 凭据同步）直接完成登录并绑定账号。
   - **原生 CLI 账号目录**：可直接查看并同步本机已安装的 Antigravity、Codex、Claude、Gemini CLI、Qwen Code、Kimi CLI 等 10 种 CLI 凭据。
5. 在 **Models** 中登记服务支持的模型 ID，对话连接应勾选 `chat` 能力。
6. 点击页顶 **保存**。

> 请勿直接拷贝其他机器的 `.auth/` 目录。若不确定可用模型 ID，可前往 **系统设置 → 提供商测试 → Models** 执行在线发现。详见 [模型与 Harness 手册](settings/models.md)。

## 5. 创建第一个智能体并验证

<p align="center">
  <img src="assets/ui-agent-conversation.png" alt="智能体多会话对话界面" width="100%" />
</p>

1. 点击左侧边栏 **`+ 新建智能体`**，或在项目画板空白处右键创建 **AI 智能体（Agent）**。
2. 填写名称、选择刚才保存的 Provider 和具体 Model，并指定一个后端设备上真实存在的工作目录。
3. 首次测试先保持最小配置，进入对话视图发送一条简单消息（如「请用一句话介绍你能做什么」）。
4. 确认回复正常后，可为它勾选文件读取工具、Skill 或知识库，执行一个可核对结果的小任务；若工作目录是 Git 仓库，右键智能体即可打开内置 **Git 视图**检查 diff 与提交。
5. 可在右上角 **`对话 | 画板`** 之间随时切换视图，并在左侧会话栏创建多个并行会话。

## 6. 保存专家预设与配置后台推理

1. 验证好智能体的指令与能力后，右键智能体选择保存为预设。
2. 从左侧工作台目录进入 **专家预设**，核对说明、工具与事件规则并点击 **Save Profile**。
3. 进入 **系统设置 → 默认设置**，检查：
   - **新建 Agent 默认配置 / 本机专家模型**：为本机设置默认 Provider 与 Model（单独存在 `*.local.json`，方便分享预设而不泄露本机配置）。
   - **伴侣（Companion）**标签页：选择可用的 `agent_node` 预设与工作目录。
   - **任务完成提醒**：按需开关「完成任务提示音」与「落盘后弹出通知」。
4. 分别进入独立的 **系统设置 → 上下文压缩** 与 **智能体长期记忆**，确认其引用的推理预设已绑定有效授权。

详见 [默认设置手册](settings/defaults.md) 与 [专家预设与 Companion](settings/presets-companion.md)。

## 7. 按需逐步升级能力

| 想做的事 | 下一步入口 |
| --- | --- |
| 用连线把多个步骤串成可重复流水线 | [工作流与事件](workflows.md)（先练 `BasicTrigger → Append → Echo`） |
| 让多个不同模型/运行时的智能体组队分工 | [协作组指南](agent-groups-guide.md)（在画板框选成员按 **`G`** 建组） |
| 接入 Codex / Claude / Gemini / OpenClaw 或原生 ACP | [Harness 与 ACP 指南](harness.md)（系统设置 → Harness与工具包管理） |
| 挂载本地 PDF / Office / Markdown 知识库 | [Knowledge 手册](settings/knowledge.md) |
| 组合工具集合、管理技能与 MCP 服务器 | [Toolset](settings/toolsets.md) · [技能管理](settings/skills.md) · [MCP 服务器](settings/defaults.md#mcp-服务器) |
| 调整界面皮肤、字体与语音/队列偏好 | [偏好设置与主题](settings/events-theme.md#preferences) |
| 用手机或另一台电脑继续协作、收发设备消息 | [Android 客户端](android.md) · [个人账号](personal-accounts.md) · [设备互联与同步](settings/connectivity.md) |
| 开放公共模型网关或查看账单与审计 | [权限与公共网关](settings/access-gateway.md) · [测试与审计](settings/diagnostics.md) |

## 8. 数据目录与运行机制

| 目录 | 存放内容 |
| --- | --- |
| `config/` | 模型提供商、默认设置、Group 策略、运行事件、本地服务、公共网关等配置 |
| `agent/` | 可分享的专家预设 JSON |
| `memories/`（或自定义记忆目录） | 项目（Graph）、智能体配置、多会话对话、归档与长期记忆 |
| `.auth/` | 本机密钥别名、OAuth 凭据、设备 Ed25519 身份、访问策略与设备聊天数据库 |
| `.cache/` | 本机路径设置、技能根路径、启动画布与派生缓存 |
| `.runtime/`、`logs/` | 启动日志、桌面宿主日志、网关访问日志与受管理重启检查点 |

- 在对话中遇到模型 HTTP `503` 或 `server_is_overloaded` 过载时，AgentPark 会保留当前轮次进度与已完成工具结果，每隔 **5 秒**自动重试并在桌面/手机界面显示倒计时，随时可手动停止。
- 修改记忆目录、监听地址或代理后需重启服务生效；更改记忆目录不会自动搬迁旧数据。

## 9. 常见阻塞速查

| 现象 | 排查顺序 |
| --- | --- |
| 网页打不开 | 确认 `webui/dist` 已构建、后端进程存活及实际监听端口；Windows 查看 `.runtime/startup-*.log` |
| 看不到系统设置或高权限工具 | 确认是否从本机回环地址访问，或当前个人账号/远程账号是否具有 Developer / 拥有者权限 |
| Provider 报 401 / Key missing | 检查密钥别名是否存在、账号绑定是否正确保存、OAuth 是否需重新登录 |
| 模型调用正常但后台压缩/记忆报错 | 分别检查 **上下文压缩** 与 **智能体长期记忆** 所引用的推理预设模型是否已授权 |
| Harness / ACP 智能体无法执行 | 在 **系统设置 → Harness与工具包管理** 检查 CLI 版本、安装输出、原生登录状态与权限模式 |
| 知识库检索不到内容 | 检查是否已完成扫描并有已发布文档，确认智能体已勾选该知识库并保存 |

离线健康检查：

```powershell
.\.venv\Scripts\python.exe -m src.cli doctor --json
```

更多排错方法见 [Troubleshooting](troubleshooting.md) 与 [启动修复](startup-repair.md)。
