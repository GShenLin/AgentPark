# AgentPark

[English](./README.md) | [中文](./README.zh.md)

**源码部署说明** 模型凭据请在本机设置。203.0.113.10 是示例地址。自建跨设备服务时，请先配置自己的服务地址、证书和客户端信任，再构建移动客户端。参见[部署说明](docs/peer-network.md)。

**A Programmable Agent Platform · 可编程的 Agent 平台**

AgentPark 通过可视化画板、配置和扩展代码，定义 Agent 的能力、工作流程与协作方式，让不同模型和 Agent 运行时共同完成任务。

你可以从和一个 Agent 对话开始，为它选择模型、工作目录和工具，把验证过的配置保存为预设；再通过智能体连线、协作组和运行事件，将自己的工作方法组织成可以重复运行、观察和修改的系统。

平台后端运行在你部署的设备上，浏览器提供可视化工作台，也支持移动视图和 Windows 智能体小窗。模型推理可使用远程服务或已配置的本地服务；“在本机运行平台”不意味着所有推理都在本机完成。

[开始使用](docs/GettingStart.md) · [平台概念](docs/platform-concepts.md) · [工作流指南](docs/workflows.md) · [Settings 手册](docs/settings/README.md) · [开发扩展](docs/development.md) · [完整文档](docs/README.md)

## 什么可以被编程

| 层面 | 你定义什么 | 当前入口 |
| --- | --- | --- |
| 行为 | 模型、职责、任务约束、工作目录与可用能力 | 智能体配置、Agent Profile / Preset |
| 能力 | 工具组合、任务说明、脚本和外部服务 | Toolset、Tool、Skill、MCP、Plugin |
| 流程 | 输入输出、触发时机、分支、循环和汇合 | Graph 智能体与连线 |
| 协作 | 共同目标、负责人、依赖、交接和完成证据 | Group 与组内任务 |
| 事件响应 | 输入、工具失败、结果落盘等发生后的动作 | Runtime Events |
| 执行环境 | 使用哪个运行时、在哪个工作目录及设备执行 | 自有 Agent、Harness、远程工作区 |

指令描述任务和方法，配置指定能力与流程，代码实现确定的工具行为和协议。模型回答、任务完成标记和产物通过验收，也分别需要检查。

## 先运行一个 Agent

Windows 便携版可直接解压运行。点击本机左下角头像，选择「更新软件」即可原地升级。[Windows 更新与发布说明](docs/windows-update.md)

Android 安装包的工程、构建命令和功能边界见 [Android 客户端](docs/android.md)。该客户端连接已部署服务，不在手机中内置 Python 后端。

准备 Git、带 pip 的 Python 和 Node.js/npm。Python 版本要求见 `pyproject.toml`，首次安装建议使用 Python 3.12；WebUI 与 Windows 小窗使用 Node.js 22.12 或更高版本，外部 Harness 还需满足自身要求。模型账号需自行配置。

Windows PowerShell，在项目根目录运行：

```powershell
.\build_and_run.bat
```

Linux / macOS：

```sh
sh ./build_and_run.sh server
```

浏览器打开 [本机工作台](http://127.0.0.1:8766)。默认服务端口为 8766；实际配置及端口占用可能改变监听地址，以启动日志为准。

Windows 一键入口还会准备桌面依赖、检查更新和私有 CA 信任、尝试发布云端前端，并启动 Companion CLI。首次配置、希望使用虚拟环境或分步启动时，请使用 [GettingStart 的手动启动步骤](docs/GettingStart.md#手动分步启动)。

1. 在 **Settings → 模型提供商** 配置一个服务、授权和明确的模型 ID。
2. 在画板空白处右键创建 **Agent**，选择 Provider 和 Model，完成一次简单对话。
3. 按任务选择工具、Skill 或 Knowledge，执行一个能检查结果的小任务。
4. 右键 **SaveToProfile** 保存可复用配置，再增加流程、协作或事件。

启动成功、模型调用成功和工具实际执行成功是三次不同的检查。[入门指南](docs/GettingStart.md)说明保存位置、授权和常见错误。

## 平台的核心对象

| 对象 | 职责 |
| --- | --- |
| Provider / Model | 服务连接、授权与协议 / 本次使用的模型 |
| Runtime / Harness | 执行 Agent 循环、工具调用和会话的运行时 |
| 智能体（Agent） | 有身份、配置、输入输出和记录的执行实例；也可以是无模型的处理智能体 |
| Agent Profile / Preset | 可复用的智能体配置；普通智能体创建后不持续继承预设修改 |
| Graph / Board | 智能体与输出路由的工作空间 / 它的可视化界面 |
| Group | 成员、共同目标、任务依赖与协作记录 |
| Runtime Event | 执行过程中产生的事件及其处理规则 |

智能体数据目录保存配置与对话等记录，工作目录用于实际任务文件；两者可以不同。右键 **复制智能体路径** 复制智能体数据目录的绝对路径，**打开智能体目录** 打开该目录，**OpenWorkFolder** 打开任务工作目录。路径属于承载智能体的后端设备。[概念与生命周期](docs/platform-concepts.md)给出完整关系。

## 定义 Agent 的能力

普通 `Agent` 智能体使用 AgentPark 自有运行时。你可以为不同智能体选择不同模型、指令、工作目录与能力，并保留独立对话。

| 能力 | 用途 | 文档 |
| --- | --- | --- |
| Tool / Toolset | 调用确定的操作；把已有工具组织成可编辑的集合 | [Toolset 设置](docs/settings/toolsets.md)、[工具提示词](docs/tool-prompts.md) |
| Skill | 按需激活任务说明、资源、依赖与声明的脚本工具 | [管理与启用](docs/settings/skills.md)、[编写指南](docs/skill-plugin-authoring.md) |
| MCP / Plugin | 接入工具服务，或组织工具、Skill 与 MCP 扩展 | [MCP 设置](docs/settings/defaults.md#11-mcp-服务器)、[能力合同](docs/capability-system.md) |
| Knowledge | 检索本地资料、读取出处、按明确范围统计表格 | [知识库](docs/settings/knowledge.md)、[Office 数据合同](docs/knowledge-office.md) |
| 对话上下文与长期记忆 | 压缩历史、提取可追溯记忆并在后续任务检索 | [设置](docs/settings/defaults.md)、[记忆机制](docs/node-long-term-memory.md) |
| 文件、命令与桌面操作 | 处理工作区文件、运行进程、操作浏览器和 Windows 应用 | [命令会话](docs/console-sessions.md)、[Computer Use](docs/computer-use.md) |

在智能体 **Knowledge** 中勾选知识库会自动接入内部 knowledge 技能。知识库支持文本 PDF、Markdown、TXT、Word 和 Excel；不执行 OCR，表格公式使用保存值。索引、模型和外部依赖需要分别准备。

能力目录可见、智能体选中、Skill 激活、外部服务授权和调用成功有不同含义。配置变更通常作用于下一次执行；当前请求内的 Skill 激活生命周期见[能力系统](docs/capability-system.md)。

## 组织流程与协作

### 智能体连线

将上游输出路由到下游输入，用 BasicTrigger、Append、MultiInput、Loop、Event、ConsoleCommand、SaveFile 等智能体表达处理步骤；模型只用于需要模型的环节。

最小练习可以从 **BasicTrigger → Append → Echo** 开始，先验证输入、追加文本与输出，再把某一步替换为 Agent。分支、汇合、循环的端口语义及验收方法见[工作流指南](docs/workflows.md)。

### 协作组

框选成员后按 **G** 建组，定义目标、职责、任务负责人、前置依赖和完成证据。组长是普通成员，默认承接组消息；明确指定接收者或广播时按对应方式投递。组本身不占用模型，各智能体保留自己的运行时和历史。

任务可以并行推进，满足依赖后通知负责人；通知策略与协作提示词可在 **Settings → Group** 编辑。操作步骤和权限边界见[协作组指南](docs/agent-groups-guide.md)与[Group 设置](docs/settings/groups.md)。

### 触发与事件

TimerTrigger、Clock 和 cron 用于不同的时间触发场景；消息通道可以把外部输入接入图。Runtime Events 则处理 OnInput、ToolFailure、RuntimeNotice、NetError、WorkPersisted、WorkFailed，可附加上下文、写通知或按预设派发 Agent。

这些行为需要后端和依赖服务运行。WorkPersisted 表示记录已落盘，业务完成仍需验收。[工作流指南](docs/workflows.md)区分触发、路由和事件；[事件手册](docs/settings/events-theme.md#runtime-events)说明配置与当前限制。

## 选择模型与运行时

Provider 管理服务地址、协议、账号和模型；Harness 管理原生 Agent 运行时。两者的配置和生命周期分别处理。

当前 Harness 目录包含 Codex、Claude Code、OpenClaw、DeepSeek Harness、MiniMax Code、OpenCode CLI、Antigravity CLI、Pi、Hermes Agent。当前适配器使用智能体选择的 AgentPark Provider/Model，各运行时保留自己的会话、工具、能力发现与权限规则；原生执行器内部的模型别名不代表实际上游模型。

图片、视频、3D、音频、语音与实时交互由相应 Provider、专用智能体和依赖提供，不代表每个模型或 Harness 都支持全部模态。ComfyUI、Strata 等可通过本地服务管理；登记服务和接入推理是两个步骤。

- [模型与 Harness 配置](docs/settings/models.md)、[Harness 技术边界](docs/harness.md)
- [Provider 参数映射](docs/agent-parameter-mapping.md)、[授权](docs/provider-authorization.md)、[功能矩阵](docs/provider-feature-matrix.md)
- [本地服务](docs/settings/local-services.md)、[图片生成](docs/openai-image-provider.md)、[语音工具](docs/voice-screenshot-tools.md)

## 从本机扩展到其他设备

| 需求 | 入口与边界 |
| --- | --- |
| 手机或独立小窗使用 | 移动网页、[Windows 智能体小窗](docs/node-windows.md)；后端继续负责执行 |
| 远程操作某台设备的 Board | 设备中心与授权连接；数据和运行状态由设备后端保管 |
| 两个后端的 Agent 协作 | 设备共享授权与定向消息；查看、控制和协作分别授权 |
| 当前智能体在另一台设备处理文件、命令 | LinkToRemote；遵循远端平台、shell、工作目录与支持的工具范围 |
| 复制智能体或图的持久化内容 | 记忆同步；先预览冲突，再提交，不同步进程或模型账号 |

操作见[设备互联、远程执行与同步](docs/settings/connectivity.md)，部署见 [P2P](docs/peer-network.md)和 [Linux Worker](deploy/remote-worker/README-linux.md)。浏览器关闭、远程连接中断、后端停止和外部进程退出是不同生命周期。

## 观察、维护与扩展

平台提供智能体过程、工具结果、模型请求统计、Provider 队列与全链路审计。根据智能体、请求和时间定位问题，再核对实际产物。[诊断手册](docs/settings/diagnostics.md)说明数据位置与证据边界。

运行状态保存在进程内，配置与对话等记录持久化；受管理重启有单独的检查点机制。自有 Responses 路径还可显式开启 step ledger 与整会话压缩。它们不能保证恢复任意外部进程或避免所有外部副作用重复，详见[运行状态与恢复](docs/runtime-state-machine.md)。

公共模型网关可把选定 Provider 模型暴露给外部客户端，独立管理 Key、协议与用量；它与平台管理权限分别配置。见[权限与网关](docs/settings/access-gateway.md)。

开发者可扩展智能体、工具、Skill、插件、Provider 和 Harness。优先选择有明确输入、输出、错误与生命周期的扩展边界：

| 目标 | 阅读入口 |
| --- | --- |
| 了解模块职责与一次执行链路 | [架构概览](docs/architecture/agentpark-architecture-overview.md) |
| 选择扩展点并验证 | [开发与扩展](docs/development.md) |
| 编写任务能力 | [Skill / 插件编写](docs/skill-plugin-authoring.md) |
| 理解配置和状态 | [配置合同](docs/config-contract.md)、[运行状态](docs/runtime-state-machine.md) |
| 排查问题 | [Troubleshooting](docs/troubleshooting.md)、[启动修复](docs/startup-repair.md) |
| 查专题、历史报告与设计提案 | [文档索引](docs/README.md) |

后端使用 Python / FastAPI，前端使用 Vue 3 / TypeScript / Vite。开发约束见 [AGENTS.md](AGENTS.md)，许可证为 [MIT](LICENSE)。文档中的当前能力以仓库实现为依据；带日期的测试报告仅说明当时的版本、环境和验证范围。
